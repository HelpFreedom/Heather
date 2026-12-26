"""Ядро Хизер (поток asyncio): разговор, нервная система, сон, разрешения.

Связь с интерфейсом — через объект ui (его методы потокобезопасны: сами уходят в поток GTK).
Интерфейс зовёт ядро через Core.submit(...).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import time
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path

from . import autorun, claude, config, image_delivery, media, memory, modefile, modules, study, world
from . import quota, reminders
from . import behavior_rules, browser_bridge, firefox, session_activity, settings
from .control import Control
from .desktop import DELIVERED_KEY, Desktop
from .devices import Devices, MODE_RU, TALK
from .turn_runner import TurnRunner, service_reply
from .usage import Usage
from .inbox import Inbox
from .attention import (Attention, HOME_KINDS, NEXT_PULSE_KEY, WAKES_KEY, WAKES_KEEP,
                        duty_instruction, duty_text)
from .turn_context import (TurnContext, norm_title, _ago, open_items, now_expectations,
                           WAKE_BOUNDARY_KEY, ACTIVITY_SAVE_SEC, NOTES_KEY, _event_text,
                           RECENT_TALK_CHARS, RECENT_TALK_MINUTES, RECENT_TALK_LIMIT)
from .history import History, ROTATE_KEY, DAY_RAW_CHARS, BACKUPS_KEEP, session_logs_dir, _forget_logs
from .model_session import (ModelSession, HANDOFF_KEY, HANDOFF_FRESH_SEC, FILTERED_AT_KEY,
                            REJECTED_IDS_KEY, RECOVERY_IDS_KEY, JUNK_REPLIES, SILENT)
from .reply_delivery import ReplyDelivery
from .tool_router import ToolRouter
from .followup import Followup
from .memory_engine import service as memory_service
from .homewatch import HomeWatch
from .listen import Listener, ListenError
from .phone import PhoneServer
from .store import Store
from .voice import Voice
from .wl import WaylandSenses

log = logging.getLogger("heather.brain")

class Core(Inbox, TurnRunner, ModelSession, Devices, ReplyDelivery, ToolRouter,
           TurnContext, Attention, History, Control, Desktop, Usage):
    # значения по умолчанию для полей, которых может не быть у облегчённых ядер в тестах
    session_ctx = 0                 # размер контекста сессии разговора (токены, последний запрос)
    resumed_at = 0.0                # когда компьютер проснулся в последний раз
    _turn_use: dict | None = None   # расход текущей реплики по моделям
    _handoff_lock: asyncio.Lock | None = None
    home: HomeWatch | None = None   # присмотр за кубом и музыкой, когда хозяина нет

    study: study.Study | None = None
    memory: memory.Memory | None = None
    turn_study_uses: dict | None = None
    turn_practical_message: int | None = None  # survives the first stream event that marks delivery
    turn_script_draft = b""
    memory_next: memory_service.Engine | None = None
    turn_memory_depth = 0
    turn_auto_recall: object | None = None
    behavior: behavior_rules.Registry | None = None
    firefox: browser_bridge.BrowserBridge | None = None
    turn_behavior: dict | None = None
    turn_cjk_ok = False
    turn_buffered_web = False
    turn_buffered_language = False
    turn_used_tool = False
    drawing_plan = None
    quota_monitor = None
    browser_declined = False
    turn_generation = 0
    _voice_request = 0
    _forget_revision = 0
    turn_behavior_remembered = False
    started_at = 0.0                # когда запущен демон

    def __init__(self, loop: asyncio.AbstractEventLoop, ui):
        self.loop = loop
        self.ui = ui
        self.store = Store(config.DB)
        if quota.enabled():
            self.quota_monitor = quota.Monitor()
        self.store.work.recover()
        self._backlog = self.store.pending_replies()
        self._timer_backlog = self.store.pending_timers()
        self._recovered = asyncio.Event()
        if not self._backlog:
            self._recovered.set()
        self.behavior = behavior_rules.Registry(config.STATE)
        self.voice = Voice()
        self.prefs = config.load_prefs()
        self.voice.volume = voice_volume_of(self.prefs)
        self.mode = self.store.get("mode", "text")
        self.outputs: list[dict] = []
        self.away = False
        self.away_since = 0.0
        self.deep_idle = False
        self.recording = False
        self.view = "hidden"                 # что сейчас показывает окно (сообщает ui)
        self.busy = False
        self.chat: claude.ChatProcess | None = None
        self.turn_lock = asyncio.Lock()
        self.cards: dict[str, dict] = {}     # id → {kind, future, ...}
        self.turn_atts: list[dict] | None = None
        self.pending_present: list[dict] = []
        self.bubble_timer: asyncio.TimerHandle | None = None
        self.bubble_count = 0
        self.focus: tuple[str, str] | None = None
        self.focus_since = 0.0
        self.focus_task: asyncio.Task | None = None
        self.recent = deque(maxlen=60)       # последние события для нервной системы
        self.last_triage = 0.0
        self.last_activity = self.store.get("last_activity", time.time())
        self._last_activity_saved = 0.0
        self.wl: WaylandSenses | None = None
        self.sensors = modules.Sensors(self._sensor_line)
        self.sensors.on_failed = lambda name, why: self._note(
            f"Датчик модуля «{name}» остановлен. {why}")
        self.sleeping = False
        self.restart_chat = False
        self.session_ctx = int(self.store.get("session_ctx") or 0)
        self.home = HomeWatch(self)
        self.followup = Followup(self)      # дописки после паузы в разговоре
        self.autorun = autorun.Autorun(self)  # авторежим: она сама ведёт дело по шагам
        self.study = study.Study(self)
        self.memory = memory.Memory(self)
        self.turn_abort = False                # шаг авторежима оборвали (стоп или его сообщение)
        self.started_at = time.time()
        self.urgent_seen: dict[str, float] = {}
        self.wl_reconnecting = False
        self.duty_pending: dict[str, list[tuple[str, str, bool]]] = {}
        self.triage_deferred: dict[str, list[str]] = {}    # события, попавшие в паузу проверок
        self.triage_later: asyncio.Task | None = None
        self.speech_wanted = False
        self.speech = None                      # SpeechSession текущей реплики
        self.turn_service = False
        self.turn_final = ""
        self.last_finish_summary = ""          # итог её последней служебной реплики (этап 3)
        self.turn_finish: dict | None = None
        self.turn_failed = False
        self.turn_source = ""
        self.turn_slept = False
        self.slept_mid_turn = False
        self.suspend_after_turn = False
        self.deep_proc = None
        self.next_pulse_at = 0.0
        self.server: asyncio.AbstractServer | None = None
        self.stopping = False
        self.mode_path: Path | None = config.STATE / "mode.json"   # режим для модулей
        # голосовой разговор: уши (процесс распознавания), глушение микрофона на её голос
        self.listener: Listener | None = None
        self.listen_gen = 0                    # поколение: устаревший запуск ушей не в счёт
        self.listen_state = "off"
        self.screen_locked = False
        self.audio_playing = 0                 # сколько её звуков сейчас звучит
        self.hushed = False                    # «замолчи»: микрофон включить почти сразу
        self.turn_msg_id: int | None = None    # сообщение хозяина, на которое идёт ответ
        self.hush_turn = False                 # «замолчи» посреди её ответа: не озвучивать его
        # телефон: сервер связи и откуда сейчас слушают уши ("pc" — микрофон компьютера,
        # иначе id телефона: «включить» последним нажали там)
        self.phone: PhoneServer | None = None
        self.voice_src: str | None = None
        # хозяин сейчас на телефоне (последнее написал оттуда): её голос идёт в телефон, колонки
        # компьютера молчат до явного взаимодействия с чатом на ПК.
        self.phone_dev: str | None = self.store.get("chat_phone") or None
        self.on_phone = bool(self.phone_dev)
        self.voice.gate = self._speech_gate
        self.voice.on_audio_start = self._audio_start
        self.voice.on_audio_end = self._audio_end

    # ------------------------------------------------------------------ запуск
    async def start(self) -> None:
        config.ensure_dirs()
        self._ensure_git()
        self.server = await asyncio.start_unix_server(self._ctl_conn, path=str(config.CTL_SOCK))
        os.chmod(config.CTL_SOCK, 0o600)
        if not config.DEV:
            bridge = firefox.Firefox(config.RUNTIME, approve=self._browser_approval,
                                     allowed=lambda: not (self.recording or self.screen_locked or self.stopping))
            try:
                await bridge.start()
                self.firefox = bridge
            except OSError:
                log.warning("локальное подключение Firefox недоступно")
        self.autorun.resume_study()
        try:
            self.wl = WaylandSenses(self.loop, self._on_outputs, self._on_idle,
                                    self.prefs["away_minutes"], self.prefs["sleep_idle_hours"])
            self.wl.start()
        except Exception:
            log.exception("датчики Wayland не запустились — работаю без них")
            self.wl = None
        if self.mode in TALK:
            # микрофон сам не включается — ни после перезапуска, ни после перезагрузки
            self.mode = "both"
            self.store.set("mode", "both")
            self._note("🎙 Голосовой разговор выключился вместе с программой — микрофон сама "
                       "не включаю. Включить снова — в веере.")
        if self.store.get(DELIVERED_KEY) is None:
            last = self.store.last_message("user")
            self.store.set(DELIVERED_KEY, last["id"] if last else 0)
        self.ui.set_tray(mode=self.mode, unread=0 if self.on_phone else self.store.unread_count(),
                         busy=False, mic=False)
        self._mode_file()
        if not config.DEV:                     # тестовый экземпляр телефону не виден
            try:
                self.phone = PhoneServer(self._phone_cmd, self._phone_audio, self._phone_hello,
                                         self._phone_gone)
                self.phone.on_status = self._phone_status
                await self.phone.start()
            except Exception:  # noqa: BLE001 — без телефона Хизер живёт как раньше
                log.exception("связь с телефоном не поднялась")
                self.phone = None
        try:
            settings.reapply(self.prefs)       # выбор хозяина для модулей — обратно в их файлы
        except Exception:  # noqa: BLE001
            log.exception("настройки модулей не применились")
        self.sensors.sync()
        if self._backlog or getattr(self, "_timer_backlog", None):
            self.spawn(self._resume_queue())
        if self.memory is not None:
            self.memory.tick()
        for coro in (self._recording_loop(), self._pulse_loop(), self._maintenance_loop(),
                     self._mode_file_loop()):
            self.spawn(coro)
        if not config.DEV:
            self.spawn(image_delivery.run(self))
        if self.quota_monitor:
            self.spawn(self._quota_loop())
        self.spawn(self._after_start())
        log.info("Хизер проснулась%s", " (тестовый режим)" if config.DEV else "")

    async def refresh_world(self) -> None:
        """memory/world.md: блок «Сейчас» (мониторы, модули, место) — если факты изменились."""
        try:
            await asyncio.to_thread(world.write, list(self.outputs),
                                    MODE_RU.get(self.mode, self.mode), self.voice.available)
        except Exception:  # noqa: BLE001 — карта мира не должна ронять ядро
            log.exception("world.md не обновился")

    async def _after_start(self) -> None:
        self.loop.call_later(10, lambda: self.spawn(self.refresh_world()))
        self._samples_soon()
        await asyncio.sleep(3)
        if not config.DEV and not self.store.get("born"):
            born = _read_born()
            if born:
                self.store.set("born", born)
                self.store.set("last_sleep", time.time())
                log.info("база новая, но это не первый запуск (родилась %s)",
                         datetime.fromtimestamp(born).strftime("%d.%m.%Y"))
            else:
                await self._birth()
                return
        elif not config.DEV and not _read_born():
            _write_born(float(self.store.get("born")))
        # компьютер включили / перезапустили демон
        gap = time.time() - self.last_activity
        if gap >= self.prefs["sleep_idle_hours"] * 3600:
            self.spawn(self.maybe_sleep("старт после долгого перерыва"))
        await asyncio.sleep(60)
        self.add_event("startup", {"after_hours": round(gap / 3600, 1)})
        last = self.store.last_message()
        if last and time.time() - last["ts"] < 5 * 60:
            return                       # уже разговаривают — повод «запустилась» ни к чему
        await self.triage("startup", f"Компьютер включён (или Хизер перезапущена); до этого "
                                     f"хозяина не было {_ago(gap)}.")

    async def stop(self) -> None:
        self.stopping = True
        self.autorun.close()
        if self.firefox is not None:
            await self.firefox.close()
        if self.memory_next is not None:
            await self.memory_next.close()
        if self.study is not None:
            self.study.cancel_step()
        if self.memory is not None:
            await self.memory.close()
        self.voice.stop()
        await self._listen_off()
        if self.phone:
            await self.phone.stop()
        self.sensors.stop_all()
        if self.chat:
            await self.chat.stop()
        if self.wl:
            self.wl.stop()
        if self.server:
            self.server.close()
        try:
            config.CTL_SOCK.unlink()
        except OSError:
            pass
        self.store.set("last_activity", self.last_activity)

    def submit(self, coro) -> None:
        """Из потока GTK: запустить корутину в ядре (ошибки — в журнал, не в пустоту)."""
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        fut.add_done_callback(_log_failure)

    def spawn(self, coro) -> asyncio.Task:
        """Фоновая задача ядра с журналом ошибок."""
        t = self.loop.create_task(coro)
        t.add_done_callback(_log_failure)
        return t

    # ------------------------------------------------------------------ git памяти
    def _git(self, *args, check=False) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "--git-dir", str(config.HOME / ".git"), "--work-tree", str(config.HOME), "-C", str(config.HOME), "-c", "user.name=Хизер",
                               "-c", "user.email=heather@localhost", *args],
                              capture_output=True, text=True, timeout=60, check=check)

    def _ensure_git(self) -> None:
        gi = config.HOME / ".gitignore"
        if not gi.exists():
            gi.write_text("media/\nstate/\nstate-dev/\ntmp/\nmodules/.old/\n"
                          "__pycache__/\n*.pyc\n", "utf-8")
        if config.DEV:
            return
        if not (config.HOME / ".git").exists():
            self._git("init", "-q", check=True)
            self.commit("начало: личность, правила и стартовая память")

    def commit(self, message: str) -> None:
        # Git must never walk up to the source checkout when the local repository is absent.
        if config.DEV or not (config.HOME / ".git").is_dir():
            return
        try:
            self._git("add", "-A")
            r = self._git("commit", "-q", "-m", message)
            if r.returncode == 0:
                log.info("память: коммит «%s»", message)
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("git: %s", e)

    # ------------------------------------------------------------------ рождение
    async def _birth(self) -> None:
        now = time.time()
        self.store.set("born", now)
        self.store.set("last_sleep", now)
        _write_born(now)
        us = config.MEMORY / "us.md"
        try:
            text = us.read_text("utf-8")
            text = text.replace("День первого запуска: ____",
                                f"День первого запуска: {datetime.now():%d.%m.%Y, %H:%M}")
            us.write_text(text, "utf-8")
        except OSError as e:
            log.warning("не вписала день рождения: %s", e)
        self.commit("рождение")
        log.info("первый запуск — день рождения")
        # после перезагрузки сеть и прокси могут подняться не сразу — пробуем, пока не скажет
        for attempt in range(10):
            text = await self._birth_greeting()
            if text:
                return
            log.warning("приветствие не получилось (попытка %d) — повторю через 30 с", attempt + 1)
            await asyncio.sleep(30)

    async def _birth_greeting(self) -> str:
        return await self.run_turn(self._header() + "\n" +
            "[Первый запуск] Поздоровайся с пользователем в соответствии с локальным профилем. "
            "Не предполагай прежнего знакомства или общих воспоминаний.", source="initiative")

    # ------------------------------------------------------------------ голосовой разговор
    # Уши (listen.py) работают, только пока режим «голосовой разговор». Блокировка экрана,
    # запись экрана, сон компьютера, звонок (микрофон взял другой), любая ошибка ушей —
    # уши гаснут сразу, режим откатывается на «голос и текст» с одной строкой в чат. Сами
    # они больше не включаются: только хозяин, выбрав режим снова.
    async def _listen_on(self, src: str = "pc") -> None:
        request = self._voice_request
        phone = src != "pc"
        locked = self.screen_locked
        probe = getattr(self.ui, "locked_hint", None)
        if probe is not None and not phone:    # свежий LockedHint, а не запомненный сигнал:
            try:                               # Unlock от logind приходит не всегда
                fresh = await asyncio.to_thread(probe)
                if request != self._voice_request:
                    return
                if fresh is not None:
                    locked = self.screen_locked = fresh
            except Exception:  # noqa: BLE001
                log.exception("LockedHint не прочитался")
        if request != self._voice_request:
            return
        # с телефона блокировка экрана компьютера не мешает: на прогулке он всегда заблокирован
        why = ("идёт запись экрана" if self.recording else
               "экран заблокирован" if locked and not phone else
               "телефон не на связи" if phone and (self.phone is None or
                                                    self.phone.device_client(src) is None) else "")
        if why:
            await self._voice_off(why)
            return
        await self._listen_off(switching_to=src)
        if self.memory_next is not None:
            await self.memory_next.cancel_background()
        if request != self._voice_request or self.mode not in TALK:
            return
        self.listen_gen += 1
        gen = self.listen_gen
        self.voice_src = src
        self._mode_file()
        lis = Listener(lambda ev: self._on_listen_event(lis, ev),
                       source="phone" if phone else "mic")
        self.listener = lis
        if phone:
            self.phone_dev = src
            self._at_phone()
            ph = self.phone
            self.voice.remote_player = lambda: ph.player(src)   # её голос — в наушники
            ph.send_device(src, {"type": "talk", "on": True, "walk": self.mode == "walk"})
        self._listen_ui("loading")
        try:
            await lis.start()
        except Exception as e:  # noqa: BLE001 — любая поломка: откат с одной строкой, не зависание
            if not isinstance(e, ListenError):
                log.exception("уши не запустились")
                await lis.stop()
                e = ListenError("crash", type(e).__name__)
            if gen != self.listen_gen:
                return                       # режим уже сменили — молча
            self.listener = None
            await self._voice_off("идёт запись экрана" if e.code == "recording" else e.human())
            return
        if gen != self.listen_gen or self.mode not in TALK:
            await lis.stop()                 # пока грузилась модель, режим сменили
            return
        if self.audio_playing and not self.voice.speaking:
            log.warning("счётчик её звуков сбился (%d) — сбрасываю", self.audio_playing)
            self.audio_playing = 0            # иначе микрофон остался бы глух навсегда
        if self.audio_playing:                # включили посреди её реплики — не слушать эхо
            lis.mute()
        self._listen_ui("listening")
        log.info("голосовой разговор: слушаю")

    async def _listen_off(self, *, switching_to=None) -> None:
        self.listen_gen += 1
        generation = self.listen_gen
        src, self.voice_src = self.voice_src, None
        if src is not None:
            self._mode_file()
        if self.voice.remote_player is not None:
            self.voice.remote_player = None
            self.voice.stop()                  # её голос в наушниках обрывается вместе с разговором
        if src not in (None, "pc") and self.phone is not None:
            event = {"type": "talk", "on": False}
            if src == switching_to:
                event["switching"] = True
            self.phone.send_device(src, event)
        lis, self.listener = self.listener, None
        if lis is not None:
            await lis.stop()
            log.info("голосовой разговор: уши выключены")
        if generation == self.listen_gen:
            self.ui.set_tray(mic=False)
            self._listen_ui("off")

    async def _voice_off(self, why: str) -> None:
        """Откат на «голос и текст» с одной строкой хозяину."""
        if self.mode not in TALK and self.listener is None:
            return
        log.warning("голосовой разговор выключен: %s", why)
        self.add_event("voice_off", {"why": why})
        await self.set_mode("both")
        self._note(f"🎙 Голосовой разговор выключен: {why}. Режим — «голос и текст».")

    def _voice_off_now(self, why: str) -> None:
        """Из синхронного кода (сон, запись экрана, блокировка): микрофон гаснет сразу,
        остальное — следом."""
        if self.listener is not None:
            self.listener.kill_now()
        if self.mode in TALK or self.listener is not None:
            self.spawn(self._voice_off(why))

    def on_lock(self, locked: bool) -> None:
        """logind: сессия заблокирована / разблокирована (Lock/Unlock или LockedHint).
        Блокировка гасит уши всегда, даже если прошлого Unlock не было."""
        if locked != self.screen_locked:
            log.info("экран %s", "заблокирован" if locked else "разблокирован")
        self.screen_locked = locked
        if locked and self.voice_src == "pc":   # разговор с телефона блокировка не трогает
            self._voice_off_now("экран заблокирован")
        if locked and self.home is not None:
            self.home.locked()

    def _on_listen_event(self, lis: Listener, ev: dict) -> None:
        if lis is not self.listener:
            return                           # уши, которые уже гасят
        t = ev.get("type")
        if t == "mic":
            self.ui.set_tray(mic=bool(ev.get("open")))
        elif t == "speech_start":
            self._listen_ui("hearing")
        elif t == "waiting_more":
            self._listen_ui("waiting")
        elif t == "held":
            self._listen_ui("held")
        elif t in ("released", "hold_expired", "idle", "unmuted"):
            self._listen_ui("held" if lis.held else "muted" if lis.muted else
                            "hearing" if lis.speaking else "listening")
        elif t == "muted":
            self._listen_ui("muted")
        elif t == "transcript":
            text = str(ev.get("text", "")).strip()
            if text and self.mode in TALK and not self.recording:
                self.spawn(self.user_message(text, [], via="voice", unsure=bool(ev.get("unsure")),
                                             phone=self.voice_src not in (None, "pc")))
        elif t == "error":
            err = ListenError(str(ev.get("code", "crash")), str(ev.get("message", "")))
            self._voice_off_now(err.human())
        elif t == "recording":
            self._voice_off_now("идёт запись экрана")
        elif t == "mic_busy":
            self._voice_off_now(f"микрофон занят другим приложением ({ev.get('app', '?')})")

    def _listen_ui(self, state: str) -> None:
        self.listen_state = state
        self._push({"type": "listen", "state": state})

    async def _speech_gate(self) -> bool:
        """Её голос не перебивает хозяина: ждать, пока он договорит (и реплика распознается)."""
        lis = self.listener
        if lis is None or not lis.running or not (lis.speaking or lis.held):
            return True
        # «подожди» — он ещё говорит, просто с паузами: ждать и его (до hold_max)
        limit = float(lis.cfg["speech_gate_timeout_s"]) + (
            float(lis.cfg["hold_max_s"]) if lis.held else 0.0)
        end = time.monotonic() + limit
        extended = lis.held
        while lis is self.listener and lis.running and (lis.speaking or lis.held):
            if lis.held and not extended:
                end += float(lis.cfg["hold_max_s"])
                extended = True
            if time.monotonic() >= end:
                return False
            try:
                await asyncio.wait_for(lis.idle_event.wait(), 0.2)
            except asyncio.TimeoutError:
                pass
            if not lis.speaking and lis.held:
                await asyncio.sleep(0.2)
        # Старый ответ не должен прозвучать на другом устройстве после ожидания.
        return lis is self.listener and lis.running and not self.hush_turn

    def _audio_start(self) -> None:
        self.audio_playing += 1
        if self.audio_playing == 1 and self.listener is not None and self.listener.running:
            self.listener.mute()             # её голос в колонках — микрофон глух

    def _audio_end(self, _cancelled: bool) -> None:
        self.audio_playing = max(0, self.audio_playing - 1)
        if self.audio_playing:
            return
        lis = self.listener
        if lis is not None and lis.running:
            lis.unmute(int(lis.cfg["hush_tail_ms"]) if self.hushed else None)
        self.hushed = False

    def voice_key(self, op: str) -> dict:
        """Хоткеи (heather-ctl) и кнопка в веере: hush — замолчать и сразу слушать;
        send-now — отправить реплику сейчас; hold — «подожди, я не договорил» (вкл/выкл)."""
        if op == "hush":
            self.hushed = True
            if self.turn_lock.locked():
                self.hush_turn = True          # ответ ещё пишется — и дальше не озвучивать
                self.speech_wanted = False
            self.voice.stop()
            lis = self.listener
            if self.audio_playing == 0:
                self.hushed = False
                if lis is not None and lis.running and lis.muted:
                    lis.unmute(int(lis.cfg["hush_tail_ms"]))
            return {"ok": True, "result": "ок"}
        lis = self.listener
        if lis is None or not lis.running:
            return {"ok": False, "result": "голосовой разговор не включён"}
        if op == "send-now":
            lis.send_now()
        elif op == "hold":
            lis.hold(None)
        return {"ok": True, "result": "ок"}

    # ------------------------------------------------------------------ карточки и разрешения
    def _card(self, kind: str, title: str, text: str, detail: str = "", yes="Разрешить",
              no="Нет", **extra) -> tuple[str, asyncio.Future]:
        cid = "c" + uuid.uuid4().hex[:10]
        fut = self.loop.create_future()
        card = {"id": cid, "title": title, "text": text, "detail": detail, "yes": yes, "no": no,
                "ts": time.time()}
        self.cards[cid] = {"kind": kind, "future": fut, "card": card, **extra}
        self._push({"type": "card", "card": card})
        if self.view != "chat" and not self._phone_conversation():
            # хозяин не в чате — позвать (как её сообщение, но без лимита)
            mon = self.choose_monitor(avoid_recorded=self.recording)
            if mon:
                self._bubble(mon, {"text": f"{title}: {text}"[:300], "ts": time.time()})
            unread = self.store.unread_count() + 1
            self.ui.set_tray(unread=unread)
            if not self.recording and self.mode != "silence":
                self.spawn(self.voice.chime(self.prefs["chime_volume"]))
        return cid, fut

    def decide_card(self, cid: str, allow: bool) -> None:
        c = self.cards.get(cid)
        if not c or c["future"].done():
            return
        c["future"].set_result(allow)
        c["card"]["decided"] = "Разрешено" if allow else "Отклонено"
        self._push({"type": "card", "card": c["card"]})

    async def permission(self, role: str, args: dict) -> str:
        tool = str(args.get("tool_name", ""))
        inp = args.get("input") or {}
        if role == "chat" and self.proactive_tool_blocked(tool):
            return json.dumps({"behavior": "deny", "message": "Для действий нужно поручение хозяина."})
        auto_step = (role == "chat" and self.autorun.on and self.turn_source == autorun.SOURCE
                     and self.turn_lock.locked() and not self.turn_abort)
        if auto_step and not self.prefs.get("auto_ask", True):
            # авторежим без кнопки (выбор хозяина в настройках): разрешить и записать в журнал
            what = "открыть программу (hands_launch)" if tool.endswith("hands_launch") else \
                f"использовать {tool.replace('mcp__mod_hands__', '')}"
            detail = str(inp.get("command", "")) if tool == "Bash" else ""
            self.add_event("permission", {"tool": tool, "detail": detail[:200], "allow": True,
                                          "auto": True})
            self.autorun.note_action(f"разрешено без кнопки: {what}" + (f" — {_clip(detail, 160)}"
                                                                       if detail else ""))
            return json.dumps({"behavior": "allow", "updatedInput": inp}, ensure_ascii=False)
        if (tool == "mcp__heather__dependency_audit" and isinstance(inp, dict)
                and inp.get("action") in ("check", "installed")
                and role == "chat" and self.turn_lock.locked() and not self.turn_abort):
            return json.dumps({"behavior": "allow", "updatedInput": inp}, ensure_ascii=False)
        if (role == "chat" and tool == "mcp__heather__firefox" and self.turn_lock.locked()
                and not self.turn_abort and isinstance(inp, dict)
                and isinstance(inp.get("action"), str) and inp["action"] in browser_bridge.OPS):
            return json.dumps({"behavior": "allow", "updatedInput": inp}, ensure_ascii=False)
        who = {"chat": "Хизер", "sleep": "Хизер (сон)"}.get(role, role)
        if tool == "Bash":
            detail = str(inp.get("command", ""))
            what = inp.get("description") or "выполнить команду"
        elif tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            detail = str(inp.get("file_path") or inp.get("notebook_path") or "")
            what = "изменить файл"
        elif tool in ("WebFetch",):
            detail = str(inp.get("url", ""))
            what = "открыть страницу"
        else:
            detail = json.dumps(inp, ensure_ascii=False)[:1500]
            what = f"использовать {tool}"
        self._set_busy(True, "ждёт твоего разрешения…")
        cid, fut = self._card("permission", f"{who} просит разрешения", str(what)[:300], detail[:3000])
        try:
            allow = await asyncio.wait_for(fut, 14 * 60)   # меньше MCP_TOOL_TIMEOUT (15 мин)
        except asyncio.TimeoutError:
            allow = False
            c = self.cards.get(cid)
            if c:
                c["card"]["decided"] = "Нет ответа — отклонено"
                self._push({"type": "card", "card": c["card"]})
        finally:
            self.cards.pop(cid, None)
            locked = self.turn_lock.locked()      # её реплика ещё идёт — снова «думает»
            self._set_busy(locked, "думает…" if locked else "рядом")
        self.add_event("permission", {"tool": tool, "detail": detail[:200], "allow": allow})
        if allow:
            return json.dumps({"behavior": "allow", "updatedInput": inp}, ensure_ascii=False)
        return json.dumps({"behavior": "deny", "message": "Хозяин не разрешил (или не ответил). "
                           "Не повторяй попытку другим способом; скажи ему, что хотела сделать."},
                          ensure_ascii=False)

    async def _restart_chat_later(self) -> None:
        """Новые инструменты модулей подключатся к разговору со следующей реплики.
        Замок разговора здесь не берётся: это зовут и из инструментов посреди её реплики."""
        self.restart_chat = True
        if not self.turn_lock.locked():
            await self._rotate_if_needed()

    def _sensor_line(self, module: str, line: str) -> None:
        log.info("[модуль %s] %s", module, line)

    # ------------------------------------------------------------------ органы чувств
    def _on_outputs(self, outs: list[dict]) -> None:
        self.outputs = outs
        self.ui.set_outputs(outs)
        active = next((o for o in outs if o["active"]), None)
        if active:
            key = (active["appid"], norm_title(active["title"]))
            if key != self.focus:
                self.focus = key
                self.focus_since = time.time()
                if self.focus_task:
                    self.focus_task.cancel()
                self.focus_task = self.spawn(self._focus_settled(key, active["name"],
                                                                            active["fullscreen"]))

    async def _focus_settled(self, key, monitor, fullscreen) -> None:
        await asyncio.sleep(20)            # окно в фокусе хотя бы 20 с — считается
        if self.focus == key:
            self.add_event("focus", {"app": key[0], "title": key[1], "monitor": monitor,
                                     "fullscreen": fullscreen})

    def _on_idle(self, kind: str, idle: bool) -> None:
        if kind in ("input", "probe"):          # чистый простой ввода — присмотру за домом
            if self.home is not None:
                self.home.on_idle(kind, idle)
            return
        if kind == "lost":
            # раньше демон здесь завершался — и вместе с ним теряли память датчики модулей;
            # теперь переподключаемся, а завершаемся, только если композитора правда нет
            self.spawn(self._reconnect_wayland())
            return
        if kind == "away":
            if idle:
                self.away, self.away_since = True, time.time()
                self.add_event("away")
                self.store.set("last_activity", self.last_activity)
            else:
                gone = time.time() - self.away_since + self.prefs["away_minutes"] * 60
                self.away = False
                # Возврат системного ввода сам по себе не переносит чат с телефона.
                self.touch_activity()
                self.add_event("back", {"minutes": round(gone / 60)})
                reminders.trigger(self, "return")
                if gone >= self.prefs["return_note_minutes"] * 60:
                    self.spawn(self.triage("back", f"Хозяин вернулся к компьютеру после "
                                                              f"{_ago(gone)} отсутствия."))
        elif kind == "deep":
            self.deep_idle = idle
            if idle:
                self.spawn(self.maybe_sleep("глубокий простой"))

    async def _reconnect_wayland(self) -> None:
        if self.wl_reconnecting:
            return
        self.wl_reconnecting = True
        try:
            for attempt in range(1, 13):           # ~1 минута
                await asyncio.sleep(5)
                if self.stopping:
                    return
                try:
                    wl = WaylandSenses(self.loop, self._on_outputs, self._on_idle,
                                       self.prefs["away_minutes"], self.prefs["sleep_idle_hours"])
                    wl.start()
                except Exception as e:  # noqa: BLE001
                    log.warning("Wayland: переподключение %d не удалось: %s", attempt, e)
                    continue
                self.wl = wl
                log.info("Wayland: переподключилась")
                return
            log.error("Wayland недоступен минуту — завершаюсь, systemd перезапустит")
            self.ui.quit()
        finally:
            self.wl_reconnecting = False

    def touch_activity(self) -> None:
        self.last_activity = time.time()
        if self.last_activity - self._last_activity_saved > ACTIVITY_SAVE_SEC:
            self._last_activity_saved = self.last_activity
            self.store.set("last_activity", self.last_activity)

    def on_system_sleep(self, going: bool) -> None:
        """logind PrepareForSleep. Сон компьютера = простой: время сна считается."""
        if going:
            self._voice_off_now("компьютер уснул")
            self.store.set("last_activity", self.last_activity)
            self.store.set("suspended_at", time.time())
            self.voice.stop()
            self.slept_mid_turn = self.turn_lock.locked()
            log.info("компьютер засыпает%s", " посреди её реплики" if self.slept_mid_turn else "")
        else:
            log.info("компьютер проснулся")
            self.add_event("resume")
            if self.slept_mid_turn and self.turn_lock.locked():
                # реплика висит на мёртвом за ночь соединении — оборвать сразу и без повтора
                self.turn_slept = True
                for proc in (self.chat, self.deep_proc):
                    if proc is not None:
                        proc.interrupt()
                log.warning("реплика, начатая до сна, оборвана после пробуждения")
            self.slept_mid_turn = False
            # соединение процесса claude за время сна умерло: следующая реплика пойдёт в свежий
            # процесс (раньше первая утренняя реплика висела в старом до перезапуска демона)
            self.resumed_at = time.time()
            if self.home is not None and self.home.away:
                self.home.gone("компьютер проснулся без хозяина")
            self.restart_chat = True
            if self.chat is not None and not self.turn_lock.locked():
                self.spawn(self._rotate_if_needed())
            gap = time.time() - self.last_activity
            if gap >= self.prefs["sleep_idle_hours"] * 3600:
                self.spawn(self.maybe_sleep("пробуждение после долгого сна"))

    async def _recording_loop(self) -> None:
        pidf = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "screenrec.pid"
        while not self.stopping:
            rec = False
            try:
                pid = pidf.read_text().split()[0]
                rec = Path(f"/proc/{pid}/comm").read_text().strip() == "wf-recorder"
            except (OSError, IndexError):
                pass
            if rec != self.recording:
                self.recording = rec
                self.add_event("recording" if rec else "recording_stop")
                reminders.trigger(self, "record_start" if rec else "record")
                log.info("запись экрана %s", "идёт — молчу" if rec else "закончилась")
                if rec:
                    self._voice_off_now("идёт запись экрана")
                    self.voice.stop()
                    self.ui.hide_bubble_if_recorded()   # не попасть в видео: пишется экран ноутбука
                else:
                    await self._flush_pending()
            await asyncio.sleep(1.5)

    async def _flush_pending(self) -> None:
        pend, self.pending_present = self.pending_present, []
        for msg in pend[-1:]:            # после записи — только последнее, без потока звуков
            await self.present(msg, from_chat=False)

    # ------------------------------------------------------------------ нервная система
    def add_event(self, kind: str, data: dict | None = None) -> None:
        ev = {"ts": time.time(), "kind": kind, "data": data or {}}
        self.recent.append(ev)
        self.store.add_event(kind, data)

    # ------------------------------------------------------------------ обслуживание
    def _mode_file(self) -> None:
        """state/mode.json для модулей: режим и откуда голос. Ошибки только в журнал."""
        path = getattr(self, "mode_path", None)     # нет у ядер тестов — живой файл не трогаем
        if path is not None:
            modefile.write(path, self.mode, self.voice_src if self.mode in TALK else None)

    async def _mode_file_loop(self) -> None:
        while not self.stopping:
            await asyncio.sleep(modefile.INTERVAL)
            self._mode_file()

    async def _maintenance_loop(self) -> None:
        await asyncio.sleep(600)
        while not self.stopping:
            try:
                removed = await asyncio.to_thread(media.cleanup, int(self.prefs["media_keep_days"]))
                if removed:
                    self.add_event("media_cleanup", {"removed": removed})
                await asyncio.to_thread(self._backup_db)
                if getattr(self.store, "prune_usage", None):
                    self.store.prune_usage(time.time() - 90 * 86400)
                size = await asyncio.to_thread(media.folder_size, config.HOME)
                limit = self.prefs["home_soft_limit_gb"] * 1024 ** 3
                if size > limit:
                    self._note(f"Папка Хизер весит {size / 1024 ** 3:.1f} ГБ — больше мягкого "
                               f"предела {self.prefs['home_soft_limit_gb']} ГБ.")
            except Exception:
                log.exception("обслуживание")
            await asyncio.sleep(24 * 3600)


BORN_FILE = config.STATE / "born.json"


def _read_born() -> float:
    try:
        return float(json.loads(BORN_FILE.read_text("utf-8")).get("born") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return 0.0


def _write_born(ts: float) -> None:
    try:
        BORN_FILE.write_text(json.dumps({"born": ts}), "utf-8")
    except OSError as e:
        log.warning("отметка рождения не записалась: %s", e)


def voice_volume_of(prefs: dict) -> int:
    """Громкость голоса из prefs: целое 0–100, иначе 100."""
    v = prefs.get("voice_volume", 100)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return 100
    return int(max(0, min(100, round(v))))


def _log_failure(fut) -> None:
    if fut.cancelled():
        return
    exc = fut.exception()
    if exc is not None:
        log.error("фоновая задача упала: %r", exc, exc_info=exc)


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"
