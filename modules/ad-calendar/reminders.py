"""Напоминания ad-calendar 1.1: что и когда сказать Хизер о рекламе.

План строится заново на каждом такте из двух файлов: calendar/events.json (календарь —
правда о том, какая реклама стоит) и state/ledger.json (время, формат, оплата). Что уже
сказано — state/notified.json (ключ «id события | вид | дата рекламы»), он переживает
перезапуск и сон.

Виды:
  today_ads   — утреннее событие: один раз в день при первом вводе хозяина после 08:30 МСК.
                Внутри: реклама сегодня; «завтра реклама X, оплаты нет» (не биржа, не
                оплачено); «время публикации неизвестно — когда снять пост X»; «без данных»
                на 7 дней. Пустого дня нет: если сказать нечего, события нет.
  delete_post — «пора удалить пост» в момент публикация + D часов (формат H/D). Только
                Telegram и «другой канал»; YouTube — никогда. 00:00–08:30 → в 08:30.

Модуль ничего не выполняет и никому не пишет: события — только данные для Хизер.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import time
from pathlib import Path

from core import ACTIVE, TIME_RE, AdCalendar, CalendarError, _atomic_write

MODULE = "ad-calendar"
MODULE_DIR = Path(__file__).resolve().parent
# Источник «хозяин за компьютером»: состояние соседнего модуля work-watch. Берём из него
# только два числа (last_active, updated); заголовки окон не читаем и не храним.
WORK_WATCH_STATE = MODULE_DIR.parent / "work-watch" / "state" / "work.json"
WORK_WATCH_MAX_BYTES = 2 * 1024 * 1024

MORNING_FROM = dt.time(8, 30)        # утро: первый ввод после этого; ночь до этого
FALLBACK_MORNING = dt.time(9, 30)    # нет источника ввода — утреннее событие в его обычное время
STALE_SOURCE_SEC = 15 * 60           # work.json не обновлялся столько — источника нет
LATE_LIMIT = dt.timedelta(days=2)    # старше — не шлём, пишем в журнал «пропущено»
MAX_PER_HOUR = 10
EVENT_GAP_SEC = 55                   # не чаще одного события в минуту
RECONCILE_SEC = 30 * 60
NODATA_DAYS = 7
LOOKBACK_DAYS = 60                   # рекламу старше не рассматриваем вовсе
TEXT_MAX = 590                       # демон обрезает текст события до 600
NAME_MAX = 40
KEEP_DAYS = 60                       # записи notified.json старше — удаляются


def _short(s: str, limit: int = NAME_MAX) -> str:
    s = " ".join("".join(c if ord(c) >= 32 else " " for c in (s or "")).split())
    return s if len(s) <= limit else s[:limit - 1] + "…"


def _ddmm(d: dt.date) -> str:
    return d.strftime("%d.%m")


def _hm(t: dt.datetime) -> str:
    return t.strftime("%H:%M")


def _minutes(td: dt.timedelta) -> int:
    return max(0, int(td.total_seconds() // 60))


# ====================================================================== источник ввода
class WorkWatchActivity:
    """Последний ввод хозяина по work-watch: {"last_active": ts|None, "updated": ts|None}
    или None, если файла нет или он не читается."""

    def __init__(self, path: Path = WORK_WATCH_STATE):
        self.path = Path(path)

    def __call__(self):
        try:
            if self.path.stat().st_size > WORK_WATCH_MAX_BYTES:
                return None
            data = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None

        def num(v):
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
        return {"last_active": num(data.get("last_active")), "updated": num(data.get("updated"))}


# ====================================================================== канал к демону
class SocketSender:
    """Событие демону: одна JSON-строка на соединение, одна строка ответа. Соединение
    каждый раз новое — после сна или перезапуска демона переподключаться не к чему."""

    def __init__(self, sock_path: str | None, timeout: float = 5.0):
        self.sock_path = sock_path
        self.timeout = timeout

    def __call__(self, event: dict) -> bool:
        import socket
        if not self.sock_path:
            return False
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect(self.sock_path)
            s.sendall((json.dumps(event, ensure_ascii=False) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n") and len(buf) < 65536:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
            resp = json.loads(buf or b"{}")
            return isinstance(resp, dict) and resp.get("ok") is True
        except (OSError, ValueError):
            return False
        finally:
            s.close()


# ====================================================================== план
class Reminders:
    def __init__(self, cal: AdCalendar, activity=None, sender=None, mono=time.monotonic,
                 out=None):
        self.cal = cal
        self.tz = cal._tz()
        self.notified_path = cal.state_dir / "notified.json"
        self.activity = activity if activity is not None else WorkWatchActivity()
        self.sender = sender
        self.mono = mono
        self.out = out or (lambda msg: None)
        self._stale_since = None          # с какого момента (monotonic) нет источника ввода
        self._stale_seen = None           # когда последний раз это проверяли (monotonic)
        self._last_reconcile = None
        self._last_sent = None
        self._errors: set[str] = set()     # о чём уже написали в журнал (без повторов)

    # ---------------- время
    def now(self) -> dt.datetime:
        return self.cal.now().astimezone(self.tz)

    def at(self, day: dt.date, t: dt.time) -> dt.datetime:
        return dt.datetime.combine(day, t, tzinfo=self.tz)

    # ---------------- реклама
    def _channel_cfg(self, key: str):
        return next((c for c in self.cal.cfg["channels"] if c["key"] == key), None)

    def is_youtube(self, key: str) -> bool:
        ch = self._channel_cfg(key)
        return bool(ch) and (ch["key"].lower().startswith("yt")
                             or "youtube" in ch["title"].lower())

    def ads(self, events: list[dict], entries: dict, today: dt.date) -> list[dict]:
        """Реклама из календаря (только то, что в нём есть) с данными учёта."""
        lo = (today - dt.timedelta(days=LOOKBACK_DAYS)).isoformat()
        marker = self.cal.cfg["marker"].strip()
        out = []
        for ev in events:
            if ev["date"] < lo:
                continue
            en = entries.get(ev["id"])
            if en and en.get("status") not in ACTIVE:
                continue                   # отменена мной или удалена хозяином
            ch = self.cal.channel_of_color(ev["color"])
            who = ((en or {}).get("advertiser") or ev["name"]).replace(marker, "")
            t = (en or {}).get("time")
            hold = (en or {}).get("hold_hours")
            price = (en or {}).get("price_rub")
            out.append({
                "id": ev["id"], "date": dt.date.fromisoformat(ev["date"]),
                "channel": ch, "title": self.cal.channel_title(ch),
                "who": _short(who) or "без названия",
                "mine": bool(en and en.get("mine")),
                "time": t if isinstance(t, str) and TIME_RE.match(t) else None,
                "fmt": (en or {}).get("fmt") or None,
                "hold": hold if isinstance(hold, int) and not isinstance(hold, bool)
                and hold > 0 else None,
                "price": price, "paid": bool(en and en.get("paid")),
                "exchange": self.cal._exchange(ev, en),
                "youtube": self.is_youtube(ch)})
        out.sort(key=lambda a: (a["date"], a["time"] or "99:99", a["channel"], a["id"]))
        return out

    def delete_due(self, a: dict):
        """Момент удаления поста (публикация + D часов) или None."""
        if a["youtube"] or not a["hold"] or not a["time"]:
            return None
        h, m = (int(x) for x in a["time"].split(":"))
        pub = dt.datetime.combine(a["date"], dt.time(h, m), tzinfo=self.tz)
        return (pub.astimezone(dt.timezone.utc)
                + dt.timedelta(hours=a["hold"])).astimezone(self.tz)

    def send_at(self, due: dt.datetime) -> dt.datetime:
        """Ночь (00:00–08:30 МСК) — переносим на 08:30 того же утра."""
        local = due.astimezone(self.tz)
        if local.time() < MORNING_FROM:
            return self.at(local.date(), MORNING_FROM)
        return local

    def asktime_day(self, a: dict):
        """День снятия поста, если формат известен, а время публикации — нет."""
        if a["youtube"] or not a["hold"] or a["time"]:
            return None
        return a["date"] + dt.timedelta(days=math.ceil(a["hold"] / 24))

    def missing(self, a: dict) -> list[str]:
        miss = []
        if not a["youtube"]:
            if not a["time"]:
                miss.append("времени")
            if not a["fmt"]:
                miss.append("формата")
        if a["price"] is None and not a["exchange"]:
            miss.append("цены")
        return miss

    @staticmethod
    def key(a: dict, kind: str) -> str:
        return f"{a['id']}|{kind}|{a['date'].isoformat()}"

    # ---------------- утро
    def morning_parts(self, ads: list[dict], day: dt.date, done: dict | None = None) -> dict:
        """Состав утреннего события на день day. done — уже сказанное (notified items)."""
        done = done or {}
        tomorrow = day + dt.timedelta(days=1)
        today = [a for a in ads if a["date"] == day]
        pay = [a for a in ads if a["date"] == tomorrow and not a["paid"] and not a["exchange"]
               and self.key(a, "pay") not in done]
        ask = []
        for a in ads:
            d = self.asktime_day(a)
            if d and day - dt.timedelta(days=2) <= d <= day and \
                    self.key(a, "asktime") not in done:
                ask.append((a, d))
        nodata = [(a, m) for a in ads if day <= a["date"] <= day + dt.timedelta(days=NODATA_DAYS)
                  for m in [self.missing(a)] if m]
        return {"day": day, "today": today, "pay": pay, "ask": ask, "nodata": nodata,
                "empty": not (today or pay or ask)}

    def _ad_line(self, a: dict) -> str:
        bits = [f"{a['title']} — {a['who']}"]
        if a["fmt"]:
            bits.append(f"формат {a['fmt']}")
        bits.append(f"в {a['time']} МСК" if a["time"] else "время неизвестно")
        if a["exchange"]:
            bits.append("биржа")
        else:
            bits.append("оплачено" if a["paid"] else "не оплачено")
        bits.append("моя метка" if a["mine"] else "его метка")
        return ", ".join(bits)

    def morning_text(self, p: dict) -> str:
        sections = []
        if p["today"]:
            sections.append((f"Сегодня, {_ddmm(p['day'])}, реклама ({len(p['today'])}): ",
                             [self._ad_line(a) for a in p["today"]], "; ", "."))
        if p["pay"]:
            sections.append(("", [f"Завтра реклама {a['who']} в канале {a['title']}, оплаты "
                                  f"нет: напомнить менеджеру" for a in p["pay"]], ". ", "."))
        if p["ask"]:
            sections.append(("", [f"Время публикации неизвестно, спроси хозяина: когда снять "
                                  f"пост {a['who']} ({a['title']}, формат {a['fmt']}, реклама "
                                  f"{_ddmm(a['date'])}, снять {_ddmm(d)})"
                                  for a, d in p["ask"]], ". ", "."))
        if p["nodata"]:
            sections.append((f"Без данных на {NODATA_DAYS} дней: ",
                             [f"{_ddmm(a['date'])} {a['who']} ({a['title']}): нет "
                              + ", ".join(m) for a, m in p["nodata"]], "; ", "."))
        return fit(sections)

    # ---------------- notified.json
    def load_notified(self) -> dict:
        try:
            data = json.loads(self.notified_path.read_text("utf-8"))
        except FileNotFoundError:
            data = None
        except (OSError, ValueError):
            # испорченный файл не затираем молча: откладываем в сторону и начинаем заново
            try:
                self.notified_path.replace(self.notified_path.with_name(
                    f"notified.broken-{int(time.time())}.json"))
            except OSError:
                pass
            data = None
        if not isinstance(data, dict):
            data = {}
        items = data.get("items") if isinstance(data.get("items"), dict) else {}
        sent = [t for t in data.get("sent_times") or []
                if isinstance(t, (int, float)) and not isinstance(t, bool)]
        return {"version": 1, "items": {k: v for k, v in items.items() if isinstance(v, dict)},
                "sent_times": sent}

    def save_notified(self, data: dict, now: dt.datetime) -> None:
        cut = (now - dt.timedelta(days=KEEP_DAYS)).isoformat()
        data["items"] = {k: v for k, v in data["items"].items()
                         if str(v.get("at", "")) >= cut}
        ts = now.timestamp()
        data["sent_times"] = [t for t in data["sent_times"] if ts - 3600 < t <= ts + 60]
        _atomic_write(self.notified_path, json.dumps(data, ensure_ascii=False, indent=1) + "\n")

    # ---------------- кто за компьютером
    def morning_trigger(self, now: dt.datetime):
        """Когда хозяин впервые после 08:30 дал ввод (datetime) или None."""
        start = self.at(now.date(), MORNING_FROM)
        if now < start:
            return None
        act = self.activity()
        fresh = bool(act and act.get("updated")
                     and abs(now.timestamp() - act["updated"]) <= STALE_SOURCE_SEC)
        if fresh:
            self._stale_since = None
            la = act.get("last_active")
            if la and la >= start.timestamp():
                return dt.datetime.fromtimestamp(min(la, now.timestamp()), self.tz)
            return None
        # work-watch не работает: ждём 15 минут непрерывных наблюдений (сон не считается,
        # перерыв в проверках больше 3 минут начинает отсчёт заново) и шлём не раньше его
        # обычного времени
        mono = self.mono()
        if self._stale_since is None or self._stale_seen is None or \
                not 0 <= mono - self._stale_seen <= 180:
            self._stale_since = mono
        self._stale_seen = mono
        if mono - self._stale_since >= STALE_SOURCE_SEC and \
                now >= self.at(now.date(), FALLBACK_MORNING):
            return now
        return None

    # ---------------- такт датчика
    def jobs(self, ads: list[dict], data: dict, now: dt.datetime) -> list[dict]:
        """Что пора отправить. Попутно помечает пропущенное (старше 2 суток)."""
        items = data["items"]
        out = []
        today = now.date()
        mkey = f"morning|{today.isoformat()}"
        m = items.get(mkey)
        if m is None:
            trig = self.morning_trigger(now)
            if trig is not None:
                m = items[mkey] = {"status": "due", "at": now.isoformat(timespec="seconds"),
                                   "first_input": trig.isoformat(timespec="seconds")}
        if m and m.get("status") == "due":
            parts = self.morning_parts(ads, today, items)
            if parts["empty"]:
                m["status"] = "empty"          # сказать нечего — молчим весь день
                self.cal._log("remind_morning", "-", "empty")
            else:
                out.append({"kind": "today_ads", "key": mkey, "fire_at": now, "parts": parts,
                            "first_input": m.get("first_input")})
        for a in ads:
            due = self.delete_due(a)
            if due is None:
                continue
            k = self.key(a, "delete")
            if k in items:
                continue
            fire = self.send_at(due)
            if now < fire:
                continue
            if now - due > LATE_LIMIT:
                items[k] = {"status": "skipped", "at": now.isoformat(timespec="seconds"),
                            "due_at": due.isoformat(timespec="minutes")}
                self.cal._log("remind_delete", a["id"], "пропущено: старше 2 суток")
                continue
            out.append({"kind": "delete_post", "key": k, "fire_at": fire, "due": due, "ad": a})
        out.sort(key=lambda j: (j["fire_at"], j["kind"] != "today_ads"))
        return out

    def event_for(self, job: dict, now: dt.datetime) -> dict:
        ev = {"op": "event", "module": MODULE, "kind": job["kind"], "urgency": "normal"}
        if job["kind"] == "today_ads":
            ev["text"] = self.morning_text(job["parts"])
            return ev
        a, due = job["ad"], job["due"]
        late = _minutes(now - due)
        h, mnt = a["time"].split(":")
        text = (f"Пора удалить пост: {a['who']}, канал {a['title']}, куплен на "
                f"{a['date'].strftime('%d.%m.%Y')}, формат {a['fmt']}, опубликован "
                f"{_ddmm(a['date'])} в {h}:{mnt} МСК. Срок удаления {_ddmm(due.date())} "
                f"{_hm(due)} МСК (due_at={due.isoformat(timespec='minutes')}, "
                f"late_by={late} мин)")
        if late >= 1:
            text += f", опоздала на {late} мин"
        text += ". " + ("Моя метка" if a["mine"] else "Его метка") + \
            (", биржа." if a["exchange"] else ".")
        ev.update({"text": text[:TEXT_MAX], "due_at": due.isoformat(timespec="minutes"),
                   "late_by": late})
        return ev

    def _note_error(self, what: str) -> None:
        if what not in self._errors:
            self._errors.add(what)
            self.cal._log("sensor", "-", what)
            self.out(what)

    def _clear_error(self, prefix: str) -> None:
        self._errors = {e for e in self._errors if not e.startswith(prefix)}

    def tick(self) -> dict | None:
        """Один такт: сверка (раз в 30 мин), план, не больше одного события. Возвращает
        отправленное событие (для тестов) или None."""
        now = self.now()
        ts = now.timestamp()
        if self._last_reconcile is None or not (0 <= ts - self._last_reconcile < RECONCILE_SEC):
            self._last_reconcile = ts
            try:
                self.cal.reconcile_quiet()
            except CalendarError:
                pass                           # причина попадёт в журнал ниже, при чтении
        try:
            events, entries = self.cal.snapshot()
        except CalendarError as e:
            self._note_error(f"calendar_unreadable:{type(e).__name__}")
            return None
        self._clear_error("calendar_unreadable")
        data = self.load_notified()
        before = json.dumps(data, sort_keys=True)
        jobs = self.jobs(self.ads(events, entries, now.date()), data, now)
        sent = None
        data["sent_times"] = [t for t in data["sent_times"] if ts - 3600 < t <= ts + 60]
        last = max([self._last_sent or 0.0] + data["sent_times"])
        gap_ok = not last or not (0 <= ts - last < EVENT_GAP_SEC)
        if jobs and gap_ok and len(data["sent_times"]) < MAX_PER_HOUR and self.sender:
            job = jobs[0]
            event = self.event_for(job, now)
            # «не больше одного раза»: сначала отметка, потом отправка; не ушло — снимаем
            prev = data["items"].get(job["key"])
            data["items"][job["key"]] = {"status": "sending",
                                         "at": now.isoformat(timespec="seconds")}
            self.save_notified(data, now)
            ok = bool(self.sender(event))
            if ok:
                rec = {"status": "sent", "at": now.isoformat(timespec="seconds")}
                if job["kind"] == "delete_post":
                    rec.update(due_at=event["due_at"], late_by=event["late_by"])
                    self.cal._log("remind_delete", job["ad"]["id"],
                                  f"sent late_by={event['late_by']}")
                else:
                    p = job["parts"]
                    for a in p["pay"]:
                        data["items"][self.key(a, "pay")] = {"status": "sent", "at": rec["at"]}
                    for a, _d in p["ask"]:
                        data["items"][self.key(a, "asktime")] = {"status": "sent",
                                                                 "at": rec["at"]}
                    self.cal._log("remind_morning", "-",
                                  f"sent today={len(p['today'])} pay={len(p['pay'])} "
                                  f"ask={len(p['ask'])} nodata={len(p['nodata'])}")
                data["items"][job["key"]] = rec
                data["sent_times"].append(ts)
                self._last_sent = ts
                self.out(f"событие {job['kind']} отправлено")
                self._clear_error("send_failed")
                sent = event
            else:
                if prev is None:
                    data["items"].pop(job["key"], None)
                else:
                    data["items"][job["key"]] = prev
                self._note_error("send_failed")
            self.save_notified(data, now)
        elif json.dumps(data, sort_keys=True) != before:
            self.save_notified(data, now)
        return sent

    # ---------------- ad_agenda (без побочных эффектов)
    def agenda(self, days=7) -> dict:
        try:
            days = int(days if days is not None else 7)
        except (TypeError, ValueError):
            raise CalendarError("days: нужно целое число от 1 до 60") from None
        if not 1 <= days <= 60:
            raise CalendarError("days: от 1 до 60")
        now = self.now()
        today = now.date()
        end = today + dt.timedelta(days=days)
        events, entries = self.cal.snapshot()
        ads = self.ads(events, entries, today)
        done = self._read_notified_quiet()
        items = []
        for a in ads:
            if not today <= a["date"] <= end:
                continue
            v = {"id": a["id"], "date": a["date"].isoformat(), "кто": a["who"],
                 "канал": a["title"], "метка": "моя" if a["mine"] else "его",
                 "формат": a["fmt"], "время": a["time"], "биржа": a["exchange"],
                 "оплачено": a["paid"], "цена_руб": a["price"]}
            due = self.delete_due(a)
            if a["youtube"]:
                v["удалить"] = "не нужно (YouTube, часть видео)"
            elif due:
                v["удалить"] = due.isoformat(timespec="minutes")
            elif self.asktime_day(a):
                v["удалить"] = (f"время публикации неизвестно: спрошу утром "
                                f"{self.asktime_day(a).isoformat()}")
            elif a["fmt"]:
                v["удалить"] = "формат без часов — напоминания не будет"
            else:
                v["удалить"] = "формат неизвестен"
            miss = self.missing(a)
            if miss:
                v["не_хватает"] = miss
            items.append({k: x for k, x in v.items() if x is not None})
        reminders = []
        for i in range(days + 1):
            d = today + dt.timedelta(days=i)
            p = self.morning_parts(ads, d, done if d == today else None)
            mk = done.get(f"morning|{d.isoformat()}", {})
            if p["empty"] and not mk:
                continue
            st = mk.get("status")
            reminders.append({
                "когда": (f"{d.isoformat()} утром, при первом вводе после 08:30 МСК (без "
                          f"work-watch — в 09:30)"),
                "что": "today_ads: " + ", ".join(
                    x for x in [f"сегодня реклам {len(p['today'])}" if p["today"] else "",
                                "оплата завтра: " + ", ".join(a["who"] for a in p["pay"])
                                if p["pay"] else "",
                                "спросить время: " + ", ".join(a["who"] for a, _ in p["ask"])
                                if p["ask"] else ""] if x) or "today_ads",
                "статус": {"sent": "отправлено", "empty": "сказать было нечего",
                           "due": "отправляю", "sending": "отправляю"}.get(st, "запланировано")})
        lo = now - LATE_LIMIT
        for a in ads:
            due = self.delete_due(a)
            if due is None:
                continue
            fire = self.send_at(due)
            if not (lo <= due and fire.date() <= end):
                continue
            rec = done.get(self.key(a, "delete"), {})
            st = rec.get("status")
            r = {"когда": fire.isoformat(timespec="minutes"),
                 "due_at": due.isoformat(timespec="minutes"),
                 "что": f"delete_post: удалить пост {a['who']} ({a['title']}, реклама "
                        f"{a['date'].isoformat()}, формат {a['fmt']})",
                 "статус": {"sent": "отправлено", "skipped": "пропущено",
                            "sending": "отправляю"}.get(st, "запланировано" if now < fire
                                                        else "отправлю на ближайшем такте")}
            if fire != due:
                r["перенос"] = "ночь: перенесено на 08:30"
            reminders.append(r)
        reminders.sort(key=lambda r: r["когда"])
        return {"сейчас": now.isoformat(timespec="minutes"), "дней": days,
                "реклама": items, "напоминания": reminders}

    def _read_notified_quiet(self) -> dict:
        try:
            data = json.loads(self.notified_path.read_text("utf-8"))
            items = data.get("items") if isinstance(data, dict) else None
            return {k: v for k, v in (items or {}).items() if isinstance(v, dict)}
        except (OSError, ValueError):
            return {}


def fit(sections, limit: int = TEXT_MAX) -> str:
    """Склеивает разделы (заголовок, пункты, разделитель, конец), не выходя за limit.
    Что не влезло — «ещё N, полностью в ad_agenda»."""
    out, dropped = "", 0
    tail = " Ещё {n}: полностью в ad_agenda."
    for head, lines, sep, end in sections:
        part, used = "", 0
        for ln in lines:
            cand = (head + ln) if not part else part + sep + ln
            if len(out) + len(cand) + len(end) + 1 + len(tail) + 4 <= limit:
                part, used = cand, used + 1
            else:
                break
        dropped += len(lines) - used
        if part:
            out = (out + " " if out else "") + part + end
    if dropped:
        out += tail.format(n=dropped)
    return out[:limit]
