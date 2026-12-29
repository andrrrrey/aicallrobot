"""SIP-агент на pjsua2 (PJSIP) — устойчивый бэкенд телефонии.

В отличие от pyVoIP, pjsua2 штатно отвечает на OPTIONS (qualify), корректно держит
перерегистрацию, RTP и кодеки — поэтому это целевой продакшн-вариант для работы с
реальным Asterisk заказчика.

Модель реального времени:
* медиа-callback'и pjsua2 (``onFrameReceived``/``onFrameRequested``) вызываются в
  потоке движка каждые 20 мс и должны быть **быстрыми** — они только кладут/берут
  PCM-кадры из потокобезопасных очередей;
* тяжёлая обработка (ASR → движок диалога → TTS) крутится в отдельном рабочем
  потоке на звонок и общается с asyncio-циклом через ``run_coroutine_threadsafe``.

Формат аудио порта — PCM 8 кГц, 16 бит, моно (совпадает с ``AudioPipeline``);
кодек G.711 alaw pjsua2 согласует и декодирует сам.

Интерфейс (``start/stop/ready/originate`` + ``CallResult``) совпадает с pyVoIP-
агентом, поэтому ``ConversationDriver``, диалер и роуты не меняются.
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from loguru import logger

from app.core.config import get_settings
from app.services.conversation import ConversationDriver
from app.services.telephony.base import CallResult

try:
    import pjsua2 as pj
    PJSUA2_AVAILABLE = True
except Exception as e:  # pragma: no cover - зависит от сборки образа
    PJSUA2_AVAILABLE = False
    logger.warning(f"pjsua2 недоступен — pjsua-бэкенд отключён: {e}")

# Параметры аудио (20 мс при 8 кГц/16 бит/моно = 320 байт)
_CLOCK_RATE = 8000
_CHANNELS = 1
_BITS = 16
_FRAME_USEC = 20000
_FRAME_BYTES = _CLOCK_RATE * _CHANNELS * (_BITS // 8) * _FRAME_USEC // 1_000_000  # 320
_ANSWER_TIMEOUT = 60.0
_MAX_CALL_SECONDS = 600.0
# Сколько ждать, пока доиграет уже сгенерированный звук, прежде чем класть трубку.
_PLAYBACK_DRAIN_SEC = 20.0
# Сколько ждать подтверждения разъединения, прежде чем отдать линию под новый звонок.
_RELEASE_WAIT_SEC = 3.0
_IN_QUEUE_MAX = 200   # ~4 c аудио; защита от разрастания при долгой обработке


@dataclass
class _Line:
    """SIP-линия: один экстеншен на АТС = не более одного вызова одновременно."""
    extension: str
    password: str
    account: Any = None
    registered: bool = False
    busy: bool = False
    last_used: float = 0.0


def _to_bytes(buf) -> bytes:
    """MediaFrame.buf (ByteVector/bytes) → bytes."""
    try:
        return bytes(buf)
    except Exception:
        return b""


def _to_bufvector(data: bytes):
    """bytes → pj.ByteVector для MediaFrame.buf."""
    return pj.ByteVector(data)


if PJSUA2_AVAILABLE:

    class _AudioBridgePort(pj.AudioMediaPort):
        """Кастомный аудиопорт: мост между RTP-звонком и очередями PCM."""

        def __init__(self, in_queue: "queue.Queue[bytes]", out_queue: "queue.Queue[bytes]"):
            super().__init__()
            self._in = in_queue
            self._out = out_queue
            self._residual = b""

        def onFrameReceived(self, frame):
            # Звук абонента (PCM) → очередь на распознавание
            try:
                data = _to_bytes(frame.buf)
                if data:
                    if self._in.full():
                        try:
                            self._in.get_nowait()  # дропаем самый старый кадр
                        except queue.Empty:
                            pass
                    self._in.put_nowait(data)
            except Exception:
                pass

        def flush(self):
            """Сбрасывает недопроигранный исходящий звук (для barge-in)."""
            self._residual = b""
            while True:
                try:
                    self._out.get_nowait()
                except queue.Empty:
                    break

        def onFrameRequested(self, frame):
            # Отдаём TTS абоненту кадрами по _FRAME_BYTES; если нечего — тишина
            try:
                while len(self._residual) < _FRAME_BYTES:
                    try:
                        self._residual += self._out.get_nowait()
                    except queue.Empty:
                        break
                if len(self._residual) >= _FRAME_BYTES:
                    chunk = self._residual[:_FRAME_BYTES]
                    self._residual = self._residual[_FRAME_BYTES:]
                else:
                    chunk = self._residual + b"\x00" * (_FRAME_BYTES - len(self._residual))
                    self._residual = b""
                frame.type = pj.PJMEDIA_FRAME_TYPE_AUDIO
                frame.buf = _to_bufvector(chunk)
                frame.size = len(chunk)
            except Exception:
                pass

    class _Call(pj.Call):
        """Один звонок pjsua2 + сигналы состояния."""

        def __init__(self, acc, agent: "PjsuaAgent", call_id: str):
            super().__init__(acc)
            self.agent = agent
            self.call_id = call_id
            self.placed = False   # INVITE ушёл на АТС
            self.answered = threading.Event()
            self.disconnected = threading.Event()
            self.port: "_AudioBridgePort | None" = None
            self.in_queue: "queue.Queue[bytes]" = queue.Queue(maxsize=_IN_QUEUE_MAX)
            self.out_queue: "queue.Queue[bytes]" = queue.Queue()
            self._audmed = None
            # Последний SIP-код/причина ответа АТС (для диагностики отказов).
            self.last_code = 0
            self.last_reason = ""

        def onCallState(self, prm):
            try:
                ci = self.getInfo()
            except Exception:
                return
            try:
                self.last_code = int(getattr(ci, "lastStatusCode", 0) or 0)
                self.last_reason = getattr(ci, "lastReason", "") or ""
            except Exception:
                pass
            state = ci.state
            if state == pj.PJSIP_INV_STATE_CONFIRMED:
                self.answered.set()
            elif state == pj.PJSIP_INV_STATE_DISCONNECTED:
                self.answered.set()      # разблокировать ожидание
                self.disconnected.set()

        def onCallMediaState(self, prm):
            try:
                ci = self.getInfo()
            except Exception:
                return
            for i, mi in enumerate(ci.media):
                if mi.type == pj.PJMEDIA_TYPE_AUDIO and mi.status == pj.PJSUA_CALL_MEDIA_ACTIVE:
                    try:
                        am = pj.AudioMedia.typecastFromMedia(self.getMedia(i))
                    except Exception:
                        continue
                    if self.port is None:
                        self.port = _AudioBridgePort(self.in_queue, self.out_queue)
                        fmt = pj.MediaFormatAudio()
                        fmt.type = pj.PJMEDIA_TYPE_AUDIO
                        fmt.clockRate = _CLOCK_RATE
                        fmt.channelCount = _CHANNELS
                        fmt.bitsPerSample = _BITS
                        fmt.frameTimeUsec = _FRAME_USEC
                        self.port.createPort("aibridge", fmt)
                    self._audmed = am
                    # remote → наш порт (onFrameReceived); наш порт → remote (onFrameRequested)
                    am.startTransmit(self.port)
                    self.port.startTransmit(am)

    class _Account(pj.Account):
        def __init__(self, line: _Line):
            super().__init__()
            self.line = line

        def onRegState(self, prm):
            try:
                self.line.registered = (prm.code // 100 == 2) and self.getInfo().regIsActive
            except Exception:
                self.line.registered = False
            logger.info(f"pjsua2 регистрация {self.line.extension}: "
                        f"code={getattr(prm, 'code', '?')} "
                        f"reg_active={self.line.registered}")


class PjsuaAgent:
    """SIP-агент на pjsua2 (интерфейс совместим с pyVoIP-агентом)."""

    def __init__(self):
        self._ep = None
        self._lines: list[_Line] = []
        self._lines_lock = threading.Lock()
        # Свой пул: звонок держит поток до конца разговора и не должен отбирать
        # потоки у остальных задач (база знаний, правки скрипта).
        self._executor: ThreadPoolExecutor | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._started = False
        self._active = 0
        self._active_lock = threading.Lock()
        # Активные драйверы разговоров по call_id — для внешнего сброса звонка.
        self._drivers: dict[str, ConversationDriver] = {}
        self._drivers_lock = threading.Lock()

    def hangup(self, call_id: str) -> bool:
        """Внешний сброс разговора: помечает драйвер на завершение.

        Цикл разговора проверяет ``should_end`` и завершает звонок (кладёт трубку)
        в течение ~0.5 с. Потоково-безопасно (простое присваивание атрибута).
        """
        with self._drivers_lock:
            driver = self._drivers.get(call_id)
        if driver is None:
            return False
        driver.should_end = True
        logger.info(f"pjsua: запрошен сброс разговора call_id={call_id}")
        return True

    # --- Жизненный цикл ---

    def start(self, loop: asyncio.AbstractEventLoop):
        if not PJSUA2_AVAILABLE:
            logger.warning("pjsua-агент не запущен: pjsua2 недоступен в образе")
            return
        settings = get_settings()
        accounts = settings.sip_accounts
        if not settings.sip_server or not accounts:
            logger.info("pjsua-агент не сконфигурирован (sip_server/sip_extension пусты) — пропуск")
            return
        self._loop = loop
        try:
            ep = pj.Endpoint()
            ep.libCreate()
            ep_cfg = pj.EpConfig()
            ep_cfg.logConfig.level = 4 if settings.sip_debug else 2
            ep_cfg.uaConfig.threadCnt = 1
            ep.libInit(ep_cfg)

            tcfg = pj.TransportConfig()
            tcfg.port = 5060
            if settings.sip_local_ip:
                tcfg.boundAddress = settings.sip_local_ip
                tcfg.publicAddress = settings.sip_local_ip
            ep.transportCreate(pj.PJSIP_TRANSPORT_UDP, tcfg)
            ep.libStart()
            # Контейнер без звуковой карты — используем null-устройство,
            # звук ходит только через кастомный AudioMediaPort.
            try:
                ep.audDevManager().setNullDev()
            except Exception:
                pass
            self._ep = ep

            for ext, password in accounts:
                line = _Line(ext, password)
                try:
                    self._create_account(line, settings.sip_server)
                except Exception as e:
                    # Ошибка одной учётки не должна отключать остальные линии.
                    logger.error(f"pjsua-агент: не удалось создать линию {ext}: {e}")
                self._lines.append(line)
            self._executor = ThreadPoolExecutor(
                max_workers=len(self._lines), thread_name_prefix="sip-call",
            )
            self._started = True
            logger.info(
                f"pjsua-агент запущен: {', '.join(ln.extension for ln in self._lines)}"
                f"@{settings.sip_server} "
                f"(myIP={settings.sip_local_ip or 'auto'}), ждём регистрацию…"
            )
        except Exception as e:
            logger.error(f"pjsua-агент: ошибка инициализации: {e}")
            self._started = False

    @staticmethod
    def _create_account(line: _Line, server: str):
        acc_cfg = pj.AccountConfig()
        acc_cfg.idUri = f"sip:{line.extension}@{server}"
        acc_cfg.regConfig.registrarUri = f"sip:{server}"
        cred = pj.AuthCredInfo("digest", "*", line.extension, 0, line.password)
        acc_cfg.sipConfig.authCreds.append(cred)
        line.account = _Account(line)
        line.account.create(acc_cfg)

    def stop(self):
        self._started = False
        try:
            if self._ep is not None:
                self._ep.libDestroy()
        except Exception as e:
            logger.warning(f"pjsua-агент: ошибка остановки: {e}")
        self._ep = None
        self._lines = []
        if self._executor is not None:
            self._executor.shutdown(wait=False)
            self._executor = None

    # --- Линии ---

    @property
    def _registered(self) -> bool:
        return any(ln.registered for ln in self._lines)

    @property
    def ready(self) -> bool:
        """Готов ли робот звонить: зарегистрирована хотя бы одна линия."""
        return self._started and self._registered

    @property
    def lines_ready(self) -> int:
        """Сколько линий зарегистрировано (включая занятые разговором)."""
        return sum(ln.registered for ln in self._lines) if self._started else 0

    @property
    def lines_busy(self) -> int:
        return sum(ln.busy for ln in self._lines)

    def lines_status(self) -> list[dict]:
        return [
            {"extension": ln.extension, "registered": ln.registered, "busy": ln.busy}
            for ln in self._lines
        ]

    def _acquire_line(self) -> _Line | None:
        """Занимает свободную линию; из нескольких — ту, что дольше отдыхала
        (равномерная нагрузка на сим-карты)."""
        with self._lines_lock:
            free = [ln for ln in self._lines if ln.registered and not ln.busy]
            if not self._started or not free:
                return None
            line = min(free, key=lambda ln: ln.last_used)
            line.busy = True
            return line

    def _release_line(self, line: _Line):
        with self._lines_lock:
            line.busy = False
            line.last_used = time.time()

    def _register_thread(self):
        """Регистрирует текущий (внешний) поток в pjsua2, если нужно."""
        try:
            if not self._ep.libIsThreadRegistered():
                self._ep.libRegisterThread(threading.current_thread().name)
        except Exception:
            pass

    # --- Исходящий звонок ---

    async def originate(self, call_id: str, session, scenario, number: str,
                        greeting: str = "", voice_config: dict | None = None) -> CallResult:
        line = self._acquire_line()
        if line is None:
            return CallResult(status="no_line", reason="нет свободной SIP-линии")
        loop = asyncio.get_running_loop()
        try:
            future = self._executor.submit(
                self._place_and_run, line, call_id, session, scenario, number, greeting,
                voice_config or {},
            )
        except Exception:
            self._release_line(line)
            raise
        # Линию освобождает поток звонка, а не эта корутина: при её отмене
        # разговор ещё продолжается, и отдавать линию новому вызову нельзя.
        return await asyncio.wrap_future(future, loop=loop)

    def _place_and_run(self, line, call_id, session, scenario, number, greeting,
                       voice_config) -> CallResult:
        call = None
        try:
            self._register_thread()
            call = _Call(line.account, self, call_id)
            logger.info(f"Call {call_id}: набор {number} с линии {line.extension}")
            return self._dial_and_talk(
                call, call_id, session, scenario, number, greeting, voice_config,
            )
        finally:
            # АТС держит один вызов на экстеншен: ждём, пока прежний реально закроется.
            if call is not None and call.placed:
                self._safe_hangup(call)
                call.disconnected.wait(timeout=_RELEASE_WAIT_SEC)
            self._release_line(line)

    def _dial_and_talk(self, call, call_id, session, scenario, number, greeting,
                       voice_config) -> CallResult:
        dst = f"sip:{number}@{get_settings().sip_server}"
        try:
            call.makeCall(dst, pj.CallOpParam(True))
            call.placed = True
        except Exception as e:
            logger.error(f"pjsua makeCall failed for {number}: {e}")
            return CallResult(status="failed", reason=f"makeCall: {e}")

        # Ждём ответа абонента (CONFIRMED) либо разъединения
        if not call.answered.wait(timeout=_ANSWER_TIMEOUT) or call.disconnected.is_set():
            code = getattr(call, "last_code", 0)
            reason = getattr(call, "last_reason", "")
            # Разбираем реальный SIP-код ответа АТС:
            #  486 Busy / 600 Busy Everywhere → занято;
            #  408 Timeout / 480 / 487 / нет кода → не ответил;
            #  403/404/603 и прочие 4xx-6xx → отклонено АТС/оператором (не наш баг).
            if code in (486, 600):
                status = "busy"
            elif code in (408, 480, 487, 0):
                status = "no_answer"
            else:
                status = "failed"
            self._safe_hangup(call)
            logger.info(f"Call {call_id} not answered → {status} (SIP {code} {reason})")
            sip_reason = f"SIP {code} {reason}".strip() if code else ""
            return CallResult(status=status, reason=sip_reason)

        logger.info(f"Call {call_id} answered → ведём разговор")
        return self._run_conversation(call_id, session, scenario, call, greeting, voice_config)

    # --- Общий цикл разговора ---

    def _run_conversation(self, call_id, session, scenario, call, greeting, voice_config) -> CallResult:
        loop = self._loop
        started = time.time()
        with self._active_lock:
            self._active += 1

        async def send_audio(chunk: bytes):
            call.out_queue.put(chunk)

        def flush_audio():
            # Сброс очереди воспроизведения + остаточного буфера порта (barge-in).
            while True:
                try:
                    call.out_queue.get_nowait()
                except queue.Empty:
                    break
            if call.port is not None:
                try:
                    call.port.flush()
                except Exception:
                    pass

        def audio_pending() -> bool:
            # Есть ли ещё непроигранный исходящий звук (робот фактически говорит).
            return not call.out_queue.empty()

        def flush_input():
            # Выбрасываем входящие кадры, накопленные за время речи робота: на
            # телефонной линии нет эхоподавления, и это наше собственное эхо.
            while True:
                try:
                    call.in_queue.get_nowait()
                except queue.Empty:
                    break

        driver = ConversationDriver(
            call_id=call_id, session=session, scenario=scenario, send_audio=send_audio,
            flush_audio=flush_audio, audio_pending=audio_pending, flush_input=flush_input,
        )
        if voice_config:
            driver.set_tts_config(voice_config)
        with self._drivers_lock:
            self._drivers[call_id] = driver

        # Ждём, пока установится медиа-порт (onCallMediaState)
        waited = 0.0
        while call.port is None and waited < 5.0 and not call.disconnected.is_set():
            time.sleep(0.1)
            waited += 0.1

        if greeting:
            self._await(loop, driver.speak(greeting))
            # Приветствие проигрывается блокирующе, до старта цикла чтения —
            # за это время очередь набивается эхом нашей же реплики. Чистим.
            flush_input()

        # Сторож тишины живёт в общем event loop (задачу создаём оттуда).
        loop.call_soon_threadsafe(driver.start_watchdog)

        try:
            while True:
                if call.disconnected.is_set() or driver.should_end:
                    break
                if time.time() - started > _MAX_CALL_SECONDS:
                    logger.warning(f"Call {call_id} превысил лимит длительности")
                    break
                try:
                    chunk = call.in_queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                self._await(loop, driver.feed_chunk(chunk))
        finally:
            # Даём договорить: TTS генерируется в разы быстрее, чем звучит, и в
            # момент should_end прощальная реплика ещё лежит в очереди
            # воспроизведения. Без этого собеседник слышит обрыв на полуслове.
            self._drain_playback(call)
            with self._drivers_lock:
                self._drivers.pop(call_id, None)
            status, summary = "unknown", ""
            try:
                status, summary = self._await(loop, driver.finalize())
            except Exception as e:
                logger.error(f"finalize failed for {call_id}: {e}")
            self._safe_hangup(call)
            with self._active_lock:
                self._active = max(0, self._active - 1)
            return CallResult(
                status="answered", client_status=status, summary=summary,
                duration=time.time() - started,
            )

    @staticmethod
    def _drain_playback(call, timeout: float = _PLAYBACK_DRAIN_SEC) -> None:
        """Ждёт, пока доиграет уже сгенерированный исходящий звук (но не дольше
        ``timeout``). Если абонент положил трубку — выходим сразу."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if call.disconnected.is_set() or call.out_queue.empty():
                break
            time.sleep(0.1)
        # Хвост в буфере самого порта (< 1 кадра) — 20 мс, добираем с запасом.
        time.sleep(0.2)

    def _safe_hangup(self, call):
        if call.disconnected.is_set():
            return
        try:
            call.hangup(pj.CallOpParam(True))
        except Exception:
            pass

    @staticmethod
    def _await(loop: asyncio.AbstractEventLoop, coro):
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result()


# Синглтон агента
pjsua_agent = PjsuaAgent()
