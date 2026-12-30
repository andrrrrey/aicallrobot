"""Диалер: фоновый обзвон клиентов из кампаний через АТС заказчика.

Соблюдает лимиты одновременных соединений **по маршруту** (у транка t2 — 1 линия,
у «Телезона» на местные — до 30), общий лимит ``max_concurrent_calls`` и число
зарегистрированных SIP-линий (один внутренний номер АТС = один вызов). Свободная
линия достаётся кампании с наименьшим числом текущих звонков, а при равенстве —
той, что дольше ждала, поэтому несколько баз обзваниваются параллельно. На
неответ/занято планирует перезвон с возрастающей паузой до ``max_retries``.

Антиспам-темп (чтобы оператор не принял поток за спам и не заблокировал линию):
наборы на одном маршруте разносятся паузой ``min_interval`` + случайный ``jitter``,
действует дневной лимит на маршрут и cooldown на повторный набор одного номера. Все
эти параметры правятся из админки (``dialer_settings``), диалер перечитывает их на
каждом тике — без рестарта.

Звонок ведёт SIP-агент (робот как экстеншен). Метод ``originate`` блокирует поток
на всё время разговора, поэтому каждый звонок запускается отдельной asyncio-задачей;
по завершении результат записывается в БД, а счётчик активных линий маршрута
освобождается.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from datetime import datetime, timedelta, timezone

from loguru import logger

# Москва — постоянный UTC+3 (без перехода на летнее время с 2014 г.). Используем
# фиксированное смещение, чтобы не зависеть от tzdata в slim-образе.
MSK_TZ = timezone(timedelta(hours=3))

from app.core.config import get_settings
from app.services import registry, campaign_service
from app.services.dialer_settings import dialer_settings
from app.services.models import ClientStatus, CampaignStatus
from app.services.telephony.dialplan import resolve, Route
from app.services.telephony.agent import sip_agent

# Большое число как «без лимита» при расчёте дневного бюджета маршрута.
_UNLIMITED = 10 ** 9



# Признаки названия организации: в некоторых базах компания лежит в колонке
# «имя», а колонка «компания» пустая.
_ORG_MARKERS = (
    "ооо", "оао", "зао", "пао", "ао ", "ип ", "гбу", "гку", "гуп", "мбу", "мку",
    "муп", "фгуп", "фгбу", "тсж", "жск", "снт", "нко", "ано", "завод", "фабрик",
    "компани", "комбинат", "центр", "«", '"',
)


def _company_of(client: dict) -> str:
    """Название компании клиента: колонка «компания», иначе «имя», если это организация."""
    company = (client.get("company") or "").strip()
    if company:
        return company
    name = (client.get("name") or "").strip()
    low = f"{name.lower()} "
    if name and any(m in low for m in _ORG_MARKERS):
        return name
    return ""

class Dialer:
    def __init__(self):
        self._settings = get_settings()
        self._task: asyncio.Task | None = None
        self._running_campaigns: set[int] = set()
        # Активные линии по маршруту — трактуем как лимит транка в целом
        self._active_by_route: dict[str, int] = {}
        # Активные звонки по кампании — для per-campaign лимита одновременных звонков
        self._active_by_campaign: dict[int, int] = {}
        # Очерёдность: порядковый номер последнего набора кампании и пары
        # (кампания, маршрут) — чем меньше, тем раньше следующая очередь.
        self._dial_seq = 0
        self._last_seq: dict[int | tuple[int, str], int] = {}
        # Антиспам-темп: когда маршруту разрешён следующий набор (epoch, сек)
        self._next_dial_at: dict[str, float] = {}
        # Счётчик набранных за МСК-сутки номеров по маршруту (для дневного лимита)
        self._daily_count: dict[str, int] = {}
        self._daily_date: str = ""
        # Последний набор конкретного номера (для cooldown), ключ — только цифры
        self._last_dial_by_number: dict[str, float] = {}
        # Активные call_id по кампании — для сброса текущих разговоров из UI
        self._call_ids_by_campaign: dict[int, set[str]] = {}
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()

    async def hangup_campaign_calls(self, campaign_id: int) -> int:
        """Сбрасывает все активные разговоры кампании (робот кладёт трубку)."""
        async with self._lock:
            call_ids = list(self._call_ids_by_campaign.get(campaign_id, set()))
        dropped = 0
        for cid in call_ids:
            try:
                if sip_agent.hangup(cid):
                    dropped += 1
            except Exception as e:
                logger.warning(f"hangup call {cid} failed: {e}")
        logger.info(f"Dialer: сброшено разговоров кампании {campaign_id}: {dropped}")
        return dropped

    def _route_limit(self, route: str) -> int:
        if route == Route.T2.value:
            return dialer_settings.route_limit_t2
        if route == Route.LOCAL.value:
            return dialer_settings.route_limit_local
        return 0  # неизвестный/внутренний маршрут не обзваниваем

    def _active_total(self) -> int:
        return sum(self._active_by_route.values())

    def _sip_free(self) -> int:
        """Сколько SIP-линий свободно для новых наборов.

        ``max`` учитывает обе стороны: звонки диалера, ещё не занявшие линию, и
        тестовые звонки, о которых диалер не знает.
        """
        ready = getattr(sip_agent, "lines_ready", None)
        if ready is None:  # запасной бэкенд pyVoIP линии не считает
            return _UNLIMITED
        return ready - max(self._active_total(), sip_agent.lines_busy)

    def _maybe_reset_daily(self, now: float):
        """Сбрасывает дневные счётчики маршрутов при смене МСК-суток."""
        today = datetime.fromtimestamp(now, MSK_TZ).strftime("%Y-%m-%d")
        if today != self._daily_date:
            self._daily_date = today
            self._daily_count = {}

    # --- Управление кампаниями ---

    async def start_campaign(self, campaign_id: int):
        await campaign_service.set_campaign_status(campaign_id, CampaignStatus.RUNNING)
        self._running_campaigns.add(campaign_id)
        self._ensure_loop()
        logger.info(f"Dialer: кампания {campaign_id} запущена")

    async def resume(self):
        """Продолжает обзвон после перезапуска приложения."""
        campaign_ids, clients = await campaign_service.recover_after_restart(
            retry_at=time.time() + dialer_settings.retry_backoff_base,
        )
        if clients:
            logger.info(f"Dialer: прерванных рестартом звонков возвращено в очередь: {clients}")
        if campaign_ids:
            self._running_campaigns.update(campaign_ids)
            self._ensure_loop()
            logger.info(f"Dialer: продолжаем кампании после рестарта: {campaign_ids}")

    async def stop_campaign(self, campaign_id: int):
        self._running_campaigns.discard(campaign_id)
        await campaign_service.set_campaign_status(campaign_id, CampaignStatus.PAUSED)
        logger.info(f"Dialer: кампания {campaign_id} остановлена")

    def _ensure_loop(self):
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run())

    async def shutdown(self):
        self._stop.set()
        if self._task:
            self._task.cancel()

    # --- Основной цикл ---

    async def _run(self):
        logger.info("Dialer loop started")
        try:
            while not self._stop.is_set():
                await self._tick()
                await asyncio.sleep(dialer_settings.poll_interval)
        except asyncio.CancelledError:
            pass
        finally:
            logger.info("Dialer loop stopped")

    def _queue(self) -> list[tuple[int, str]]:
        """Пары (кампания, маршрут) в порядке очереди на следующий набор."""
        pairs = [
            (cid, route)
            for cid in self._running_campaigns
            for route in (Route.LOCAL.value, Route.T2.value)
        ]
        return sorted(pairs, key=lambda p: (
            self._active_by_campaign.get(p[0], 0),
            self._last_seq.get(p[0], 0),
            self._last_seq.get(p, 0),
            p,
        ))

    async def _tick(self):
        """Раздаёт свободные линии по одной, пересчитывая очередь после каждого набора."""
        skip: set[tuple[int, str]] = set()
        while not self._stop.is_set():
            for pair in self._queue():
                if pair in skip:
                    continue
                try:
                    dialed = await self._tick_campaign(*pair)
                except Exception as e:
                    logger.error(f"Dialer tick failed (campaign {pair[0]}): {e}")
                    dialed = False
                if dialed:
                    break
                skip.add(pair)
            else:
                return

    async def _tick_campaign(self, campaign_id: int, route: str) -> bool:
        """Набирает одного клиента кампании на маршруте. ``False`` — сейчас нельзя
        или некого."""
        camp = await campaign_service.get_campaign(campaign_id)
        if not camp or camp.status != CampaignStatus.RUNNING.value:
            self._running_campaigns.discard(campaign_id)
            return False
        if not self._in_call_window(camp):
            return False

        voice_config = _safe_json(camp.voice_config)
        now = time.time()

        # Лимит одновременных звонков кампании (0 = глобальный лимит)
        camp_limit = camp.max_concurrent if camp.max_concurrent and camp.max_concurrent > 0 \
            else dialer_settings.max_concurrent_calls

        # Антиспам-темп: при min_interval > 0 выдерживаем паузу + jitter между
        # наборами на маршруте (общую для всех кампаний).
        min_interval = dialer_settings.min_interval_sec
        daily_limit = dialer_settings.daily_limit_per_route

        async with self._lock:
            self._maybe_reset_daily(now)

            # Пауза между наборами на маршруте ещё не истекла — пропускаем
            if min_interval > 0 and now < self._next_dial_at.get(route, 0.0):
                return False

            # Дневной бюджет маршрута
            daily_left = _UNLIMITED if daily_limit <= 0 \
                else daily_limit - self._daily_count.get(route, 0)
            route_free = self._route_limit(route) - self._active_by_route.get(route, 0)
            global_free = dialer_settings.max_concurrent_calls - self._active_total()
            camp_free = camp_limit - self._active_by_campaign.get(campaign_id, 0)
            if min(route_free, global_free, camp_free, daily_left, self._sip_free()) <= 0:
                return False

            claimed = await campaign_service.claim_due_clients(campaign_id, 1, route=route)
            if not claimed:
                return False
            self._active_by_route[route] = self._active_by_route.get(route, 0) + 1
            self._active_by_campaign[campaign_id] = \
                self._active_by_campaign.get(campaign_id, 0) + 1
            self._daily_count[route] = self._daily_count.get(route, 0) + 1
            self._dial_seq += 1
            self._last_seq[campaign_id] = self._last_seq[(campaign_id, route)] = self._dial_seq
            if min_interval > 0:
                self._next_dial_at[route] = \
                    now + min_interval + random.uniform(0, dialer_settings.jitter_sec)

        asyncio.create_task(self._dial_client(camp, claimed[0], voice_config))
        return True

    def _in_call_window(self, camp) -> bool:
        """Проверяет, попадает ли текущее московское время в окно обзвона.

        Часы окна (call_window_start/end) задаются по МСК независимо от таймзоны
        сервера.
        """
        start, end = camp.call_window_start, camp.call_window_end
        if start == 0 and end == 24:
            return True
        hour = datetime.now(MSK_TZ).hour
        return start <= hour < end

    # --- Один звонок ---

    async def _dial_client(self, camp, client: dict, voice_config: dict):
        client_id = client["id"]
        phone = client["phone"]
        route = client["route"]
        target = resolve(phone, national_prefix=self._settings.dial_national_prefix)
        session_call_id = ""

        try:
            if not target.valid:
                await campaign_service.mark_result(client_id, ClientStatus.FAILED)
                return

            # Cooldown: не набираем один и тот же номер чаще заданного интервала
            # (страховка от повторного «долбления» через несколько кампаний/баз).
            cooldown = dialer_settings.number_cooldown_sec
            key, last = re.sub(r"\D", "", phone), 0.0
            if cooldown > 0:
                last = self._last_dial_by_number.get(key, 0.0)
                now = time.time()
                if key and now - last < cooldown:
                    await campaign_service.mark_result(
                        client_id, ClientStatus.CALLBACK,
                        next_attempt_at=last + cooldown,
                    )
                    return
                self._last_dial_by_number[key] = now

            session = await registry.call_manager.start_call(
                phone_number=phone,
                scenario_id=camp.scenario_id,
                algo_version=camp.algo_version,
            )
            session_call_id = session.call_id
            async with self._lock:
                self._call_ids_by_campaign.setdefault(camp.id, set()).add(session_call_id)
            scenario = registry.scenario_manager.get_scenario(camp.scenario_id)

            # Приветствие + инициализация состояния движка
            if camp.algo_version == "v2":
                # Передаём название компании из базы — для уточнения «Это компания N?»
                # на этапе рукопожатия, если ответ абонента неясен.
                greeting = registry.script_v2_engine.greeting(
                    session.call_id, company_name=_company_of(client),
                ).get("robot_text", "")
            else:
                greeting = scenario.greeting or ""

            result = await sip_agent.originate(
                call_id=session.call_id,
                session=session,
                scenario=scenario,
                number=target.to,
                greeting=greeting,
                voice_config=voice_config,
            )

            if result.status == "no_line":
                # Набора не было (линию занял тестовый звонок или пропала
                # регистрация) — возвращаем клиента в очередь без потери попытки.
                if cooldown > 0:
                    self._last_dial_by_number[key] = last
                registry.call_manager.active_calls.pop(session.call_id, None)
                await campaign_service.release_client(client_id)
                logger.info(f"Client {client_id}: нет свободной SIP-линии → назад в очередь")
                return

            await self._record_result(client_id, session.call_id, result, camp)
        except Exception as e:
            logger.error(f"Dial failed for client {client_id} ({phone}): {e}")
            await self._schedule_retry_or_fail(client_id, attempts_hint=None)
        finally:
            async with self._lock:
                self._active_by_route[route] = max(0, self._active_by_route.get(route, 0) - 1)
                self._active_by_campaign[camp.id] = \
                    max(0, self._active_by_campaign.get(camp.id, 0) - 1)
                ids = self._call_ids_by_campaign.get(camp.id)
                if ids is not None:
                    ids.discard(session_call_id)
                    if not ids:
                        self._call_ids_by_campaign.pop(camp.id, None)

    async def _record_result(self, client_id: int, call_id: str, result, camp=None):
        if result.status == "answered":
            # Дозвонились, но имя ЛПР так и не узнали, а у компании есть ещё
            # номера — пробуем следующий номер: наша задача выйти на ЛПР.
            # «Вышли на ЛПР» = получили настоящее имя ответственного (или движок
            # квалифицировал как «заинтересован»). Только для v2.
            algo_v2 = getattr(camp, "algo_version", "v2") == "v2"
            got_lpr = result.client_status == "interested" or self._got_lpr_name(call_id)
            if algo_v2 and not got_lpr and await self._client_has_extra_phones(client_id):
                logger.info(
                    f"Client {client_id}: ответили, но имя ЛПР не получено "
                    f"(status={result.client_status}) → пробуем следующий номер"
                )
                # Разговор состоялся — привязываем его к клиенту, иначе в панели
                # у клиента не открыть расшифровку этого звонка (раньше call_id
                # сохранялся только при статусе DONE, и расшифровки «пропадали»).
                await campaign_service.attach_call(
                    client_id, call_id=call_id,
                    client_status=result.client_status, summary=result.summary,
                    duration=int(getattr(result, "duration", 0) or 0),
                )
                await self._schedule_retry_or_fail(client_id, failed_status="no_lpr_name")
                return
            uniqueid = getattr(result, "uniqueid", "") or ""
            recording_url = await self._fetch_recording_url(uniqueid)
            await campaign_service.mark_result(
                client_id, ClientStatus.DONE, call_id=call_id,
                client_status=result.client_status, summary=result.summary,
                duration=int(getattr(result, "duration", 0) or 0),
                ended_at=time.time(),
                asterisk_uniqueid=uniqueid,
                recording_url=recording_url,
            )
        else:
            # no_answer / busy / failed → перезвон или провал
            await self._schedule_retry_or_fail(client_id, failed_status=result.status)

    async def _client_has_extra_phones(self, client_id: int) -> bool:
        """Есть ли у контакта ещё не испробованные запасные номера."""
        from app.services.db import session_scope
        from app.services.models import Client
        async with session_scope() as s:
            c = await s.get(Client, client_id)
            return bool(c and _safe_json_list(c.extra_phones))

    def _got_lpr_name(self, call_id: str) -> bool:
        """Узнал ли движок v2 настоящее имя ЛПР в этом звонке."""
        try:
            from app.services.script_dialogue_v2 import is_valid_lpr_name
            outcome = registry.script_v2_engine.get_outcome(call_id)
            return is_valid_lpr_name((outcome.get("data") or {}).get("name"))
        except Exception:
            return False

    async def _fetch_recording_url(self, uniqueid: str) -> str:
        """Best-effort: получить URL записи разговора из CDR АТС (res24).

        Требует боевого окружения (живая АТС + заполненный uniqueid). При любой
        ошибке или отсутствии данных возвращает пустую строку — запись просто не
        показывается в дашборде.
        """
        if not uniqueid:
            return ""
        try:
            from app.services.telephony.res24_client import Res24Client
            client = Res24Client()
            try:
                cdr = await client.cdr(uniqueid)
                if cdr and cdr.get("record"):
                    return client.recording_url(cdr["record"])
            finally:
                await client.aclose()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"recording_url fetch failed (uniqueid={uniqueid}): {e}")
        return ""

    async def _schedule_retry_or_fail(self, client_id: int, failed_status: str = "failed",
                                      attempts_hint=None):
        """Обрабатывает недозвон: сначала пробует следующий номер контакта, затем —
        обычный перезвон с паузой; когда всё исчерпано — помечает провал.

        Если у контакта было несколько номеров (``extra_phones``), при недозвоне
        (занято/неответ/ошибка) переключаемся на следующий номер и набираем его
        как можно скорее. Успешный дозвон обрабатывается отдельно (``mark_result``
        со статусом DONE), поэтому сюда попадают только неуспешные попытки.
        """
        from app.services.db import session_scope
        from app.services.models import Client
        async with session_scope() as s:
            c = await s.get(Client, client_id)
            if c is None:
                return

            # 1) Есть неиспробованные альтернативные номера — переключаемся на следующий.
            extras = _safe_json_list(c.extra_phones)
            if extras:
                next_phone = extras.pop(0)
                c.phone = next_phone[:64]
                c.extra_phones = json.dumps(extras, ensure_ascii=False)
                c.route = resolve(next_phone).route.value
                c.status = ClientStatus.PENDING.value
                c.next_attempt_at = time.time()  # набрать следующий номер как можно скорее
                logger.info(
                    f"Client {client_id}: недозвон ({failed_status}) → следующий номер {next_phone}"
                )
                return

            # 2) Номера кончились — обычная логика перезвона/провала.
            if c.attempts >= dialer_settings.max_retries:
                c.status = ClientStatus.FAILED.value
            else:
                c.status = ClientStatus.CALLBACK.value
                c.next_attempt_at = time.time() + dialer_settings.retry_backoff_base * c.attempts


def _safe_json(text: str) -> dict:
    try:
        return json.loads(text or "{}")
    except json.JSONDecodeError:
        return {}


def _safe_json_list(text: str) -> list:
    """Разбирает JSON-список доп. номеров; при ошибке — пустой список."""
    try:
        val = json.loads(text or "[]")
        return list(val) if isinstance(val, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


# Синглтон диалера
dialer = Dialer()
