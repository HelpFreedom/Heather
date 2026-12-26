"""Датчик gearcube-guard.

Жёсткая часть (всегда, даже во время записи экрана): перед сном — stop куба под
delay-блокировкой logind (при сбое связи — повторы, пока есть время), после пробуждения —
start того, что остановили мы. Если перед сном остановить не удалось, в state.json стоит флаг
«не остановлен перед сном»: после пробуждения датчик опрашивает плату, пока она не ответит,
и, если куб крутится, а хозяина по датчику нет, останавливает его сам.

Мягкая часть: следит за признаками ухода хозяина и шлёт Хизер события (решает она):
  maybe_away  (low)    — «возможно, ушёл»: простой ≥ 5 мин, с перечнем признаков;
  likely_away (normal) — «вероятно, ушёл»: простой ≥ 10 мин без медиа и полноэкранного окна,
                         или экран заблокирован;
  returned    (normal) — хозяин вернулся, а куб остановлен нами (можно gearcube_start);
  wake_start_failed (normal) — после пробуждения куб не запустился за 3 попытки;
  sleep_stop_failed (high)   — система засыпает, а куб остановить не удалось (шлётся сразу,
                               ещё под блокировкой, мимо очереди и лимита раз в минуту);
  sleep_stop_recovered (low) — отбой тревоги: следующая попытка перед сном всё же удалась;
  sleep_stop_missed (normal|low) — «куб не удалось остановить перед сном»: после пробуждения
                               плата ответила, и модуль остановил куб (хозяина нет) или оставил
                               (хозяин на месте; куб уже стоит).
События про уход шлются, только если куб крутится. Во время записи экрана событий нет
(ждут в очереди), не чаще одного события в минуту.

Ещё датчик пишет в state.json отметку «хозяина нет» (экран заблокирован или уровень
«вероятно, ушёл»): пока она свежая, gearcube_start куб не запускает.
"""

from __future__ import annotations

import json
import os
import queue
import signal
import socket
import stat
import sys
import threading
import time

from gear import Controller, REASONS, hhmm, load_config
from presence import (Presence, Signs, audio_playing, describe, is_recording, locker_running,
                      minutes, mpris_playing, wanted_level)

MODULE = "gearcube-guard"
TICK_SEC = 15
PROBE_EVERY = 60          # признаки медиа во время отсутствия — не чаще раза в минуту
FLAG_POLL_EVERY = 15 * 60  # пока куб «остановлен нами», раз в 15 мин проверить, не запустили ли его
EVENT_GAP = 60
WAKE_DELAY = 4.0          # после пробуждения ждём сеть
RECONNECT_SEC = 30
TEXT_MAX = 590            # демон обрезает текст события до 600
# Уход «через» сон системы или перезапуск датчика: эпизод в памяти потерян, а куб стоит по
# нашей остановке. Возвращение подтверждает ввод после короткой паузы (уведомление о простое
# PROBE_SEC): в отличие от «простоя нет», это положительный знак, что хозяин за компьютером.
PROBE_SEC = 15
# Отметка «есть ли хозяин» в state.json для правила запуска (gear.Controller.owner_away):
# пишется при изменении и раз в 2 мин, чтобы было видно, что датчик жив (свежесть — 5 мин).
PRESENCE_HEARTBEAT = 120
# Флаг «не остановлен перед сном»: после пробуждения спрашиваем плату, пока не ответит.
# Сразу после пробуждения — до MISSED_FAST_TRIES быстрых попыток раз в MISSED_FAST_PAUSE
# (сеть поднимается за 5–10 с), потом по расписанию MISSED_EVERY: (возраст, интервал).
MISSED_FAST_TRIES = 8
MISSED_FAST_PAUSE = 3.0
MISSED_EVERY = ((5 * 60, 15.0), (30 * 60, 60.0), (2 * 3600, 600.0), (float("inf"), 1800.0))
MISSED_RETRY = 6.0        # stop после пробуждения не прошёл (лимит 5 с, плата) — снова через 6 с
# Плата так и не ответила за 12 ч бодрствования — куб, видимо, выключен (хозяин мог унести его
# на доработку): флаг снимаем, опрос прекращаем. Дальше — обычная логика модуля.
MISSED_GIVE_UP = 12 * 3600


def log(msg: str) -> None:
    print(msg, flush=True)


