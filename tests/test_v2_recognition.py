#!/usr/bin/env python3
"""Тесты исправлений распознавания в алгоритме диалога v2.

Покрывают четыре бага:
1. Телефонный номер читается как единое число → нормализация по группам.
2. «Я не могу соединить, передайте информацию — я передам» → relay_message.
3. «Не записал, повторите ещё раз» → повтор прошлой реплики (а не рестарт).
4. «Татьяна, подождите, Татьяна» → «Да, я вас слушаю» (а не рестарт диалога).

Запуск: python -m pytest tests/test_v2_recognition.py -o asyncio_mode=auto
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.text_normalize import normalize_for_tts, is_number_dictation
from app.services.script_dialogue_v2 import (
    ScriptDialogueV2,
    _is_hold_request,
    _is_repeat_request,
    _is_goodbye,
    _is_callback_request,
    _keyword_intent,
    _contains_spelled_number,
    _is_dictating_number,
    _says_call_here,
    _guard_contact_code,
    _is_thinking_filler,
    _says_not_responsible,
    _asks_where_calling,
    _is_company_greeting,
    is_valid_lpr_name,
    _extract_responsible_name,
    _says_i_am_responsible,
    _redirects_to_boss,
)
from app.services.script_v2_data import SCRIPT


class _FakeGPT:
    """Заглушка ИИ-классификатора — всегда возвращает unknown."""

    async def classify(self, *a, **k):
        return "unknown"

    async def complete(self, *a, **k):
        return "unknown"


def _run(coro):
    """Синхронный прогон корутины в собственном цикле событий.

    asyncio.get_event_loop() в Python 3.11+ падает, если предыдущий тест уже
    закрыл цикл, — из-за этого весь набор падал при запуске целиком.
    """
    return asyncio.run(coro)


# ── Баг 1: произношение телефонного номера ─────────────────────────────────────

def test_phone_number_read_by_groups():
    out = normalize_for_tts("Запишите, 8 800 775 96 31, Татьяна.")
    assert "восемьсот" in out
    assert "8 800" not in out  # цифры заменены словами
    assert out.startswith("Запишите, восемь, восемьсот, семьсот семьдесят пять")


def test_short_numbers_untouched():
    # Малые числа (кВ, адрес, проценты) не трогаем — их TTS читает верно
    src = "лицензия до 220 киловольт, дом 5а, 10% скидка, 2 месяца"
    assert normalize_for_tts(src) == src


def test_no_digits_passthrough():
    src = "Восемь — восемьсот — семь — семь — пять."
    assert normalize_for_tts(src) == src


# ── Баг 2: relay_message ───────────────────────────────────────────────────────

def test_relay_message_keyword():
    assert _keyword_intent(
        "ну я не могу соединить вы передайте информацию я передам"
    ) == "relay_message"
    assert _keyword_intent("давайте я передам ему") == "relay_message"


def test_relay_message_response():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("relay")
    text, node = _run(
        eng._handle_secretary(st, "Ну я не могу соединить вы передайте информацию я передам")
    )
    assert node == "relay_message"
    assert text == SCRIPT["secretary_relay_message"]


# ── Баг 3: повтор реплики ──────────────────────────────────────────────────────

def test_repeat_request_detection():
    assert _is_repeat_request("нет не записал повторите еще раз")
    assert _is_repeat_request("я не расслышал")
    assert not _is_repeat_request("не понял вас")
    assert not _is_repeat_request("да записал спасибо")


def test_repeat_returns_last_robot_text():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("rep")
    st.last_robot_text = "Восемь — восемьсот — семь. От кого мне ждать звонка?"
    st.awaiting_callback_name = True
    text, node = _run(eng._dispatch(st, "Нет не записал повторите еще раз"))
    assert node == "repeat"
    assert text == st.last_robot_text
    # Контекст ожидания имени не сброшен — следующий ответ примем как имя
    assert st.awaiting_callback_name is True


# ── Баг 4: просьба подождать ───────────────────────────────────────────────────

def test_hold_request_detection():
    assert _is_hold_request("татьяна подождите татьяна")
    assert _is_hold_request("минутку")
    assert _is_hold_request("оставайтесь на линии")
    # Есть иной смысл — это не чистая просьба подождать
    assert not _is_hold_request("подождите подождите я не соединяю")
    assert not _is_hold_request("секунду сейчас позову директора")


def test_interruption_detection():
    # Перебивания: зов по имени, «стойте», «остановитесь», «дайте сказать»
    assert _is_hold_request("татьяна татьяна")
    assert _is_hold_request("странно стойте стойте")
    assert _is_hold_request("яна остановитесь татьяна")
    assert _is_hold_request("один момент")
    assert _is_hold_request("дайте сказать")
    assert _is_hold_request("не так быстро")
    # Осмысленный вопрос с именем — НЕ перебивание
    assert not _is_hold_request("татьяна какой ваш номер телефона я передам директору")


def test_hold_does_not_restart_dialog():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("hold")
    st.phase = "secretary"
    text, node = _run(eng._dispatch(st, "Татьяна подождите татьяна"))
    assert node == "hold_on"
    assert text == SCRIPT["hold_on"]
    # Фаза не изменилась — рестарта приветствия ЛПР не произошло
    assert st.phase == "secretary"


# ── Завершение по прощанию ─────────────────────────────────────────────────────

def test_goodbye_detection():
    assert _is_goodbye("спасибо до свидания")
    assert _is_goodbye("я кладу трубку")
    assert _is_goodbye("всего доброго")
    assert _is_goodbye("больше не звоните")
    # «Пока не скажу…» — НЕ прощание (не должно ловиться на «пока»)
    assert not _is_goodbye("да записал пока не скажу кого директор сам наберет спасибо")
    assert not _is_goodbye("подождите не соединяю")


def test_goodbye_closes_dialog():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("bye")
    st.phase = "secretary"
    phrase = "Яна остановитесь татьяна остановитесь я все понял все передам спасибо до свидания"
    text, node = _run(eng._dispatch(st, phrase))
    assert node == "farewell"
    assert text == SCRIPT["farewell"]
    assert st.phase == "closed"


# ── Рукопожатие: живой человек vs IVR/автоответчик ─────────────────────────────

def test_handshake_greeting_is_hello():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    g = eng.greeting("hs")
    assert g["phase"] == "handshake"
    assert g["robot_text"] == SCRIPT["handshake_hello"]


def test_handshake_human_starts_script():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("h1")
    r = _run(eng.process_turn("h1", "Алло, да, слушаю"))
    assert r["node"] == "greeting"
    assert r["phase"] == "secretary"
    assert r["robot_text"] == SCRIPT["greeting"]


def test_handshake_ivr_waits_then_hangs_up():
    """Голосовое меню: молчим и ждём живого человека, затем кладём трубку.

    Сразу класть трубку нельзя: в торговых центрах и приёмных трубку часто
    подхватывают уже после меню. Скрипт при этом не запускаем — иначе живой
    человек услышит середину разговора и не поймёт, кто звонит.
    """
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("h2")
    menu = "Вы позвонили в компанию. Нажмите 1 для отдела продаж"
    for _ in range(2):
        r = _run(eng.process_turn("h2", menu))
        assert r["node"] == "ivr_wait", r
        assert r["phase"] == "handshake"
        assert r["robot_text"] == ""
    r = _run(eng.process_turn("h2", menu))
    assert r["node"] == "answering_machine", r
    assert r["phase"] == "closed"
    assert r["robot_text"] == ""


def test_live_person_after_ivr_gets_full_greeting():
    """Живой человек после меню слышит стандартное приветствие целиком."""
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("h2b")
    ivr = ("Здравствуйте, вас приветствует торговый центр. По вопросам аренды "
           "нажмите цифру два, чтобы оставить сообщение нажмите цифру три")
    assert _run(eng.process_turn("h2b", ivr))["node"] == "ivr_wait"
    r = _run(eng.process_turn("h2b", "торговый центр леруа здравствуйте"))
    assert r["robot_text"] == SCRIPT["greeting"], r
    assert r["phase"] == "secretary"


def test_handshake_voicemail_hangs_up():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("h3")
    r = _run(eng.process_turn("h3", "Оставьте сообщение после сигнала"))
    assert r["node"] == "answering_machine"
    assert r["phase"] == "closed"


def test_handshake_unclear_asks_company():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("h4", company_name="РусГидроМонтаж")
    r = _run(eng.process_turn("h4", "кхх шшш"))
    assert r["node"] == "handshake_clarify"
    assert "РусГидроМонтаж" in r["robot_text"]
    # Подтверждение → запускаем скрипт
    r2 = _run(eng.process_turn("h4", "да"))
    assert r2["node"] == "greeting"
    assert r2["phase"] == "secretary"


def test_handshake_unclear_twice_hangs_up():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("h5")
    r1 = _run(eng.process_turn("h5", "..."))
    assert r1["node"] == "handshake_clarify"
    r2 = _run(eng.process_turn("h5", "брр шшш"))
    assert r2["node"] == "no_human"
    assert r2["phase"] == "closed"


def test_handshake_does_not_hang_up_on_ambiguous_human():
    # Живой человек, чья фраза похожа на «машинную», не должен получить трубку в лицо
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    for i, phrase in enumerate(["Перезвоните позже, я занят", "Это робот что ли?"]):
        eng.greeting(f"amb{i}")
        r = _run(eng.process_turn(f"amb{i}", phrase))
        assert r["node"] != "answering_machine"
        assert r["phase"] != "closed"


# ── Перепроверка: приветствие ЛПР говорим только после реального перевода ───────

def test_pickup_signal_does_not_trigger_transfer():
    # Голое «слушаю вас» от секретаря НЕ означает перевод на ЛПР —
    # робот не должен говорить «меня направили к вам, всё верно?»
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("pk")
    st.phase = "secretary"
    st.last_robot_text = SCRIPT["greeting"]
    text, node = _run(eng._handle_secretary(st, "да, слушаю вас"))
    # Собеседник лишь отозвался сразу после нашего вопроса — он ещё не ответил.
    # Робот молча ждёт ответ (вопрос «кто отвечает?» уже прозвучал), не
    # переспрашивает и тем более не представляется заново.
    assert node == "await_answer", node
    assert text == ""
    assert st.phase == "secretary"


def test_explicit_transfer_still_greets_lpr():
    # Явный перевод («соединяю») по-прежнему ведёт к приветствию ЛПР
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("tr")
    st.phase = "secretary"
    text, node = _run(eng._handle_secretary(st, "хорошо, соединяю"))
    assert node == "transfer_signal"
    assert st.phase == "lpr_greeting"
    assert text == SCRIPT["lpr_greeting"]


def test_bare_i_am_responsible_no_double_greeting():
    # «Кто отвечает за электрохозяйство?» → «я» → не представляемся заново,
    # сразу спрашиваем имя и переходим к теме
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("iam")
    st.phase = "secretary"
    st.last_robot_text = SCRIPT["greeting"]
    text, node = _run(eng._handle_secretary(st, "я"))
    assert node == "i_am_lpr"
    assert st.phase == "lpr_main"
    assert text == SCRIPT["secretary_i_am_lpr_topic"]
    assert "направили к вам" not in text
    assert "Добрый день" not in text  # без второго приветствия


def test_bare_i_am_ignored_without_responsible_question():
    # Одиночное «я» вне контекста вопроса «кто отвечает» не считаем ответом ЛПР
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("iam2")
    st.phase = "secretary"
    st.last_robot_text = "Всего доброго!"
    text, node = _run(eng._handle_secretary(st, "я"))
    assert node != "i_am_lpr"


# ── Перепроверка: «по какому вопросу» — это цель звонка, а не запрос номера ──────

def test_what_do_you_want_not_our_number():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("wdw")
    st.phase = "secretary"
    st.last_robot_text = SCRIPT["greeting"]
    text, node = _run(eng._handle_secretary(st, "а по какому вопросу вы звоните?"))
    assert node == "what_do_you_want"
    assert text == SCRIPT["secretary_what_do_you_want"]
    assert "восемьсот" not in text.lower()  # не диктуем наш номер


# ── Просьба перезвонить не должна уходить в «Я затрудняюсь ответить» ─────────────

def test_callback_request_detection():
    assert _is_callback_request("перезвоните позже пожалуйста")
    assert _is_callback_request("можете перезвонить завтра")
    assert _is_callback_request("давайте перезвоните попозже")
    # «Перезвоните на этот же номер» — это не «позвоните позже»
    assert not _is_callback_request("перезвоните на этот же номер")
    # С цифрами — диктуют номер, а не просят перезвонить
    assert not _is_callback_request("перезвоните на 89001234567")


def test_callback_in_secretary_not_debug():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("cb")
    _run(eng.process_turn("cb", "да, слушаю"))  # запускаем скрипт (секретарь)
    r = _run(eng.process_turn("cb", "перезвоните позже, сейчас некогда"))
    assert r["node"] == "call_back"
    assert r["robot_text"] == SCRIPT["secretary_call_back"]
    assert "затрудняюсь" not in r["robot_text"]


def test_callback_in_lpr_main():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("cbl")
    st.phase = "lpr_main"
    text, node = _run(eng._handle_lpr_main(st, "перезвоните завтра, сегодня занят"))
    assert node == "call_back"
    assert text == SCRIPT["lpr_call_back"]


# ── «У нас своя лаборатория» → уточняем: своя в штате или подрядчик ──────────────

def test_own_lab_clarify():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("lab")
    st.phase = "lpr_main"
    text, node = _run(eng._handle_lpr_main(st, "у нас своя электролаборатория"))
    assert node == "own_lab_staff"
    assert text == SCRIPT["lpr_own_lab_clarify"]
    assert "в штате" in text and "компания" in text
    assert st.lpr_works_clarify_asked is True
    # Ответ «компания» → работаем как со «своей компанией»
    text2, node2 = _run(eng._handle_lpr_main(st, "работаем с компанией"))
    assert text2 == SCRIPT["lpr_own_company_1"]


# ── Замена фразы ухода от темы ──────────────────────────────────────────────────

def test_off_topic_phrase_replaced():
    assert SCRIPT["off_topic_response"] == (
        "Это немного не по той теме, по которой я вам звоню."
    )
    assert "Хорошая попытка" not in SCRIPT["off_topic_response"]


# ══════════════════════════════════════════════════════════════════════════════
# Баги, найденные по расшифровкам реальных звонков
# ══════════════════════════════════════════════════════════════════════════════

# ── «Я затрудняюсь ответить на ваш вопрос» больше не звучит ─────────────────────

def test_debug_stub_never_spoken():
    """Отладочная заглушка не должна попадать в речь ни при каких входах.

    В расшифровках она звучала по 4–5 раз подряд: перехват unknown подменял ею
    все штатные фоллбэки скрипта.
    """
    assert not any("затрудняюсь" in v for v in SCRIPT.values())

    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("stub")
    _run(eng.process_turn("stub", "Алло"))
    answers = [
        _run(eng.process_turn("stub", f"невнятная реплика {i}"))["robot_text"]
        for i in range(3)
    ]
    assert not any("затрудняюсь" in a for a in answers), answers
    # Три разных ответа: переспрос → уточнение → оставляем контакты
    assert len(set(answers)) == 3, answers


def test_unknown_escalation_closes_call():
    """После трёх нераспознанных реплик робот прощается, а не крутится в петле."""
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("esc")
    _run(eng.process_turn("esc", "Алло"))
    for _ in range(2):
        _run(eng.process_turn("esc", "кхм кхм шшш"))
    last = _run(eng.process_turn("esc", "кхм кхм шшш"))
    assert last["node"] == "unknown_close", last
    assert last["phase"] == "closed", last


# ── Разговор «в сторону»: робот молчит и ждёт ───────────────────────────────────

def test_side_talk_keeps_silence():
    """«Дим Фёдорович, бот спрашивает…» — это не реплика роботу."""
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("side")
    st.phase = "secretary"
    st.last_robot_text = SCRIPT["greeting"]
    text, node = _run(eng._dispatch(st, "Дим Фёдорович, бот спрашивает, кто у нас за электрохозяйство отвечает"))
    assert node == "side_talk"
    assert text == ""
    assert st.awaiting_new_person is True
    # Контекст не сброшен: последняя реплика робота осталась прежней
    assert st.last_robot_text == SCRIPT["greeting"]


def test_handoff_greets_new_person_shortly():
    """Трубку передали без слова «соединяю» — коротко представляемся заново."""
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("handoff")
    st.phase = "secretary"
    st.awaiting_new_person = True
    text, node = _run(eng._dispatch(st, "Алло!"))
    assert node == "handoff_hello"
    assert text == SCRIPT["handoff_hello"]
    assert st.phase == "lpr_greeting"


def test_hold_request_expects_new_person():
    """«Подождите, сейчас позову» — следующее «Алло» уже от другого человека."""
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("hold2")
    st.phase = "secretary"
    _run(eng._dispatch(st, "Одну секунду, подождите"))
    assert st.awaiting_new_person is True


# ── «Телефон запишите» — собеседник ДИКТУЕТ номер, а не просит наш ──────────────

def test_record_phone_any_word_order():
    assert _keyword_intent("телефон запишите") == "says_record"
    assert _keyword_intent("запишите номер") == "says_record"
    # «продиктуйте ваш номер» — наоборот, запрос НАШЕГО контакта
    assert _keyword_intent("продиктуйте ваш номер") != "says_record"


def test_record_phone_does_not_dictate_our_number():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("rec")
    st.phase = "secretary"
    text, node = _run(eng._handle_secretary(st, "Телефон запишите"))
    # «Телефон запишите» → переходим в режим записи номера, говорим «записываю»
    assert node == "recording_number", node
    assert text == SCRIPT["secretary_recording"]
    assert st.secretary_collecting_number is True
    assert "восемьсот" not in text.lower()
    # Дальше собеседник диктует — робот МОЛЧА пишет, свой номер не диктует
    text2, node2 = _run(eng._handle_secretary(st, "восемь девятьсот двенадцать"))
    assert node2 == "recording_number", node2
    assert text2 == ""
    assert "восемьсот" not in (text2 or "").lower()


def test_other_org_asks_for_their_number():
    """«Имущество в другом городе, туда звоните» — записываем чужой контакт."""
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("org")
    st.phase = "secretary"
    text, node = _run(eng._handle_secretary(st, "У нас всё это имущество в Нерюнгри, туда звоните"))
    assert node == "other_org", node
    assert text == SCRIPT["secretary_other_org"]
    # Номер продиктовали сразу → благодарим и закрываем
    st2 = eng.create_session("org2")
    st2.phase = "secretary"
    text2, node2 = _run(eng._handle_secretary(st2, "Звоните туда, телефон 8 800 775 96 31"))
    assert node2 == "other_org_number", node2


# ── Рукопожатие: не кладём трубку на живого секретаря ───────────────────────────

def test_soft_ivr_marker_with_human_answer_continues():
    """«Добрый день, наберите добавочный 105» — это живой секретарь."""
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("soft")
    r = _run(eng.process_turn("soft", "Добрый день, наберите добавочный 105"))
    assert r["node"] != "answering_machine", r
    assert r["phase"] == "secretary"


def test_human_signal_matched_by_word_not_substring():
    """«для отдела продаж» не должно считаться ответом «да»."""
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("sub")
    r = _run(eng.process_turn("sub", "Вы позвонили в компанию. Нажмите 1 для отдела продаж"))
    # Живым ответом «да» это не считается: меню — либо ожидание, либо машина.
    assert r["node"] in ("ivr_wait", "answering_machine"), r
    assert r["phase"] != "secretary", r


# ── Один и тот же вопрос не задаётся дважды подряд ─────────────────────────────

def test_repeated_question_is_paraphrased():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("rep")
    first = _run(eng.process_turn("rep", "Алло"))["robot_text"]
    second = _run(eng.process_turn("rep", "мгм непонятно"))["robot_text"]
    assert "кто у вас отвечает за электрохозяйство?" in first.lower()
    assert "кто у вас отвечает за электрохозяйство?" not in second.lower(), second


def test_scripted_transition_is_not_paraphrased():
    """Перевод на ЛПР не должен терять «меня направили к вам, всё верно?»."""
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("tr")
    _run(eng.process_turn("tr", "Алло"))
    r = _run(eng.process_turn("tr", "Соединяю"))
    assert r["robot_text"] == SCRIPT["lpr_greeting"], r["robot_text"]


# ── Итог звонка фиксируется движком ───────────────────────────────────────────

def test_outcome_contact_obtained():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("out1")
    _run(eng.process_turn("out1", "Алло"))
    _run(eng.process_turn("out1", "Телефон запишите"))
    _run(eng.process_turn("out1", "9141407100"))
    result = eng.get_outcome("out1")
    assert result["outcome"] == "contact_obtained", result
    assert result["data"].get("phone") == "9141407100", result


def test_outcome_ignores_our_own_number_echo():
    """Наш номер, «вернувшийся» эхом линии, не записывается как контакт клиента."""
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("out2")
    _run(eng.process_turn("out2", "Алло"))
    _run(eng.process_turn("out2", "8 800 775 96 31"))
    assert "phone" not in eng.get_outcome("out2")["data"]


def test_outcome_application_on_qualification_close():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("out3")
    st.phase = "qualification"
    st.qual_step = 5
    _run(eng.process_turn("out3", "Записывайте, 9141407100"))
    result = eng.get_outcome("out3")
    assert result["outcome"] == "application", result


# ── Скрипт возражений «у меня есть компания» (правки заказчика) ─────────────────

def test_lpr_responds_i_am_responsible_asks_name_and_topic():
    # «я отвечаю за электрохозяйство» → тема + «Как могу к вам обращаться?»,
    # БЕЗ второго «Добрый день» и без имени «Электрохозяйство».
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("iamr")
    st.phase = "secretary"
    st.last_robot_text = SCRIPT["greeting"]
    text, node = _run(eng._handle_secretary(st, "я отвечаю за электрохозяйство"))
    assert node == "i_am_lpr", node
    assert "Добрый день" not in text
    assert "Электрохозяйство" not in text  # не приняли предмет за имя
    assert "испытаниям электросетей" in text
    assert "как могу к вам обращаться" in text.lower()


def test_own_company_ladder_monitor_market_then_phone():
    # 10% ниже → отказ → «мониторите рынок» + сроки → «в следующем году» →
    # просим прямой номер и месяц → номер → закрытие.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("ocl")
    st.phase = "lpr_main"
    st.lpr_topic_asked = True
    st.lpr_own_company_attempt = 1
    st.last_robot_text = SCRIPT["lpr_own_company_1"]

    text, node = _run(eng._handle_lpr_main(st, "нет, не надо"))
    assert node == "own_company_2", node
    assert text == SCRIPT["lpr_own_company_2"]
    assert "мониторить рынок" in text
    assert st.lpr_oc2_asked is True

    text, node = _run(eng._handle_lpr_main(st, "позвоните в следующем году"))
    assert node == "own_company_far", node
    assert text == SCRIPT["lpr_own_company_far"]
    assert st.lpr_far_date_pending is True

    text, node = _run(eng._handle_lpr_main(st, "89001234567"))
    assert node == "far_date_closed", node
    assert st.phase == "closed"


def test_own_company_ladder_near_term_goes_to_qual():
    # Если после «мониторите рынок» назвали близкий срок — оформляем заявку.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("ocn")
    st.phase = "lpr_main"
    st.lpr_topic_asked = True
    st.lpr_oc2_asked = True
    text, node = _run(eng._handle_lpr_main(st, "в этом месяце планируем"))
    assert node == "oc2→qual0", node
    assert st.phase == "qualification"


# ── Робот не «додумывает» фразу «с инженером или энергетиком» ───────────────────

def test_no_invented_engineer_phrase_in_paraphrases():
    from app.services.script_dialogue_v2 import _PARAPHRASES
    for variants in _PARAPHRASES.values():
        for phrase in variants:
            assert "с инженером или энергетиком" not in phrase.lower(), phrase


# ── Отказ дать номер → спрашиваем, как ещё связаться (а не прощаемся сразу) ──────

def test_name_given_number_refused_asks_how_to_reach():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("reach")
    st.phase = "secretary"
    st.secretary_name_known = True
    st.secretary_name_pending_number = True
    st.last_robot_text = SCRIPT["secretary_gave_name"]
    text, node = _run(eng._handle_secretary(st, "нет"))
    assert node == "how_to_reach", node
    assert text == SCRIPT["secretary_how_to_reach"]
    assert "до свидания" not in text.lower()
    assert st.secretary_reach_asked is True
    # Любой следующий ответ — вежливо завершаем
    text2, node2 = _run(eng._handle_secretary(st, "через приёмную"))
    assert node2 == "reach_answer", node2
    assert text2 == SCRIPT["secretary_callback_thanks"]


# ── Ответственного нет на месте → не переспрашиваем «кто отвечает», берём имя/номер

def test_absent_responsible_followup_takes_name_not_reask():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("absent")
    st.phase = "secretary"
    st.secretary_absent_pending = True
    # Дали имя с отчеством → просим прямой номер, а не «кто отвечает»
    text, node = _run(eng._handle_secretary(st, "дорошенко елена александровна"))
    assert node == "gave_name", node
    assert text == SCRIPT["secretary_gave_name"]
    assert st.secretary_name_pending_number is True


def test_absent_flow_end_to_end_no_reask():
    # Полный путь через process_turn: «их нет, на объектах» → «когда будет, как
    # зовут, номер» → «раньше утром» → просим имя+номер, НЕ «кто отвечает».
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("ae")
    _run(eng.process_turn("ae", "да слушаю"))  # запуск скрипта
    r1 = _run(eng.process_turn(
        "ae", "с инженером но их сейчас нет они на объектах"))
    assert r1["node"] in ("not_present", "secretary_not_present"), r1["node"]
    r2 = _run(eng.process_turn("ae", "раньше утром и"))
    assert "отвечает за электрохозяйство" not in r2["robot_text"].lower(), r2["robot_text"]
    assert r2["node"] == "absent_ask_name_phone", r2["node"]


def test_absent_responsible_vague_answer_asks_name_and_phone_once():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("absent2")
    st.phase = "secretary"
    st.secretary_absent_pending = True
    st.connect_refused = True   # ответственного нет на месте (сказали раньше)
    # «раньше утром» — это не имя: просим чётко имя и прямой номер (один раз)
    text, node = _run(eng._handle_secretary(st, "раньше утром и"))
    assert node == "absent_ask_name_phone", node
    assert "как зовут" in text.lower() and "номер" in text.lower()
    assert "отвечает за электрохозяйство" not in text.lower()
    # Ещё раз ничего конкретного → вежливо завершаем, а не крутимся
    text2, node2 = _run(eng._handle_secretary(st, "не знаю точно"))
    assert node2 == "absent_close", node2


# ── Номер, продиктованный прописью, и запись по частям ─────────────────────────

def test_spelled_number_detection():
    assert _contains_spelled_number("девятьсот пятнадцать")
    assert _contains_spelled_number("четыреста шестьдесят пять")
    assert _contains_spelled_number("восемьсот")           # сотенное слово
    assert not _contains_spelled_number("одну минуту")     # не номер
    assert not _contains_spelled_number("два вопроса")     # одно число — не номер
    assert _is_dictating_number("его номер девятьсот пятнадцать")
    assert _is_dictating_number("89001234567")
    assert not _is_dictating_number("нет")


def test_guard_rejects_our_number_when_dictating():
    # Собеседник диктует свой номер прописью — не диктуем свой в ответ
    assert _guard_contact_code("ask_our_number", "давайте его номер девятьсот пятнадцать") == "unknown"


def test_pending_number_spelled_records_not_dictates_ours():
    # Назвали имя, попросили номер; собеседник диктует прописью → записываем,
    # НЕ диктуем свой номер и НЕ переспрашиваем имя.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("dict")
    st.phase = "secretary"
    st.secretary_name_known = True
    st.qual_data["name"] = "Иван Петрович"       # имя уже знаем
    st.secretary_name_pending_number = True
    st.last_robot_text = SCRIPT["secretary_gave_name"]
    text, node = _run(eng._handle_secretary(st, "давайте его номер девятьсот пятнадцать"))
    assert node == "recording_number", node
    assert "восемьсот" not in text.lower()   # не диктуем наш номер
    assert st.secretary_collecting_number is True
    # Продолжение номера — продолжаем записывать
    text2, node2 = _run(eng._handle_secretary(st, "четыреста шестьдесят пять"))
    assert node2 == "recording_number", node2
    assert "восемьсот" not in text2.lower()
    # Диктовка закончилась (не-номер), имя уже знаем → благодарим и завершаем
    text3, node3 = _run(eng._handle_secretary(st, "всё записали"))
    assert node3 == "gave_number", node3


def test_absent_inflected_patronymic_is_name_not_reask():
    # «от сергея евгеньевича…» (родительный падеж) — это имя, просим номер,
    # а не переспрашиваем «как зовут / кто отвечает».
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("infl")
    st.phase = "secretary"
    st.secretary_absent_pending = True
    text, node = _run(eng._handle_secretary(st, "от сергея евгеньевича давайте оставляйте свой контакт"))
    assert node == "gave_name", node
    assert st.secretary_name_pending_number is True


def test_absent_name_plus_same_number_closes_immediately():
    # «перезвоните по тому же номеру … Игорь Владимирович» — имя + связь по
    # этому же номеру в одной реплике: всё получено → прощаемся, без повторного
    # запроса номера и «кто отвечает».
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("allin")
    st.phase = "secretary"
    st.secretary_absent_pending = True
    st.responsible_absent = True
    text, node = _run(eng._handle_secretary(
        st, "перезвоните по тому же номеру пятнадцатого сентября игорь владимирович"))
    assert node == "callback_same_number", node
    assert "по этому номеру" in text.lower()
    assert "кто у вас отвечает" not in text.lower()
    assert st.qual_data.get("name") == "Игорь Владимирович", st.qual_data
    # Разговор завершён со стороны робота — второй реплики он не инициирует
    assert st.secretary_absent_pending is False


def test_absent_call_this_number_wraps_up_without_asking_number():
    # «Звоните на этот же номер» при отсутствии ЛПР → не диктуем пичт и не просим
    # прямой номер, а уточняем имя/когда застать и прощаемся.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("callhere")
    st.phase = "secretary"
    st.secretary_absent_pending = True
    st.responsible_absent = True
    text, node = _run(eng._handle_secretary(st, "да вот поэтому можете звонить"))
    assert node == "same_number_ask_name", node
    assert text == SCRIPT["secretary_same_number_ask_name"]
    assert "ростехнадзор" not in text.lower()   # не вываливаем пичт
    assert "как зовут" in text.lower()
    # Следующий ответ (имя) → прощаемся (перезвоним по этому номеру)
    text2, node2 = _run(eng._handle_secretary(st, "иван петрович"))
    assert node2 == "callback_same_number", node2
    assert "по этому номеру" in text2.lower()


# ── «Запишите номер / могу дать номер» → пишем, не диктуем свой ─────────────────

def test_offer_number_starts_recording_not_our_number():
    from app.services.script_dialogue_v2 import _offers_their_number
    assert _offers_their_number("я не могу соединить я могу вам номер телефона")
    assert _offers_their_number("запишите номер тут есть управляющий")
    assert _offers_their_number("есть номер управляющего")
    # «дайте ваш номер» — это запрос НАШЕГО номера, не предложение своего
    assert not _offers_their_number("дайте ваш номер")

    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("offer")
    st.phase = "secretary"
    st.last_robot_text = SCRIPT["secretary_connect_responsible"]
    text, node = _run(eng._handle_secretary(st, "я не могу соединить я могу вам номер телефона"))
    assert node == "recording_number", node
    assert text == SCRIPT["secretary_recording"]
    assert "восемьсот" not in text.lower()          # не диктуем свой номер
    assert st.secretary_collecting_number is True
    # Дальше человек диктует номер по частям — робот молчит и пишет, не прощается
    for frag in ("восемь девятьсот двенадцать", "триста сорок пять", "шестьдесят семь"):
        t, n = _run(eng._handle_secretary(st, frag))
        assert n == "recording_number", (frag, n)
        assert t == "", (frag, t)
    # Номер записан, имени ещё не знаем → спрашиваем имя (а не прощаемся сразу)
    t, n = _run(eng._handle_secretary(st, "всё, записали"))
    assert n == "number_ask_name", n
    assert "как зовут" in t.lower()
    # Назвали имя → благодарим и завершаем; в итоге есть и имя, и номер
    t2, n2 = _run(eng._handle_secretary(st, "иван петрович"))
    assert n2 == "gave_number", n2
    assert t2 == SCRIPT["secretary_number_saved"]
    assert st.qual_data.get("name") == "Иван Петрович", st.qual_data


def test_ack_after_greeting_waits_silently():
    # «слушаю добрый» сразу после приветствия — робот молча ждёт ответ,
    # не перефразирует в «назовите имя или должность…».
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("ack")
    st.phase = "secretary"
    st.secretary_greeted = True
    st.last_robot_text = SCRIPT["greeting"]
    text, node = _run(eng._handle_secretary(st, "слушаю добрый"))
    assert node == "await_answer", node
    assert text == ""


def test_no_name_or_role_paraphrase_phrase():
    from app.services.script_dialogue_v2 import _PARAPHRASES
    for variants in _PARAPHRASES.values():
        for phrase in variants:
            assert "назовите" not in phrase.lower(), phrase
            assert "имя или должность" not in phrase.lower(), phrase


def test_our_number_dictated_slowly():
    # Наш номер диктуется с паузами (точками), а не одной скороговоркой.
    assert SCRIPT["our_phone"].count(".") >= 8, SCRIPT["our_phone"]
    assert "—" not in SCRIPT["our_phone"]


# ── Вопрос текущей фазы (для переспроса при молчании) ──────────────────────────

def test_current_question_by_phase():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("cq")
    assert eng.current_question("cq") == SCRIPT["fallback_secretary"]
    st.phase = "lpr_main"
    assert eng.current_question("cq") == SCRIPT["fallback_lpr"]
    st.phase = "qualification"
    st.qual_step = 1
    assert eng.current_question("cq") == SCRIPT["qual_step1"]


# ── Правки движка v2 (сентябрь): callback, разделение вопросов, «алло» ──────────

def test_not_present_question_is_split_no_double_question():
    # Реплика про отсутствие ответственного НЕ содержит сразу и «как зовут»,
    # и «прямой номер» — иначе собеседник отвечает только про номер, а имя
    # теряется. Сначала спрашиваем имя/когда, номер — отдельным шагом.
    text = SCRIPT["secretary_not_present"]
    assert "как зовут" in text.lower()
    assert "номер" not in text.lower(), text
    assert text.count("?") == 1, text


def test_absent_name_then_number_two_steps():
    # Отсутствует ответственный: 1) спрашиваем имя → 2) отдельно номер.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("split")
    st.phase = "secretary"
    st.secretary_name_known = True
    st.last_robot_text = SCRIPT["secretary_connect_responsible"]
    r1 = _run(eng.process_turn("split", "его сейчас нет на месте"))
    assert r1["node"] in ("not_present", "secretary_not_present"), r1["node"]
    assert "номер" not in r1["robot_text"].lower(), r1["robot_text"]
    # Назвали имя → теперь ОТДЕЛЬНО просим номер, а не «кто отвечает»
    r2 = _run(eng.process_turn("split", "иван петрович его зовут"))
    assert r2["node"] == "gave_name", r2["node"]
    assert "номер" in r2["robot_text"].lower()
    assert st.qual_data.get("name") == "Иван Петрович", st.qual_data


def test_absent_same_number_without_name_still_asks_name():
    # «По этому номеру» без имени: должность известна, но имя — нет. Не
    # закрываем разговор, а всё-таки спрашиваем имя ответственного.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("sn")
    st.phase = "secretary"
    st.secretary_name_known = True          # известна лишь должность, не имя
    st.secretary_absent_pending = True
    st.responsible_absent = True
    text, node = _run(eng._handle_secretary(st, "по этому номеру это его кабинет"))
    assert node == "same_number_ask_name", node
    assert "как зовут" in text.lower()


def test_callback_asks_name_then_number_before_goodbye():
    # «Перезвоните позже»: не прощаемся сразу — сначала имя, затем номер.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("cbg")
    _run(eng.process_turn("cbg", "да слушаю"))
    r1 = _run(eng.process_turn("cbg", "перезвоните позже, сейчас некогда"))
    assert r1["node"] == "call_back", r1["node"]
    assert r1["robot_text"] == SCRIPT["secretary_call_back"]
    assert "имя" in r1["robot_text"].lower()
    # Назвали имя → отдельно просим номер (а не прощаемся)
    r2 = _run(eng.process_turn("cbg", "сергей иванович"))
    assert r2["node"] == "gave_name", r2["node"]
    assert "номер" in r2["robot_text"].lower()
    assert "до свидания" not in r2["robot_text"].lower()


def test_callback_with_known_name_asks_direct_number():
    # Имя уже знаем → на «перезвоните позже» просим прямой номер, не время.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("cbk")
    st.phase = "secretary"
    st.qual_data["name"] = "Игорь Владимирович"
    text, node = _run(eng._handle_secretary(st, "перезвоните позже пожалуйста"))
    assert node == "call_back", node
    assert text == SCRIPT["secretary_call_back_get_phone"]
    assert "номер" in text.lower()
    assert st.secretary_name_pending_number is True


def test_allo_after_connect_request_repeats_not_reask():
    # После «соедините меня с ним» собеседник говорит «алло» (не расслышал) —
    # повторяем ту же просьбу, а не переспрашиваем «кто отвечает».
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("allo")
    st.phase = "secretary"
    st.secretary_name_known = True
    st.last_robot_text = SCRIPT["secretary_connect_responsible"]
    text, node = _run(eng._handle_secretary(st, "алло"))
    assert node == "repeat", node
    assert text == SCRIPT["secretary_connect_responsible"]
    assert "кто у вас отвечает" not in text.lower()


def test_allo_after_greeting_still_reasks():
    # А вот «алло» сразу после приветствия (мы ещё НЕ просили соединить) —
    # это только что взяли трубку: молча ждём ответ, не повторяем просьбу.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("allo2")
    st.phase = "secretary"
    st.last_robot_text = SCRIPT["greeting"]
    text, node = _run(eng._handle_secretary(st, "алло"))
    assert node != "repeat", node


# ── Правки движка v2 (сентябрь, часть 2) ───────────────────────────────────────

def test_number_recorded_then_asks_name_then_goodbye():
    # Секретарь продиктовал номер, имени мы не знаем → после записи спрашиваем
    # имя ответственного и только потом прощаемся. В итоге есть имя и номер.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("num")
    st.phase = "secretary"
    st.secretary_collecting_number = True
    st.last_robot_text = SCRIPT["secretary_recording"]
    _run(eng._handle_secretary(st, "восемь четыреста девяносто восемь"))
    r = _run(eng._handle_secretary(st, "всё записали"))
    text, node = r
    assert node == "number_ask_name", node
    assert "как зовут" in text.lower()
    # Назвали имя → прощаемся, имя сохранено
    text2, node2 = _run(eng._handle_secretary(st, "директор сергей николаевич"))
    assert node2 == "gave_number", node2
    assert st.qual_data.get("name") == "Сергей Николаевич", st.qual_data


def test_number_recorded_with_known_name_closes_directly():
    # Имя уже знаем → после записи номера не переспрашиваем имя, просто прощаемся.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("num2")
    st.phase = "secretary"
    st.qual_data["name"] = "Мария Ивановна"
    st.secretary_collecting_number = True
    st.last_robot_text = SCRIPT["secretary_recording"]
    _run(eng._handle_secretary(st, "восемь четыреста девяносто восемь"))
    text, node = _run(eng._handle_secretary(st, "всё записали"))
    assert node == "gave_number", node
    assert text == SCRIPT["secretary_number_saved"]


def test_name_known_only_this_number_asks_time_then_goodbye():
    # Имя знаем, попросили прямой номер, ответ «нет, только этот» → не выпытываем
    # почту/добавочный, а спрашиваем удобное время и прощаемся.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("only")
    st.phase = "secretary"
    st.secretary_name_known = True
    st.qual_data["name"] = "Мария Владимировна"
    st.secretary_name_pending_number = True
    st.last_robot_text = SCRIPT["secretary_gave_name"]
    text, node = _run(eng._handle_secretary(st, "нет только этот"))
    # Сначала — а вдруг он сейчас на месте?
    assert node == "same_number_onsite", node
    text, node = _run(eng._handle_secretary(st, "нет его сейчас нет"))
    assert node == "ask_call_time", node
    assert "врем" in text.lower()
    # Ответ про время → прощаемся
    text2, node2 = _run(eng._handle_secretary(st, "с утра лучше"))
    assert node2 == "callback_thanks", node2
    assert "доброго" in text2.lower()


def test_not_heard_repeats_last_line():
    # «Вас не слышно» / «я вас не слышу» → повторяем прошлую реплику робота.
    assert _is_repeat_request("говорите вас не слышно")
    assert _is_repeat_request("я вас не слышу")
    assert _is_repeat_request("перезвоните пожалуйста вас не слышно")
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("nh")
    _run(eng.process_turn("nh", "да слушаю"))
    r1 = _run(eng.process_turn("nh", "директор у нас за это отвечает"))
    last = r1["robot_text"]
    r2 = _run(eng.process_turn("nh", "а говорите вас не слышно"))
    assert r2["node"] == "repeat", r2["node"]
    assert r2["robot_text"] == last


def test_thinking_filler_waits_silently():
    # «Так…» / «ну…» сразу после вопроса — секретарь думает: молча ждём ответ,
    # не переспрашиваем и не вываливаем питч заново.
    assert _is_thinking_filler("так")
    assert _is_thinking_filler("ну")
    assert not _is_thinking_filler("директор")
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("tf")
    st.phase = "secretary"
    st.last_robot_text = SCRIPT["greeting"]
    text, node = _run(eng._handle_secretary(st, "так"))
    assert node == "await_answer", node
    assert text == ""


def test_not_responsible_person_back_to_search():
    # «Я консьерж, ничего не знаю» → не начинаем разговор о работах, а снова
    # спрашиваем, кто отвечает за электрохозяйство (возврат к фазе секретаря).
    assert _says_not_responsible("я консьерж ничего не знаю")
    assert _says_not_responsible("это не ко мне")
    assert _says_not_responsible("такие вопросы не знаю")
    assert not _says_not_responsible("да я отвечаю за электрохозяйство")
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("cons")
    st.phase = "lpr_main"
    st.lpr_topic_asked = True
    st.last_robot_text = SCRIPT["fallback_lpr"]
    text, node = _run(eng._handle_lpr_main(st, "я консьерж я такие вопросы вообще не знаю"))
    assert node == "not_responsible", node
    assert text == SCRIPT["lpr_not_responsible"]
    assert "кто у вас отвечает" in text.lower()
    assert st.phase == "secretary"


def test_not_responsible_in_lpr_greeting():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("cons2")
    st.phase = "lpr_greeting"
    st.last_robot_text = SCRIPT["lpr_greeting"]
    text, node = _run(eng._handle_lpr_greeting(st, "я вахтер это не ко мне"))
    assert node == "not_responsible", node
    assert st.phase == "secretary"


# ── Правки движка v2 (сентябрь, часть 3) ───────────────────────────────────────

def test_is_number_dictation():
    # Диктовка нашего номера («восемь восемьсот …») распознаётся как номер,
    # а обычная фраза с парой числительных — нет.
    assert is_number_dictation(SCRIPT["our_phone"])
    assert is_number_dictation(SCRIPT["secretary_give_our_number"])
    assert not is_number_dictation("У нас лицензия до двухсот двадцати киловольт.")
    assert not is_number_dictation("Планируете испытания в ближайшее время?")
    # Нормализованный телефон цифрами → тоже диктовка
    assert is_number_dictation(normalize_for_tts("Запишите: 8 800 775 96 31"))


def test_where_calling_names_company_when_known():
    # «Вы куда звоните?» при известном названии компании → называем компанию.
    assert _asks_where_calling("а вы куда звоните")
    assert _asks_where_calling("вы к кому обращаетесь")
    assert _asks_where_calling("в какую организацию звоните")
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("wc")
    st.phase = "secretary"
    st.company_name = "ООО Ромашка"
    st.last_robot_text = SCRIPT["greeting"]
    text, node = _run(eng._handle_secretary(st, "а вы куда звоните?"))
    assert node == "where_calling", node
    assert "Ромашка" in text
    assert "электрохозяйство" in text.lower()


def test_where_calling_falls_back_without_company():
    # Название компании неизвестно → общий ответ (без пустых кавычек).
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("wc2")
    st.phase = "secretary"
    st.company_name = ""
    st.last_robot_text = SCRIPT["greeting"]
    text, node = _run(eng._handle_secretary(st, "вы куда вообще звоните?"))
    assert node == "wrong_number", node
    assert text == SCRIPT["secretary_wrong_number"]
    assert "«»" not in text


# ── Правки движка v2 (сентябрь, часть 4) ───────────────────────────────────────

def test_admin_greeting_reasks_responsible_not_transfer():
    # После автоответчика трубку взял администратор: «администратор Ирина,
    # здравствуйте». Это ответивший человек, а НЕ перевод на ЛПР — робот снова
    # спрашивает ответственного, а не «меня направили к вам».
    assert _is_company_greeting("администратор ирина здравствуйте")

    class _GPTTransfer:
        async def classify(self, *a, **k):
            return "transfer_to_lpr"
        async def complete(self, *a, **k):
            return "transfer_to_lpr"

    eng = ScriptDialogueV2(_GPTTransfer(), corrections=None)
    st = eng.create_session("adm")
    st.phase = "secretary"
    st.last_robot_text = SCRIPT["greeting"]
    text, node = _run(eng._handle_secretary(st, "администратор ирина здравствуйте"))
    assert st.phase == "secretary", st.phase
    assert "направили к вам" not in text.lower()
    assert "отвечает за электрохозяйство" in text.lower()


def test_cant_connect_asks_lpr_name_first():
    # «Соединить не могу / нет возможности» → сначала выясняем имя ЛПР,
    # а не оставляем сразу свой номер.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("cc")
    _run(eng.process_turn("cc", "да слушаю"))
    _run(eng.process_turn("cc", "у нас инженер этим занимается"))
    r = _run(eng.process_turn("cc", "соединить не могу нет возможности"))
    assert r["node"] == "cant_connect", r["node"]
    assert "как зовут" in r["robot_text"].lower()
    assert "восемьсот" not in r["robot_text"].lower()   # свой номер пока НЕ диктуем
    # Дали имя → просят номер
    r2 = _run(eng.process_turn("cc", "его зовут Пётр Сергеевич"))
    assert r2["node"] == "gave_name", r2["node"]
    assert eng.get_outcome("cc")["data"].get("name") == "Пётр Сергеевич"


def test_cant_connect_leaves_our_number_if_no_lpr_contact():
    # Имя/номер ЛПР так и не дали → тогда оставляем СВОЙ номер.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    eng.greeting("cc2")
    _run(eng.process_turn("cc2", "да слушаю"))
    _run(eng.process_turn("cc2", "у нас инженер этим занимается"))
    _run(eng.process_turn("cc2", "не могу соединить"))
    _run(eng.process_turn("cc2", "да не знаю я ничего"))
    r = _run(eng.process_turn("cc2", "ну не знаю честно"))
    assert r["node"] == "give_our_number", r["node"]
    assert "восемьсот" in r["robot_text"].lower()   # диктуем наш номер


def test_is_valid_lpr_name_rejects_garbage_and_roles():
    assert is_valid_lpr_name("Иван Иванович")
    assert is_valid_lpr_name("Мария Владимировна")
    assert not is_valid_lpr_name("Нужно Передать")   # STT-мусор
    assert not is_valid_lpr_name("Директору")        # должность, не имя
    assert not is_valid_lpr_name("Инженер")
    assert not is_valid_lpr_name("Так")
    assert not is_valid_lpr_name("")
    assert not is_valid_lpr_name(None)


def test_where_calling_first_ask_names_company():
    # Самый первый вопрос «а вы куда звоните?» → сразу называем компанию.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("wc3")
    st.phase = "secretary"
    st.company_name = "ООО ДЕНТАЛЕКС"
    st.last_robot_text = SCRIPT["greeting"]
    text, node = _run(eng._handle_secretary(st, "а вы куда звоните"))
    assert node == "where_calling", node
    assert "ДЕНТАЛЕКС" in text


def test_glavvrach_is_recognized_responsible():
    # «За электрохозяйство отвечает главврач» → ответственный найден (соедините).
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("gv")
    st.phase = "secretary"
    st.last_robot_text = SCRIPT["greeting"]
    text, node = _run(eng._handle_secretary(st, "за это у нас главврач отвечает"))
    assert node == "has_responsible", node
    assert "соедините" in text.lower()


# ── Правки движка v2 (сентябрь, часть 5) ───────────────────────────────────────

def test_role_not_taken_as_name():
    # «Главный энергетик» / «главная энергетика» (STT) — это ДОЛЖНОСТЬ, не имя.
    assert _extract_responsible_name("главная энергетика") == ""
    assert _extract_responsible_name("главный энергетик") == ""
    # Настоящее имя по-прежнему извлекается
    assert _extract_responsible_name("фоминичов юрий николаевич") == "Юрий Николаевич"


def test_role_vs_self_responsible_word_boundary():
    # «Я энергетик» = собеседник сам ответственный; «главная энергетика» = роль.
    assert _says_i_am_responsible("я энергетик")
    assert not _says_i_am_responsible("главная энергетика")
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("role")
    st.phase = "secretary"
    st.last_robot_text = SCRIPT["greeting"]
    text, node = _run(eng._handle_secretary(st, "главная энергетика"))
    assert node == "has_responsible", node       # должность → «соедините»
    assert "соедините" in text.lower()
    st2 = eng.create_session("self")
    st2.phase = "secretary"
    st2.last_robot_text = SCRIPT["greeting"]
    _t, n2 = _run(eng._handle_secretary(st2, "я энергетик"))
    assert n2 == "i_am_lpr", n2                   # сам ответственный → к теме


def test_where_calling_org_interested_variants():
    # «Какая организация вас интересует?» — про адресата звонка (назвать компанию).
    assert _asks_where_calling("какая организация вас интересует")
    assert _asks_where_calling("а какая компания вас интересует")
    assert _asks_where_calling("в куда вы звоните")
    assert not _asks_where_calling("по какому вопросу вы звоните")


def test_redirect_to_boss_collects_contact():
    # «Звоните начальнику» (в фазе ЛПР) → возвращаемся к секретарю и выясняем
    # имя ответственного, а не оставляем свой номер.
    assert _redirects_to_boss("звоните начальнику")
    assert _redirects_to_boss("нужно с начальником разговаривать хозяином гостиницы")
    assert not _redirects_to_boss("директор сказал не соединять")
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("boss")
    st.phase = "lpr_greeting"
    st.last_robot_text = SCRIPT["lpr_greeting"]
    text, node = _run(eng._handle_lpr_greeting(st, "звоните начальнику"))
    assert node == "redirect_boss", node
    assert st.phase == "secretary"
    assert "как зовут" in text.lower()


def test_silence_closure_after_contact_dictation():
    # Собеседник продиктовал номер и замолчал → вежливое завершение, а не «Алло?».
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("sil")
    st.secretary_collecting_number = True
    st.qual_data["phone_dictation"] = "девятьсот семьдесят семь семьсот один"
    assert eng.silence_closure("sil") == SCRIPT["secretary_number_saved"]
    # Без собранного контакта — не закрываем по молчанию
    st2 = eng.create_session("sil2")
    assert eng.silence_closure("sil2") == ""



# ── Звонки 23.09: диктовка номера и повторные вопросы ──────────────────────────

from app.services.script_dialogue_v2 import _phone_digits, _asks_our_number  # noqa: E402


class _OperatorCorrection:
    """Правка оператора, которая отвечает нашим номером на всё подряд."""

    def __init__(self, text: str):
        self.text = text

    async def match(self, user_text, phase):
        return self.text


_OUR_NUMBER_CORRECTION = (
    "Запишите: 8 800 775 9631. Татьяна. Записали? От кого мне ждать звонка?"
)


def _secretary_session(eng, sid):
    st = eng.create_session(sid)
    st.phase = "secretary"
    st.secretary_greeted = True
    st.last_robot_text = SCRIPT["greeting"]
    return st


def test_phone_digits_parses_spelled_numbers():
    assert _phone_digits("349 57 200") == "34957200"
    assert _phone_digits("тридцать шесть четыре нуля один") == "3600001"
    assert _phone_digits(
        "четыреста девяносто пять двести шестьдесят восемь ноль шесть двадцать пять"
    ) == "4952680625"
    assert _phone_digits("девятьсот тринадцать сто пять") == "913105"


def test_asr_zavhoz_is_role_not_unknown():
    # Звонок 1: «Совхоз» (= «завхоз») после вопроса «кто отвечает» — это должность
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    _secretary_session(eng, "zh")
    r = _run(eng.process_turn("zh", "Совхоз."))
    assert r["node"] == "has_responsible", r
    assert r["robot_text"] == SCRIPT["secretary_connect_responsible"]


def test_role_repeated_asks_name_not_who_is_responsible():
    # Должность уже назвали, соединить попросили — повторное «завхоз» → имя,
    # а не очередное «кто у вас отвечает за электрохозяйство».
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    _secretary_session(eng, "zh2")
    _run(eng.process_turn("zh2", "Завхоз."))
    r = _run(eng.process_turn("zh2", "Завхоз."))
    assert "как зовут" in r["robot_text"].lower(), r
    assert "кто у вас отвечает" not in r["robot_text"].lower()


def test_role_known_never_reasks_responsible():
    # Нераспознанная реплика после названной должности — переспрос НЕ «кто
    # отвечает», а имя ответственного.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    _secretary_session(eng, "zh3")
    _run(eng.process_turn("zh3", "Завхоз."))
    r = _run(eng.process_turn("zh3", "бла бла бла"))
    assert "кто у вас отвечает" not in r["robot_text"].lower(), r
    assert "отвечает за электрохозяйство" not in r["robot_text"].lower(), r


def test_tell_your_phone_dictates_our_number_slowly():
    # «Телефон скажите свой» — просьба НАШЕГО номера → диктуем по цифрам
    assert _asks_our_number("телефон скажите свой")
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    _secretary_session(eng, "own")
    _run(eng.process_turn("own", "Завхоз."))
    r = _run(eng.process_turn("own", "Телефон скажите свой."))
    assert "Восемьсот. Семь. Семь. Пять" in r["robot_text"], r
    # «Телефон ещё раз повторите» — снова диктуем номер, а не прошлый вопрос
    r = _run(eng.process_turn("own", "Телефон ещё раз повторите."))
    assert r["node"] == "repeat_our_number", r
    assert "Восемьсот. Семь. Семь. Пять" in r["robot_text"]


def test_operator_correction_number_is_slowed_down():
    # Правка оператора с номером цифрами («8 800 775 9631») — только поразрядно
    eng = ScriptDialogueV2(_FakeGPT(), corrections=_OperatorCorrection(_OUR_NUMBER_CORRECTION))
    _secretary_session(eng, "slow")
    r = _run(eng.process_turn("slow", "продиктуйте ваш номер"))
    assert "8 800" not in r["robot_text"], r
    assert "Восемь. Восемьсот. Семь. Семь. Пять. Девять. Шесть. Три. Один." in r["robot_text"]


def test_cant_connect_by_phone_asks_name_not_our_number():
    # Звонок 2: «по телефону не имею возможности вас соединить» — не диктуем
    # свой номер (даже если правка оператора этого хочет), а спрашиваем имя.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=_OperatorCorrection(_OUR_NUMBER_CORRECTION))
    st = _secretary_session(eng, "cc")
    st.secretary_name_known = True
    st.last_robot_text = SCRIPT["secretary_connect_responsible"]
    r = _run(eng.process_turn(
        "cc", "Я, к сожалению, по телефону не имею возможности вас соединить.",
    ))
    assert "восемьсот" not in r["robot_text"].lower(), r
    assert "8 800" not in r["robot_text"]
    assert "как зовут" in r["robot_text"].lower()


def test_write_down_is_not_request_for_our_number():
    # «Запишите» — собеседник будет ДИКТОВАТЬ, наш номер не диктуем
    eng = ScriptDialogueV2(_FakeGPT(), corrections=_OperatorCorrection(_OUR_NUMBER_CORRECTION))
    _secretary_session(eng, "wr")
    r = _run(eng.process_turn("wr", "Запишите."))
    assert r["node"] == "recording_number", r
    assert "восемьсот" not in r["robot_text"].lower()


def test_full_number_in_one_reply_asks_name_immediately():
    # Звонок 2: «Попробуйте позвонить 349 57 200» — номер целиком. Не «записываю»
    # с долгим молчанием, а сразу «записала, как зовут ответственного?»
    eng = ScriptDialogueV2(_FakeGPT(), corrections=_OperatorCorrection(_OUR_NUMBER_CORRECTION))
    st = _secretary_session(eng, "full")
    st.last_robot_text = SCRIPT["secretary_cant_connect_contact"]
    st.secretary_absent_pending = True
    r = _run(eng.process_turn("full", "Попробуйте позвонить 349 57 200."))
    assert r["node"] == "number_ask_name", r
    assert r["robot_text"] == SCRIPT["secretary_number_ask_name"]
    assert st.qual_data["phone"] == "34957200"
    r = _run(eng.process_turn("full", "Сергей Иванович"))
    assert r["robot_text"] == SCRIPT["secretary_number_saved"], r
    assert r["phase"] == "closed"


def test_name_and_number_together_closes_call():
    # Звонок 1688: имя и номер одной репликой — номер НЕ переспрашиваем
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _secretary_session(eng, "both")
    r = _run(eng.process_turn(
        "both", "тимошенко денис викторович тридцать шесть четыре нуля один",
    ))
    assert r["robot_text"] == SCRIPT["secretary_number_saved"], r
    assert r["phase"] == "closed"
    assert st.qual_data["phone"] == "3600001"
    assert st.qual_data["name"] == "Денис Викторович"
    assert eng.get_outcome("both")["outcome"] == "contact_obtained"


def test_number_given_then_name_does_not_reask_number():
    # Звонок 2911: номер продиктовали вместе с просьбой перезвонить, потом имя —
    # номер второй раз не спрашиваем, прощаемся.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _secretary_session(eng, "cb")
    st.secretary_name_known = True
    st.last_robot_text = SCRIPT["secretary_connect_responsible"]
    r = _run(eng.process_turn(
        "cb",
        "просьба перезвонить по другому номеру телефона четыреста девяносто "
        "пять двести шестьдесят восемь ноль шесть двадцать пять",
    ))
    assert r["node"] == "number_ask_name", r
    assert st.qual_data["phone"] == "4952680625"
    r = _run(eng.process_turn("cb", "тюленев евгений алексеевич"))
    assert "номер" not in r["robot_text"].lower(), r
    assert r["robot_text"] == SCRIPT["secretary_number_saved"]
    assert r["phase"] == "closed"


def test_name_after_number_known_skips_number_question():
    # Номер уже есть; имя пришло в ветке «ответственного нет» — не просим номер
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _secretary_session(eng, "abs")
    st.qual_data["phone"] = "4952680625"
    st.secretary_absent_pending = True
    st.last_robot_text = SCRIPT["secretary_call_back"]
    r = _run(eng.process_turn("abs", "Евгений Алексеевич"))
    assert r["robot_text"] == SCRIPT["secretary_number_saved"], r


def test_number_dictated_in_parts_finishes_when_complete():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _secretary_session(eng, "parts")
    r = _run(eng.process_turn("parts", "запишите номер"))
    assert r["robot_text"] == SCRIPT["secretary_recording"]
    r = _run(eng.process_turn("parts", "четыреста девяносто пять"))
    assert r["robot_text"] == "" and r["node"] == "recording_number", r
    r = _run(eng.process_turn("parts", "двести шестьдесят восемь"))
    assert r["robot_text"] == "", r
    r = _run(eng.process_turn("parts", "ноль шесть двадцать пять"))
    assert r["node"] == "number_ask_name", r
    assert st.qual_data["phone"] == "4952680625"


def test_dictation_already_started_no_recording_phrase():
    # Цифры уже пошли — «Хорошо, записываю номер» посреди диктовки не говорим
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _secretary_session(eng, "mid")
    st.last_robot_text = SCRIPT["secretary_gave_name"]
    st.secretary_name_pending_number = True
    r = _run(eng.process_turn("mid", "триста сорок девять"))
    assert r["robot_text"] == "" and r["node"] == "recording_number", r


def test_pause_after_number_asks_name_quickly():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _secretary_session(eng, "pause")
    _run(eng.process_turn("pause", "запишите номер"))
    _run(eng.process_turn("pause", "триста сорок девять пятьдесят семь"))
    assert eng.silence_wait("pause") == eng.NUMBER_PAUSE_SEC
    text, end = eng.silence_followup("pause")
    assert text == SCRIPT["secretary_number_ask_name"] and not end
    assert st.qual_data["phone"] == "34957"
    assert eng.silence_wait("pause") is None



# ── Звонки 24.09: «перезвоните завтра», «оставьте свой», добавочный ────────────

class _ByeCorrection:
    """Правка оператора «буду ждать звонка, до свидания» на «перезвоните»."""

    async def match(self, user_text, phase):
        if "перезвон" in user_text.lower():
            return "Хорошо, буду ждать звонка. До свидания."
        return None


def _absent_session(eng, sid, name=""):
    st = eng.create_session(sid)
    st.phase = "secretary"
    st.secretary_greeted = True
    st.secretary_name_known = True
    st.secretary_absent_pending = True
    st.last_robot_text = SCRIPT["secretary_not_present"]
    if name:
        st.qual_data["name"] = name
    return st


def test_call_back_tomorrow_asks_name_not_goodbye():
    # Звонок 6311: «перезвоните завтра» на «когда будет и как зовут?» →
    # «Хорошо, позвоню завтра. Как зовут ответственного?», а не прощание
    eng = ScriptDialogueV2(_FakeGPT(), corrections=_ByeCorrection())
    _absent_session(eng, "cb6311")
    r = _run(eng.process_turn("cb6311", "перезвоните завтра"))
    assert r["robot_text"].startswith("Хорошо, позвоню завтра."), r
    assert "как зовут ответственного" in r["robot_text"].lower()
    assert "до свидания" not in r["robot_text"].lower()
    assert r["phase"] == "secretary"


def test_leave_yours_after_how_to_reach_dictates_our_number():
    # Звонок 3001: «оставьте свой» после отказа дать номер — диктуем наш номер,
    # а не прощаемся; имя ЛПР ответом «от кого ждать звонка» не затираем
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _absent_session(eng, "cb3001", name="Александр Павлович")
    st.secretary_absent_pending = False
    st.secretary_reach_asked = True
    st.last_robot_text = SCRIPT["secretary_how_to_reach"]
    r = _run(eng.process_turn("cb3001", "оставьте оставьте свой"))
    assert r["node"] == "ask_our_number", r
    assert "Восемьсот. Семь. Семь. Пять" in r["robot_text"]
    _run(eng.process_turn("cb3001", "Мария"))
    assert st.qual_data["name"] == "Александр Павлович"


def test_chairman_is_responsible_role():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    _secretary_session(eng, "tsj")
    r = _run(eng.process_turn("tsj", "председатель правления тсж"))
    assert r["node"] == "has_responsible", r


def test_only_extension_asks_which_one():
    # Звонок 0650: «у него только добавочный» → «какой добавочный?», затем прощание
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _absent_session(eng, "ext", name="Алексей Иванович")
    st.secretary_absent_pending = False
    st.secretary_name_pending_number = True
    st.last_robot_text = SCRIPT["secretary_gave_name"]
    r = _run(eng.process_turn("ext", "у него только добавочный"))
    assert r["robot_text"] == SCRIPT["secretary_ask_extension"], r
    r = _run(eng.process_turn("ext", "двести пятнадцать"))
    assert r["robot_text"] == SCRIPT["secretary_extension_saved"], r
    assert r["phase"] == "closed"
    assert st.qual_data["extension"] == "215"


def test_extension_with_digits_saved_at_once():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _absent_session(eng, "ext2", name="Алексей Иванович")
    st.secretary_absent_pending = False
    st.secretary_name_pending_number = True
    st.last_robot_text = SCRIPT["secretary_gave_name"]
    r = _run(eng.process_turn("ext2", "добавочный 215"))
    assert r["node"] == "extension_saved", r
    assert st.qual_data["extension"] == "215"



# ── Звонки 30.09: имя ЛПР → «заинтересован», встречный вопрос, «куда звоните» ──

def test_lpr_name_marks_contact_obtained():
    # Звонок 0821: имя ЛПР назвали — исход contact_obtained (а не пустой)
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    _secretary_session(eng, "n0821")
    r = _run(eng.process_turn("n0821", "антонов александр николаевич"))
    assert r["robot_text"] == SCRIPT["secretary_gave_name"], r
    assert eng.get_outcome("n0821")["outcome"] == "contact_obtained"


def test_counter_question_does_not_end_waiting_for_time():
    # «По какому вопросу вы звоните?» на «в какое время удобно?» — отвечаем на
    # вопрос и снова спрашиваем время (не прощаемся и не просим номер)
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _secretary_session(eng, "cq")
    _run(eng.process_turn("cq", "антонов александр николаевич"))
    r = _run(eng.process_turn("cq", "по этому телефону этот телефон"))
    assert r["robot_text"] == SCRIPT["secretary_same_number_onsite"], r
    r = _run(eng.process_turn("cq", "нет он уехал"))
    assert r["robot_text"] == SCRIPT["secretary_ask_call_time"], r
    r = _run(eng.process_turn("cq", "по какому вопросу вы звоните"))
    assert r["robot_text"].endswith(SCRIPT["secretary_ask_call_time"]), r
    assert "номер телефона" not in r["robot_text"].lower()
    assert st.secretary_time_pending
    r = _run(eng.process_turn("cq", "после обеда"))
    assert r["robot_text"] == SCRIPT["secretary_callback_thanks"], r


def test_where_calling_not_overridden_by_correction():
    # Звонок 2884: правка оператора не затирает название компании
    class _Generic:
        async def match(self, user_text, phase):
            return "Звоню по обязательным проверкам. Кто у вас отвечает за электросети?"

    eng = ScriptDialogueV2(_FakeGPT(), corrections=_Generic())
    st = _secretary_session(eng, "wc")
    st.company_name = "ООО Ромашка"
    r = _run(eng.process_turn("wc", "вы куда звоните"))
    assert "«ООО Ромашка»" in r["robot_text"], r



# ── Звонки 08–09.10: аренда, «слушаю» после «соедините», дожать имя ───────────

def test_listening_after_connect_is_transfer_not_repeat():
    # Звонок 1016: «арендодатель» → «соедините с директором» → «слушаю» — это
    # уже директор: знакомимся, затем спрашиваем про договор аренды
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _secretary_session(eng, "rent")
    r = _run(eng.process_turn("rent", "арендодатель"))
    assert r["robot_text"] == SCRIPT["secretary_renting"], r
    r = _run(eng.process_turn("rent", "слушаю"))
    assert r["robot_text"] == SCRIPT["lpr_greeting_renting"], r
    r = _run(eng.process_turn("rent", "Елена Викторовна"))
    assert r["robot_text"] == SCRIPT["lpr_renting_question_named"], r
    assert st.qual_data["name"] == "Елена Викторовна"
    r = _run(eng.process_turn("rent", "собственник отвечает"))
    assert r["robot_text"] == SCRIPT["lpr_renting_owner_contact"], r


def test_renting_we_are_responsible_goes_to_topic():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    _secretary_session(eng, "rent2")
    _run(eng.process_turn("rent2", "мы в аренде"))
    _run(eng.process_turn("rent2", "я вас слушаю"))
    _run(eng.process_turn("rent2", "Елена"))
    r = _run(eng.process_turn("rent2", "мы отвечаем"))
    assert r["robot_text"] == SCRIPT["lpr_confirmed_q"], r


def test_connect_repeat_only_once():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _secretary_session(eng, "rep")
    st.last_robot_text = SCRIPT["secretary_connect_responsible"]
    r = _run(eng.process_turn("rep", "алло"))
    assert r["node"] == "repeat", r
    r = _run(eng.process_turn("rep", "алло"))
    assert r["node"] == "transfer_signal", r


def test_role_word_is_not_a_name_and_robot_presses_to_connect():
    # Звонок 5789: «водитель» — не имя (не «заинтересован»); «да, я вас слышу» —
    # не ответ. Вместо прощания — ещё раз «соедините» и имя.
    assert not is_valid_lpr_name("Водитель")
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _secretary_session(eng, "drv")
    _run(eng.process_turn("drv", "руководитель"))
    r = _run(eng.process_turn("drv", "а в какой промежуток времени он должен быть проведен"))
    assert "как зовут" in r["robot_text"].lower(), r
    r = _run(eng.process_turn("drv", "водитель"))
    assert r["node"] == "press_connect", r
    r = _run(eng.process_turn("drv", "да я вас слышу"))
    assert r["node"] == "repeat", r
    assert "до свидания" not in r["robot_text"].lower()
    assert eng.get_outcome("drv")["outcome"] != "contact_obtained"


if __name__ == "__main__":
    import pytest

    sys.exit(pytest.main([__file__, "-o", "asyncio_mode=auto", "-v"]))


# ── Разбор звонков 16.12 ────────────────────────────────────────────────────────

class _ScriptedGPT:
    """ИИ-классификатор, отвечающий заранее заданными кодами по очереди."""

    def __init__(self, codes):
        self.codes = list(codes)

    async def complete(self, *a, **k):
        return self.codes.pop(0) if self.codes else "unknown"


def test_garbage_words_are_not_lpr_names():
    # «Нибудь», «Кстати», «Правильно» — не имена: звонок без ЛПР не должен
    # получать «заинтересованы».
    for junk in ("Нибудь", "Кстати", "Правильно", "Волнуйтесь Сохранила", "Снова"):
        assert not is_valid_lpr_name(junk), junk
    for real in ("Надежда", "Ирина Павловна", "Анастасия Сергеевна", "Авдеевой",
                 "Ларцева", "Владислав", "Сергею", "Тимошенко Денис"):
        assert is_valid_lpr_name(real), real


def test_virtual_assistant_closes_call_as_machine():
    # Звонок 2314: голосовой помощник оператора — не человек и не ЛПР
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    _secretary_session(eng, "va")
    r = _run(eng.process_turn(
        "va", "не волнуйтесь я сохранила ваше сообщение и уже отправляю его "
              "абоненту что нибудь еще нужно записать"))
    assert r["node"] == "virtual_assistant", r
    assert r["phase"] == "closed"
    out = eng.get_outcome("va")
    assert out["outcome"] == "machine", out
    assert not out["data"].get("name")


def test_single_junk_word_in_lpr_greeting_is_not_name():
    # Звонок 1376: «кстати» в ответ на «как могу к вам обращаться?» — не имя
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("kst")
    st.phase = "lpr_greeting"
    st.last_robot_text = SCRIPT["lpr_greeting"]
    _run(eng._handle_lpr_greeting(st, "кстати"))
    assert not st.qual_data.get("name")


def test_refusal_to_dictate_does_not_trigger_our_number_correction():
    # Звонок 7007: «нет, сейчас я не могу продиктовать номер телефона» —
    # правка с НАШИМ номером не должна звучать.
    from app.services.script_dialogue_v2 import _explicitly_asks_our_number

    class _OurNumberCorrection:
        async def match(self, user_text, phase):
            return "Запишите, 8 800 775 96 31, Татьяна. Записали? От кого мне ждать звонка?"

    eng = ScriptDialogueV2(_FakeGPT(), corrections=_OurNumberCorrection())
    st = _secretary_session(eng, "n7007")
    _run(eng.process_turn("n7007", "ларцева анастасия сергеевна"))
    assert st.last_robot_text == SCRIPT["secretary_gave_name"]
    r = _run(eng.process_turn("n7007", "нет сейчас я не могу продиктовать номер телефона"))
    assert "восемьсот" not in r["robot_text"].lower(), r
    assert r["node"] == "how_to_reach", r
    assert not _explicitly_asks_our_number(
        "нет сейчас я не могу продиктовать номер телефона", SCRIPT["secretary_gave_name"])
    assert _explicitly_asks_our_number("продиктуйте ваш номер", SCRIPT["secretary_gave_name"])


def test_how_to_reach_mentions_mobile_not_email():
    text = SCRIPT["secretary_how_to_reach"].lower()
    assert "почт" not in text
    assert "сотов" in text and "добавочн" in text


def test_leave_your_number_free_word_order_gives_ours():
    # Звонок 3230: «ну можете вы свой оставить номер телефона, мы позвоним вам»
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _secretary_session(eng, "n3230")
    st.secretary_reach_asked = True
    st.last_robot_text = SCRIPT["secretary_how_to_reach"]
    text, node = _run(eng._handle_secretary(
        st, "ну можете вы свой оставить номер телефона мы позвоним вам"))
    assert node == "ask_our_number", node
    assert "Восемьсот" in text


def test_topic_declined_asks_who_to_talk_to():
    # Звонок 4444: «По этой теме с вами можно переговорить?» → «нет» →
    # «Подскажите, с кем тогда могу переговорить по данному вопросу?»
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("n4444")
    st.phase = "lpr_main"
    st.qual_data["name"] = "Надежда"
    st.last_robot_text = SCRIPT["lpr_confirmed_q"]
    r = _run(eng.process_turn("n4444", "нет"))
    assert r["robot_text"] == SCRIPT["lpr_topic_declined"], r
    assert st.phase == "secretary"
    assert not st.qual_data.get("name")      # она не ЛПР
    # Ответ на «с кем переговорить» разбирается как поиск ответственного
    r = _run(eng.process_turn("n4444", "с директором"))
    assert r["node"] == "has_responsible", r


def test_topic_no_plans_is_not_decline():
    from app.services.script_dialogue_v2 import _declines_topic
    assert _declines_topic("нет")
    assert _declines_topic("нет это не ко мне")
    assert not _declines_topic("нет не планируем")
    assert not _declines_topic("да можно")


def test_lpr_greeting_retry_is_not_paraphrased_to_who_is_responsible():
    # Звонки 4444/1376: в приветствии ЛПР «вы отвечаете за электрохозяйство?»
    # менялось на «кто именно у вас занимается…?» — и в ответ звучало имя.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("pg")
    st.phase = "lpr_greeting"
    st.last_robot_text = SCRIPT["lpr_greeting"]
    st.last_question_topic = "responsible"
    r = _run(eng.process_turn("pg", "алло"))
    assert "кто именно" not in r["robot_text"].lower(), r


def test_wrong_dial_asks_company_then_continues_or_says_bye():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _secretary_session(eng, "wd")
    st.company_name = "Оптика Плюс"
    r = _run(eng.process_turn("wd", "вы неправильно набрали номер"))
    assert r["robot_text"] == "Я попала в компанию «Оптика Плюс»?", r
    r = _run(eng.process_turn("wd", "да"))
    assert r["robot_text"] == SCRIPT["wrong_number_confirmed"], r
    assert st.phase == "secretary"

    eng2 = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st2 = _secretary_session(eng2, "wd2")
    st2.company_name = "Оптика Плюс"
    _run(eng2.process_turn("wd2", "вы ошиблись номером"))
    r = _run(eng2.process_turn("wd2", "нет"))
    assert r["robot_text"] == SCRIPT["wrong_number_bye"], r
    assert st2.phase == "closed"


def test_contractor_year_and_ordinal_month_parsed():
    # Звонок 1151: «двадцать седьмой год третий месяц» — распознаём срок
    from app.services.script_dialogue_v2 import _parse_date, _qual_contractor_intent
    assert _parse_date("двадцать седьмой год третий месяц") == (2027, 3)
    assert _parse_date("восьмом") == (None, 8)
    assert _parse_date("пять минут") == (None, None)
    assert _qual_contractor_intent("двадцать седьмой год третий месяц") == "contractor_later"


def test_qualification_question_not_looped():
    # Звонок 1151: робот «затроил» на «когда выбираете подрядчика?» и уходил в
    # «плохо слышно, планируете испытания?». Теперь — один переспрос, дальше
    # идём по заявке.
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = eng.create_session("q1151")
    st.phase = "qualification"
    st.qual_step = 2
    st.last_robot_text = SCRIPT["qual_contractor_when"]
    r1 = _run(eng.process_turn("q1151", "ну как сказать"))
    assert r1["robot_text"] != SCRIPT["qual_contractor_when"], r1
    assert SCRIPT["qual_contractor_when"] in r1["robot_text"], r1
    assert "планируете испытания" not in r1["robot_text"].lower()
    r2 = _run(eng.process_turn("q1151", "владислав планирую"))
    assert r2["robot_text"] == SCRIPT["qual_contract"], r2
    assert st.qual_step == 3


def test_call_this_number_asks_if_responsible_is_there_now():
    # «Звоните на этот номер» → «А ответственный сейчас на месте? Я могу с ним
    # переговорить?» — а не «хорошо, перезвоню, до свидания».
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _secretary_session(eng, "here")
    r = _run(eng.process_turn("here", "петр иванович"))
    assert r["robot_text"] == SCRIPT["secretary_gave_name"], r
    r = _run(eng.process_turn("here", "на этот номер и звоните"))
    assert r["robot_text"] == SCRIPT["secretary_same_number_onsite"], r
    r = _run(eng.process_turn("here", "да на месте"))
    assert r["node"] == "has_responsible", r
    assert "соедините" in r["robot_text"].lower()
    # Соединяют — переходим к ЛПР
    r = _run(eng.process_turn("here", "сейчас соединю"))
    assert st.phase == "lpr_greeting", r


def test_call_this_number_when_absent_known_does_not_ask_onsite():
    eng = ScriptDialogueV2(_FakeGPT(), corrections=None)
    st = _secretary_session(eng, "abs")
    r = _run(eng.process_turn("abs", "директор но его сейчас нет на месте"))
    assert r["node"] == "not_present", r
    r = _run(eng.process_turn("abs", "звоните на этот номер"))
    assert r["robot_text"] != SCRIPT["secretary_same_number_onsite"], r


def test_absent_answer_after_three_not_overridden_and_says_when():
    # Звонок 1000: на «будет после трёх» правка оператора подменяла ответ
    class _Generic:
        async def match(self, user_text, phase):
            return "Данная проверка может прийти в любое время."

    eng = ScriptDialogueV2(_FakeGPT(), corrections=_Generic())
    st = _secretary_session(eng, "n1000")
    st.secretary_reach_asked = True
    st.last_robot_text = SCRIPT["secretary_how_to_reach"]
    r = _run(eng.process_turn("n1000", "будет после трех"))
    assert "после трёх" in r["robot_text"], r
    assert "проверка" not in r["robot_text"].lower()


def test_name_questions_also_ask_position():
    for key in ("lpr_greeting", "secretary_i_am_lpr_topic", "secretary_lpr_is_responsible"):
        assert "кто вы по должности" in SCRIPT[key], key
    for key in ("secretary_cant_connect_contact", "secretary_not_present",
                "secretary_number_ask_name"):
        assert "по должности" in SCRIPT[key], key


def test_boss_no_connect_asks_mobile_not_email():
    from app.services.script_dialogue_v2 import _robot_asked_their_number
    text = SCRIPT["secretary_boss_email_name"].lower()
    assert "почт" not in text and "сотов" in text
    # Продиктованный в ответ номер записываем, а не принимаем за что-то иное
    assert _robot_asked_their_number(SCRIPT["secretary_boss_email_name"])