class Notifier:
    """Событие демону: одна JSON-строка на соединение, одна строка ответа."""

    def __init__(self, sock_path: str | None, module: str = MODULE, min_gap: float = EVENT_GAP,
                 timeout: float = 3.0):
        self.sock_path = sock_path
        self.module = module
        self.min_gap = min_gap
        self.timeout = timeout
        self.last_try: float | None = None

    def ready(self, now: float) -> bool:
        return bool(self.sock_path) and (self.last_try is None
                                         or not 0 <= now - self.last_try < self.min_gap)

    def send(self, kind: str, text: str, urgency: str, now: float, force: bool = False) -> bool:
        """force — мимо лимита раз в минуту (только тревога перед сном и её отбой)."""
        if not force and not self.ready(now):
            return False
        if not self.sock_path:
            return False
        self.last_try = now
        payload = {"op": "event", "module": self.module, "kind": kind, "text": text[:TEXT_MAX],
                   "urgency": urgency}
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect(self.sock_path)
            s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n") and len(buf) < 65536:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
            resp = json.loads(buf or b"{}")
        except (OSError, ValueError) as e:
            log(f"событие {kind} не ушло: {e}")
            return False
        finally:
            s.close()
        return bool(isinstance(resp, dict) and resp.get("ok"))


class Worker:
    """Один фоновый поток для медленного (gearcube до 6 с, pactl, D-Bus): главный цикл должен
    оставаться свободным, чтобы сразу ответить на PrepareForSleep. Результат возвращается
    в главный поток через post(done, result)."""

    def __init__(self, post):
        self.post = post
        self.q: queue.Queue = queue.Queue()
        self.thread = threading.Thread(target=self._loop, name="gearcube-worker", daemon=True)
        self.thread.start()

    def submit(self, job, done=None) -> None:
        self.q.put((job, done))

    def _loop(self) -> None:
        while True:
            job, done = self.q.get()
            try:
                res = job()
            except Exception as e:
                log(f"gearcube-guard: ошибка фоновой задачи: {e!r}")
                res = None
            if done is not None:
                self.post(done, res)


class Sensor:
    """Логика датчика. Все методы, кроме before_sleep (поток SleepGuard) и самих фоновых
    задач, вызываются из главного потока."""

    def __init__(self, ctl: Controller, notifier: Notifier, submit, recording=is_recording,
                 clock=time.time, config=load_config, locked=lambda: False,
                 fullscreen=lambda: [], players=mpris_playing, audio=audio_playing,
                 reset_idle=lambda: None, wait=None, background=None):
        self.ctl = ctl
        self.notifier = notifier
        self.submit = submit
        self.recording = recording
        self.clock = clock
        self.config = config
        self.locked = locked
        self.fullscreen = fullscreen
        self.players = players
        self.audio = audio
        self.reset_idle = reset_idle
        self.wait = wait            # для тестов: ожидание перед start после пробуждения
        # срочные события перед сном — не через главный поток (он ждёт работу перед сном)
        self.background = background or (lambda fn: threading.Thread(
            target=fn, name="gearcube-urgent", daemon=True).start())
        cfg = config()
        self.enabled = bool(cfg["enabled"])
        self.maybe_sec = cfg["maybe_away_min"] * 60
        self.likely_sec = cfg["likely_away_min"] * 60
        self.presence = Presence(self.maybe_sec, self.likely_sec)
        self.outbox: list[dict] = []
        self.cancel = threading.Event()
        self.probe_pending = False
        self.probe_episode = -1
        self.last_probe = 0.0
        self.next_flag_poll = 0.0
        self.flag_poll_pending = False
        # перенесённое отсутствие: с какого времени хозяина нет (куб стоит по нашей остановке
        # «уход»), пока ввод не подтвердит, что он вернулся. None — нет такого.
        self.carry: float | None = None
        self.carry_after = ""
        self._pub_key: tuple | None = None
        self._pub_at = 0.0
        # флаг «не остановлен перед сном»: когда снова спросить плату
        self.missed_pending = False
        self.missed_since = self.clock()
        self.missed_next = 0.0
        self.missed_silent_logged = False
        self.missed_gen = 0         # поколение проверки: ответ, пришедший после нового сна, — мимо
        self._begin_carry("перезапуска датчика")

    # ------------------------------------------------------------------ отметка присутствия
    def owner_away(self) -> bool:
        """Хозяина нет: экран заблокирован или в этом отсутствии уже был уровень «вероятно»
        (долгий простой без медиа и полноэкранного окна)."""
        p = self.presence
        return self.enabled and p.active and (p.locked or p.sent >= 2)

    def publish(self, force: bool = False) -> None:
        now = self.clock()
        away = self.owner_away()
        key = (away, bool(self.presence.locked and self.enabled))
        if not force and key == self._pub_key and 0 <= now - self._pub_at < PRESENCE_HEARTBEAT:
            return
        try:
            self.ctl.set_presence(away, key[1], self.presence.started if away else None)
        except OSError as e:
            log(f"gearcube-guard: отметку присутствия не записать: {e}")
            return
        self._pub_key, self._pub_at = key, now

    # ------------------------------------------------------------------ очередь событий
    def put(self, kind: str, text: str, urgency: str) -> None:
        self.outbox = [e for e in self.outbox if e["kind"] != kind]
        self.outbox.append({"kind": kind, "text": text, "urgency": urgency})

    def drop(self, *kinds: str) -> None:
        self.outbox = [e for e in self.outbox if e["kind"] not in kinds]

    def flush(self) -> str | None:
        """Отправить одно событие из очереди, если можно. Во время записи экрана — ничего."""
        if not self.outbox or not self.enabled:
            return None
        now = self.clock()
        if not self.notifier.ready(now) or self.recording():
            return None
        ev = self.outbox[0]
        if self.notifier.send(ev["kind"], ev["text"], ev["urgency"], now):
            self.outbox.pop(0)
            log(f"gearcube-guard: событие {ev['kind']} отправлено")
            return ev["kind"]
        return None

    # ------------------------------------------------------------------ присутствие
    def on_idle_events(self, events) -> None:
        for kind, ts in events:
            if kind == "idle":
                self.presence.on_idle(ts)
            elif kind == "resume":
                ended = self.presence.on_resume(ts)
                if ended is None and self.carry is not None and not self.presence.locked:
                    self._carry_returned(ts, "ввод")
                else:
                    self._ended(ended)
            elif kind == "probe_resume":         # ввод после короткой паузы
                if self.carry is not None and not self.presence.locked:
                    self._carry_returned(ts, "ввод")
        self.tick()

    # --- перенесённое отсутствие (сон системы, перезапуск датчика)
    def _begin_carry(self, after: str) -> None:
        """Куб стоит по нашей остановке «уход» — хозяина, значит, нет с того времени.
        Ждать подтверждённого ввода и тогда сказать «вернулся»."""
        st = self.ctl.state()
        if not self.enabled or not st.get("stopped_by_us") or st.get("stop_reason") == "sleep":
            self.carry = None
            return
        self.carry = float(st.get("stopped_at") or self.clock())
        self.carry_after = after
        log(f"gearcube-guard: куб стоит по нашей остановке с {hhmm(self.carry)} — "
            f"после {after} жду ввода, чтобы сказать «вернулся»")

    @property
    def wants_probe(self) -> bool:
        """Runtime держит короткое уведомление о простое, пока ждём возвращения."""
        return self.carry is not None and self.enabled

    def _carry_returned(self, now: float, how: str) -> None:
        since, after = self.carry, self.carry_after
        self.carry = None
        self._returned(max(0.0, now - (since or now)), f"{how} после {after}")

    def _ended(self, ended) -> None:
        if ended is None:
            return
        self.drop("maybe_away", "likely_away")
        away = ended.away_sec
        if self.carry is not None:              # эпизод начался ещё до сна/перезапуска
            away = max(away, self.clock() - self.carry)
            self.carry = None
        self._returned(away, ended.how)

    def _returned(self, away_sec: float, how: str) -> None:
        self.publish()          # до события: gearcube_start по нему не должен упереться в «нет»
        st = self.ctl.state()
        if not st.get("stopped_by_us") or not self.enabled:
            return
        reason = REASONS.get(st.get("stop_reason"), "?")
        self.put("returned",
                 f"Хозяин вернулся ({how}; не было его ~{minutes(away_sec)}). "
                 f"Gear Cube остановлен нами ({reason}, в {hhmm(st.get('stopped_at'))}) — "
                 f"вернуть его можно инструментом gearcube_start.", "normal")
        self.flush()

    def tick(self) -> None:
        now = self.clock()
        cfg = self.config()
        if bool(cfg["enabled"]) != self.enabled:
            self.enabled = bool(cfg["enabled"])
            log(f"gearcube-guard: модуль {'включён' if self.enabled else 'выключен'} (config.json)")
        if not self.enabled:
            self.presence.reset()
            self.outbox.clear()
            self.publish()
            return
        self._sync_lock(now)
        if self.carry is not None and not self.ctl.stopped_by_us():
            self.carry = None                   # куб запустили (хозяин или Хизер) — ждать нечего
        if self.presence.check(now):
            if self.probe_episode != self.presence.episode:
                self.probe_episode = self.presence.episode
                self.last_probe = 0.0
            if not self.probe_pending and not 0 <= now - self.last_probe < PROBE_EVERY:
                self._probe(now)
        self._flag_poll(now)
        if not 0 < self.missed_next - now <= MISSED_EVERY[-1][1]:
            self._missed_kick(fast=False)
        self.publish()
        self.flush()

    def _sync_lock(self, now: float) -> None:
        """Блокировка экрана сейчас; разблокировка — конец отсутствия («вернулся»)."""
        was_locked = self.presence.locked
        ended = self.presence.set_locked(bool(self.locked()), now)
        if ended is None and self.carry is not None and was_locked and not self.presence.locked:
            self._carry_returned(now, "экран разблокирован")
        else:
            self._ended(ended)

    def lock_changed(self) -> None:
        """Блокировка экрана — повод пересмотреть признаки сразу."""
        self.last_probe = 0.0

    def _probe(self, now: float) -> None:
        signs = Signs(idle_sec=self.presence.idle_sec(now), locked=self.presence.locked,
                      fullscreen=list(self.fullscreen()))
        episode, sent, cancel = self.presence.episode, self.presence.sent, self.cancel
        self.probe_pending = True
        self.last_probe = now

        def job():
            if cancel.is_set():
                return None
            signs.players = list(self.players())
            signs.audio = self.audio()
            level = wanted_level(signs, self.maybe_sec, self.likely_sec)
            if level <= sent:
                return episode, level, signs, None
            if self.ctl.sleep_failed():
                return episode, level, signs, "missed"
            if self.ctl.stopped_by_us():
                return episode, level, signs, "ours"
            if cancel.is_set():
                return None
            return episode, level, signs, self.ctl.status()

        self.submit(job, self._probe_done)

    def _probe_done(self, res) -> None:
        self.probe_pending = False
        if not res or not self.enabled:
            return
        episode, level, signs, status = res
        if status == "missed":
            # перед сном куб не остановлен: остановит (или оставит) проверка после сна, а
            # уровень не помечаем обработанным — после неё проба посмотрит ещё раз
            log("gearcube-guard: хозяин, похоже, ушёл; куб — за проверкой после сна, молчу")
            return
        if not self.presence.handled(episode, level):
            return
        self.publish()
        if status == "ours":
            log("gearcube-guard: хозяин, похоже, ушёл, но куб уже остановлен нами — молчу")
            return
        r = status.reply if status is not None else None
        if r is None or not r.answered:
            log("gearcube-guard: хозяин, похоже, ушёл; плата не ответила — куб, видимо, выключен, молчу")
            return
        if r.run != 1:
            log("gearcube-guard: хозяин, похоже, ушёл; куб и так стоит — молчу")
            return
        what = describe(signs)
        if level >= 2:
            self.drop("maybe_away")
            self.put("likely_away", f"Вероятно, хозяин ушёл. Признаки: {what}. Gear Cube крутится — "
                                    f"остановить его можно инструментом gearcube_stop.", "normal")
        else:
            self.put("maybe_away", f"Возможно, хозяин отошёл. Признаки: {what}. Gear Cube крутится. "
                                   f"Сам модуль его не останавливает: если решишь, что хозяин ушёл, — "
                                   f"gearcube_stop.", "low")
        self.flush()

    def _flag_poll(self, now: float) -> None:
        """Куб «остановлен нами» — изредка спросить статус: если его запустили руками, пометка
        снимается (Controller._observe), и потом мы его не тронем."""
        if self.flag_poll_pending or 0 <= self.next_flag_poll - now <= FLAG_POLL_EVERY:
            return
        self.next_flag_poll = now + FLAG_POLL_EVERY
        if not self.ctl.stopped_by_us():
            return
        cancel = self.cancel
        self.flag_poll_pending = True

        def job():
            if cancel.is_set() or not self.ctl.stopped_by_us():
                return None
            return self.ctl.status()

        def done(_res):
            self.flag_poll_pending = False

        self.submit(job, done)

    # ------------------------------------------------------------------ сон
    def before_sleep(self, deadline: float):
        """Поток SleepGuard. Прервать фоновые команды и остановить куб (с повторами).
        После первой неудачи — сразу тревога Хизер; если потом удалось — отбой."""
        self.cancel.set()
        alarm = {"sent": False}

        def on_fail(out, maybe_running, fresh):
            if not (self.enabled and maybe_running and fresh):
                # куб, по последнему ответу, стоял, или о молчании платы уже знают с прошлого
                # сна — флаг всё равно ставится, после пробуждения разберёмся
                log(f"gearcube-guard: перед сном не вышло ({out.text}) — пробую ещё, тревогу не шлю")
                return
            alarm["sent"] = True
            r = out.reply
            urgency = "high" if r is None or r.answered or r.seconds < 1.5 else "normal"
            self._urgent("sleep_stop_failed", alarm_text(out.text, deadline), urgency)

        out = self.ctl.sleep_stop(deadline, on_fail=on_fail)
        if alarm["sent"] and not out.problem:
            self._urgent("sleep_stop_recovered",
                         f"Отбой: Gear Cube всё-таки остановлен перед сном ({out.text}). "
                         f"Ничего делать не нужно.", "low")
        return out

    def _urgent(self, kind: str, text: str, urgency: str) -> None:
        """Событие сразу, в фоне (по порядку), мимо очереди и лимита раз в минуту. Во время
        записи экрана — не шлём: после пробуждения придёт итог (sleep_stop_missed)."""
        def send():
            if self.recording():
                log(f"gearcube-guard: идёт запись экрана — событие {kind} не шлю")
                return
            if self.notifier.send(kind, text, urgency, self.clock(), force=True):
                log(f"gearcube-guard: событие {kind} отправлено")
        try:
            self.background(send)
        except Exception as e:
            log(f"gearcube-guard: событие {kind} не отправить: {e!r}")

    def after_sleep_work(self, outcome) -> None:
        """Главный поток, блокировка уже отпущена."""
        if outcome is None:
            log("gearcube-guard: перед сном не дождались gearcube")
            if not self.ctl.sleep_failed():
                self.ctl.mark_sleep_failed("не уложились в срок блокировки сна")
            return
        log(f"gearcube-guard: перед сном — {outcome.text}")

    def on_wake(self) -> None:
        self.cancel = threading.Event()
        self.presence.reset()
        self.probe_pending = False
        self.flag_poll_pending = False
        self.missed_pending = False
        self.missed_since = self.clock()
        self.missed_next = 0.0
        self.missed_silent_logged = False
        self.missed_gen += 1
        self.drop("maybe_away", "likely_away", "returned")
        try:
            self.reset_idle()
        except Exception as e:
            log(f"gearcube-guard: простой не сбросить: {e!r}")
        self.publish(force=True)
        try:
            self._wake_start_or_carry()
        finally:
            self._missed_kick(fast=True)

    def _wake_start_or_carry(self) -> None:
        if not self.enabled or not self.ctl.stopped_by_us():
            self.carry = None
            log("gearcube-guard: проснулись; куб останавливали не мы — не трогаю")
            return
        if self.ctl.state().get("stop_reason") != "sleep":
            # остановлен по уходу хозяина: пробуждение машины ещё не значит, что он тут.
            # Запустит Хизер — по событию «вернулся», когда ввод это подтвердит.
            self._begin_carry("сна компьютера")
            return
        cancel = self.cancel

        def job():
            (self.wait or cancel.wait)(WAKE_DELAY)
            if cancel.is_set():
                return None
            return self.ctl.wake_start(cancel)

        self.submit(job, self.after_wake)

    # ------------------------------------------------------------------ «не остановлен перед сном»
    def _missed_kick(self, fast: bool) -> None:
        """Флаг стоит — спросить плату (в фоне). fast — сразу после пробуждения: подождать
        WAKE_DELAY и несколько раз быстро повторить, пока сеть поднимается."""
        if self.missed_pending or not self.enabled or not self.ctl.sleep_failed():
            return
        now = self.clock()
        age = max(0.0, now - self.missed_since)
        if age > MISSED_GIVE_UP:
            self.ctl.clear_sleep_failed(f"плата не отвечала {minutes(age)} после пробуждения — "
                                        f"куб, видимо, выключен; больше не спрашиваю")
            log("gearcube-guard: плата так и не ответила после сна — флаг «не остановлен перед сном» снят")
            return
        self.missed_next = now + next(every for upto, every in MISSED_EVERY if age < upto)
        self.missed_pending = True
        cancel = self.cancel
        wait = self.wait or cancel.wait
        gen = self.missed_gen

        def job():
            tries = MISSED_FAST_TRIES if fast else 1
            if fast:
                wait(WAKE_DELAY)
            r = None
            for i in range(tries):
                if cancel.is_set():
                    return None
                r = self.ctl.missed_status(cancel)
                # ответила — дальше решает главный поток; долго молчала (не «нет сети», а
                # «плата не ответила за 6 с») — быстрых повторов не надо
                if r is None or r.answered or r.cancelled or r.seconds > 1.5:
                    return r
                if i + 1 < tries:
                    wait(MISSED_FAST_PAUSE)
            return r

        self.submit(job, lambda r: self._missed_status_done(r, gen))

    def _missed_status_done(self, r, gen: int | None = None) -> None:
        """Главный поток: ответ на статус после пробуждения — решить, что делать."""
        if gen is not None and gen != self.missed_gen:
            return                          # ответ из прошлого цикла сна
        self.missed_pending = False
        flag = self.ctl.sleep_failed()
        if r is None or not self.enabled or not flag or r.cancelled:
            return
        if not r.answered:
            if not self.missed_silent_logged:
                self.missed_silent_logged = True
                log(f"gearcube-guard: после сна плата пока не отвечает ({r.text}) — спрошу ещё, "
                    f"флаг «не остановлен перед сном» стоит")
            return
        if r.run == 0:
            self._missed_resolved(flag, "stood")
            return
        if r.run != 1:
            return                          # ответ без run= — спросим в следующий раз
        self._sync_lock(self.clock())       # свежая блокировка экрана — до решения
        self.presence.check(self.clock())
        self.publish()
        if not self.owner_away():
            self._missed_resolved(flag, "owner_here")
            return
        why = ("экран заблокирован" if self.presence.locked
               else "долго нет ввода, видео и полноэкранного окна")
        cancel = self.cancel

        def job():
            if cancel.is_set() or not self.ctl.sleep_failed():
                return None
            return self.ctl.stop("missed", note=f"перед сном не удалось; хозяина нет: {why}")

        self.missed_pending = True          # до ответа на stop новых опросов нет
        gen = self.missed_gen
        self.submit(job, lambda out: self._missed_stop_done(out, flag, why, gen))

    def _missed_stop_done(self, out, flag: dict, why: str, gen: int | None = None) -> None:
        if gen is not None and gen != self.missed_gen:
            return
        self.missed_pending = False
        if out is None or not self.enabled:
            return
        log(f"gearcube-guard: после сна (перед сном куб не остановлен) — {out.text}")
        if out.code == "ok":
            self.drop("maybe_away", "likely_away")
            self._begin_carry("сна компьютера")
            self.put("sleep_stop_missed",
                     f"Куб не удалось остановить перед сном ({missed_when(flag)}), и он, скорее всего, "
                     f"крутился, пока компьютер спал. Сейчас плата снова на связи, а хозяина по датчику нет "
                     f"({why}) — модуль остановил куб сам. Когда хозяин вернётся, придёт событие "
                     f"«вернулся», тогда можно gearcube_start.", "normal")
            self.flush()
        elif out.code == "already":
            self._missed_resolved(flag, "stood")
        else:                               # лимит 5 с, плата молчит, не подтвердила — ещё раз
            self.missed_next = min(self.missed_next, self.clock() + MISSED_RETRY)

    def _missed_resolved(self, flag: dict, how: str) -> None:
        if how == "stood":
            self.ctl.clear_sleep_failed("после пробуждения куб стоит")
            if not flag.get("maybe_running", True):
                return                      # куб и до сна стоял — тревоги не было, сказать нечего
            ours = self.ctl.state()
            who = (f"его остановили мы ({REASONS.get(ours.get('stop_reason'), '?')}, в "
                   f"{hhmm(ours.get('stopped_at'))})" if ours.get("stopped_by_us")
                   else "видимо, его выключили вручную; модуль сам его не запустит")
            self.put("sleep_stop_missed",
                     f"Куб не удалось остановить перед сном ({missed_when(flag)}). Сейчас плата на "
                     f"связи, и куб стоит: {who}. Ничего делать не нужно.", "low")
        else:
            self.ctl.clear_sleep_failed("после пробуждения хозяин на месте — куб крутится, не трогаю")
            self.put("sleep_stop_missed",
                     f"Куб не удалось остановить перед сном ({missed_when(flag)}); сейчас он крутится "
                     f"— скорее всего, и пока компьютер спал. Плата на связи, хозяин по датчику на месте — "
                     f"модуль оставил куб крутиться. Если хозяин уйдёт, придут обычные события "
                     f"об уходе.", "low")
        self.flush()

    def after_wake(self, outcome) -> None:
        if outcome is None:
            return
        log(f"gearcube-guard: после пробуждения — {outcome.text}")
        if outcome.problem and self.ctl.problem_latch():
            self.put("wake_start_failed",
                     f"После пробуждения Gear Cube не запущен: {outcome.text}. Больше сам не пробую; "
                     f"запустить позже можно инструментом gearcube_start.", "normal")
            self.flush()


def alarm_text(why: str, deadline: float) -> str:
    until = time.strftime("%H:%M:%S", time.localtime(deadline))
    return (f"Система засыпает, а Gear Cube остановить не удалось: {why}. Модуль пробует ещё до "
            f"{until}. Если успеешь до сна — gearcube_stop. Если читаешь это уже после "
            f"пробуждения — ничего не делай: как только плата ответит, модуль сам остановит куб "
            f"(если хозяина нет) и пришлёт итог «куб не удалось остановить перед сном».")


def missed_when(flag: dict) -> str:
    return f"в {hhmm(flag.get('at'))}: {flag.get('why') or '?'}"


# ====================================================================== главный цикл
class Runtime:
    """Проводка: GLib-цикл, logind, Wayland, stdin демона."""

    def __init__(self):
        from gi.repository import GLib
        self.GLib = GLib
        self.loop = GLib.MainLoop()
        self.watcher = None
        self.wl_source = None
        self.next_wl = 0.0
        self.wl_failed_logged = False
        self.logind = None
        self.next_logind = 0.0
        self.was_locked = False

        self.ctl = Controller()
        self.worker = Worker(post=lambda f, r: GLib.idle_add(self._call_once, f, r))
        # срочные события перед сном: свой поток, по порядку (тревога, потом отбой)
        self.urgent = Worker(post=lambda f, r: None)
        self.sensor = Sensor(self.ctl, Notifier(os.environ.get("HEATHER_SOCKET")), self.worker.submit,
                             locked=self._locked, fullscreen=self._fullscreen,
                             reset_idle=self._reset_idle,
                             background=lambda fn: self.urgent.submit(fn))
        from sleepguard import SleepGuard
        self.guard = SleepGuard(self._take_inhibitor, self.sensor.before_sleep,
                                done=self.sensor.after_sleep_work, on_wake=self.sensor.on_wake,
                                log=log, allowed=lambda: self.sensor.enabled)

    @staticmethod
    def _call_once(f, r):
        try:
            f(r)
        except Exception as e:
            log(f"gearcube-guard: ошибка обработки результата: {e!r}")
        return False

    # --- logind
    def _take_inhibitor(self) -> int:
        if self.logind is None:
            raise OSError("нет связи с logind")
        return self.logind.take_inhibitor()

    def _ensure_logind(self) -> None:
        if self.logind is not None or time.monotonic() < self.next_logind:
            return
        from sleepguard import Logind
        try:
            self.logind = Logind(self.guard.prepare_for_sleep, log=log)
            hold = self.guard.fit_logind(self.logind.inhibit_delay_max())
            log(f"gearcube-guard: связь с logind есть; перед сном укладываюсь в {hold:.1f} с")
        except Exception as e:
            log(f"gearcube-guard: нет связи с logind ({e}), пробую каждые {RECONNECT_SEC} с")
            self.next_logind = time.monotonic() + RECONNECT_SEC

    def _locked(self) -> bool:
        locked = locker_running() or (self.logind is not None and self.logind.locked_hint())
        if locked != self.was_locked:
            self.was_locked = locked
            self.sensor.lock_changed()
        return locked

    # --- Wayland
    def _fullscreen(self) -> list[str]:
        return self.watcher.fullscreen() if self.watcher is not None else []

    def _reset_idle(self) -> None:
        if self.watcher is not None:
            self.watcher.reset_idle()

    def _ensure_wayland(self) -> None:
        if self.watcher is not None or time.monotonic() < self.next_wl:
            return
        from wlidle import WaylandWatcher
        w = WaylandWatcher(int(self.sensor.maybe_sec * 1000))
        try:
            w.connect()
        except Exception as e:
            w.close()
            if not self.wl_failed_logged:
                log(f"gearcube-guard: нет связи с Wayland ({e}), пробую каждые {RECONNECT_SEC} с")
                self.wl_failed_logged = True
            self.next_wl = time.monotonic() + RECONNECT_SEC
            return
        log("gearcube-guard: связь с Wayland есть" + ("" if w.notifier_version >= 2 else
            " (ext-idle-notify v1: плееры с idle-inhibit скрывают простой)"))
        self.wl_failed_logged = False
        self.watcher = w
        self.sensor.presence.idle_since = None
        GLib = self.GLib
        self.wl_source = GLib.io_add_watch(w.fileno(), GLib.PRIORITY_DEFAULT,
                                           GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR,
                                           self._on_wayland)

    def _on_wayland(self, _fd, cond) -> bool:
        GLib = self.GLib
        try:
            if cond & (GLib.IOCondition.HUP | GLib.IOCondition.ERR):
                raise OSError("композитор закрыл соединение")
            self.watcher.pump()
        except Exception as e:
            log(f"gearcube-guard: потеряна связь с Wayland: {e}")
            self.watcher.close()
            self.watcher = None
            self.wl_source = None
            self.sensor.presence.idle_since = None
            self.next_wl = time.monotonic() + 5
            return False
        events = self.watcher.drain_idle()
        if events:
            self.sensor.on_idle_events(events)
            self.watcher.set_probe(self.sensor.wants_probe)
        return True

    # --- такт
    def _tick(self) -> bool:
        try:
            self._ensure_logind()
            if self.sensor.enabled:
                self.guard.arm()
                self._ensure_wayland()
            else:
                self.guard.release()
            if self.watcher is not None:
                self.watcher.set_probe(self.sensor.wants_probe)
            self.sensor.tick()
        except Exception as e:      # датчик не должен падать из-за одного такта
            log(f"gearcube-guard: ошибка такта: {e!r}")
        return True

    def _on_stdin(self, _fd, _cond) -> bool:
        try:
            line = sys.stdin.readline()
        except (OSError, ValueError):
            line = ""
        if not line:                # демон закрыл канал — выходим, он перезапустит
            self.loop.quit()
            return False
        return True

    def run(self) -> None:
        GLib = self.GLib
        try:
            if stat.S_ISFIFO(os.fstat(0).st_mode):
                GLib.io_add_watch(0, GLib.PRIORITY_DEFAULT, GLib.IOCondition.IN | GLib.IOCondition.HUP,
                                  self._on_stdin)
        except OSError:
            pass
        try:
            from gi.repository import GLibUnix
            add_signal = GLibUnix.signal_add
        except (ImportError, AttributeError):
            add_signal = GLib.unix_signal_add
        for sig in (signal.SIGTERM, signal.SIGINT):
            add_signal(GLib.PRIORITY_HIGH, sig, self._quit)
        self._tick()
        GLib.timeout_add_seconds(TICK_SEC, self._tick)
        log("gearcube-guard: датчик запущен")
        self.loop.run()
        self.guard.release()
        if self.watcher is not None:
            self.watcher.close()
        log("gearcube-guard: датчик остановлен")

    def _quit(self) -> bool:
        self.loop.quit()
        return False


def main() -> None:
    os.umask(0o077)
    Runtime().run()


if __name__ == "__main__":
    main()
