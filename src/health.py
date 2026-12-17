"""Technical events only. Never persist exception text, updates or message bodies."""
import asyncio
import logging
import sqlite3
import time
from collections import Counter, deque
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram.methods import GetUpdates

log = logging.getLogger(__name__)
DAY = 86400
LABELS = {
    "admin": "Служебные уведомления",
    "notify": "Уведомления",
    "edit": "Обработка правок",
    "delete": "Обработка удалений",
    "capture": "Запись сообщений",
    "reminder": "Напоминания",
    "database": "База данных",
    "other": "Другие ошибки",
}


def duration(seconds):
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes} мин {seconds} с" if minutes else f"{seconds} с"


async def send_recovery(bot, cfg, seconds):
    for uid in dict.fromkeys((cfg.admin_user_id, cfg.her_user_id)):
        try:
            await bot.send_message(uid, "🟢 Бот снова на связи. Примерная длительность "
                                   f"перерыва — {duration(seconds)}.")
        except Exception:
            log.warning("Recovery message failed", extra={"health_user": uid,
                                                          "health_kind": "notify"})


class ErrorLog(logging.Handler):
    def __init__(self, health):
        super().__init__(logging.WARNING)
        self.health = health

    def emit(self, record):
        self.health.emit(record)


class Health:
    def __init__(self, path, cfg):
        self.path = path
        self.cfg = cfg
        self.pending = deque(maxlen=10000)
        self.changed = asyncio.Event()
        self.lock = asyncio.Lock()
        self.starting = True
        self.ready = None
        self.resume_at = None
        self.handler = ErrorLog(self)

    def emit(self, record):
        kind = getattr(record, "health_kind", None)
        uid = getattr(record, "health_user", 0)
        if record.name == __name__ and not kind:
            return
        if record.exc_info and isinstance(record.exc_info[1], sqlite3.Error):
            kind = "database"
        elif not kind:
            if record.levelno < logging.ERROR or record.name == "aiogram.dispatcher":
                return
            if record.name == "src.flow" and record.msg == "cannot notify admin":
                kind, uid = "admin", self.cfg.admin_user_id
            elif record.name == "src.flow":
                kind, uid = "reminder", self.cfg.her_user_id
            elif record.name.startswith("src.") or record.name == "aiogram.event":
                kind = "other"
            else:
                return
        self.pending.append((int(record.created), kind, uid))
        self.changed.set()

    def _save(self, now, ready, events):
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, "
                       "since INTEGER, beat INTEGER, offline INTEGER, cause TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS events (at INTEGER, kind TEXT, "
                       "uid INTEGER, seconds INTEGER DEFAULT 0)")
            state = db.execute("SELECT since, beat, offline, cause FROM state WHERE id=1").fetchone()
            since, beat, offline, cause = state or (now, now, None, None)
            if self.starting and state:
                db.execute("INSERT INTO events VALUES (?, 'restart', 0, 0)", (now,))
                if offline is None:
                    offline = beat
                    cause = "startup"
            if ready is False and offline is None:
                offline = now
                cause = "telegram"
            recovery = None
            if ready is True and offline is not None:
                seconds = max(0, now - offline)
                db.execute("INSERT INTO events VALUES (?, ?, 0, ?)", (now, cause, seconds))
                if seconds > 300:
                    recovery = seconds
                offline = cause = None
            db.execute("REPLACE INTO state VALUES (1, ?, ?, ?, ?)", (since, now, offline, cause))
            db.executemany("INSERT INTO events(at,kind,uid) VALUES (?,?,?)", events)
            db.execute("DELETE FROM events WHERE at < ?", (now - 30 * DAY,))
        return recovery

    async def flush(self, now, ready=None):
        async with self.lock:
            events = list(self.pending)
            self.pending.clear()
            try:
                result = await asyncio.to_thread(self._save, now, ready, events)
            except Exception:
                self.pending.extendleft(reversed(events))
                raise
            self.starting = False
            if ready is not None:
                self.ready = ready
            return result

    async def tick(self, bot, ready=None):
        try:
            seconds = await self.flush(int(time.time()), ready)
            if seconds:
                await send_recovery(bot, self.cfg, seconds)
        except Exception:
            log.exception("Health journal unavailable")

    def can_repeat(self):
        return self.resume_at is not None and time.monotonic() >= self.resume_at

    async def polling(self, make_request, bot, method):
        if not isinstance(method, GetUpdates):
            return await make_request(bot, method)
        try:
            result = await make_request(bot, method)
        except Exception:
            self.resume_at = None
            if self.ready is not False:
                await self.tick(bot, False)
            raise
        if self.ready is not True:
            await self.tick(bot, True)
        # A full batch can mean more callbacks are waiting. Allow dispatched
        # handlers a grace period after catch-up before evaluating timeouts.
        if len(result) >= (method.limit or 100):
            self.resume_at = None
        elif self.resume_at is None:
            self.resume_at = time.monotonic() + 30
        return result

    async def heartbeat(self, bot):
        while True:
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass
            self.changed.clear()
            await self.tick(bot)
            # Bound write frequency during repeated failures.
            await asyncio.sleep(0.25)

    def read(self, uid, cutoff):
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            since, offline = db.execute("SELECT since, offline FROM state WHERE id=1").fetchone()
            rows = db.execute("SELECT at,kind,seconds FROM events WHERE at>=? "
                              "AND uid IN (0,?) ORDER BY at DESC", (cutoff, uid)).fetchall()
        return since, offline, rows


async def report(health, owners, uid, days, now, calendar_down=False):
    cutoff = now - days * DAY
    since, offline, rows = await asyncio.to_thread(health.read, uid, cutoff)
    cfg = health.cfg
    zone = ZoneInfo(cfg.timezone)

    def stamp(ts):
        return datetime.fromtimestamp(ts, zone).strftime("%d.%m %H:%M")

    own = [o for o in owners if o.owner_user_id == uid and o.is_enabled]
    enabled = cfg.monitor_enabled and any(o.monitor_enabled for o in own)
    notify = enabled and any(o.monitor_enabled and o.notify_enabled for o in own)
    counts = Counter(kind for _, kind, _ in rows)
    downtime = sum(min(seconds, at - cutoff) for at, kind, seconds in rows if kind in ("startup", "telegram"))
    if offline is not None:
        downtime += now - max(offline, cutoff)
    problem = offline is not None or not own or calendar_down
    status = "🟢 Сбоев не зарегистрировано"
    if rows:
        status = "🟡 За период были ошибки или перерывы"
    if problem:
        status = "🔴 Есть проблема"
    period = {1: "24 часа", 7: "7 дней", 30: "30 дней"}[days]
    lines = [status, f"За {period} · {stamp(now)}", ""]
    if since > cutoff:
        lines.append(f"Наблюдение с {stamp(since)}")
    lines += ["Telegram — " + ("на связи" if offline is None else "перебой"),
              "Telegram Business — " + ("подключён" if own else "нет активного подключения"),
              "Журнал — " + ("включён" if enabled else "выключен"),
              "Уведомления — " + ("включены" if notify else "выключены"),
              f"Перезапусков — {counts['restart']}",
              f"Перерывов — {counts['startup'] + counts['telegram'] + int(offline is not None)}",
              f"Примерный простой — {duration(downtime)}", "", "Ошибки за период"]
    if calendar_down:
        lines.append("⚠️ Сбой календаря")
    for kind, label in LABELS.items():
        if kind == "admin" and uid != cfg.admin_user_id:
            continue
        if kind == "reminder" and uid != cfg.her_user_id:
            continue
        lines.append(f"{label} — {counts[kind]}")
    if rows:
        lines.extend(["", "Последние события"])
        for at, kind, seconds in rows[:8]:
            if kind in ("startup", "telegram"):
                reason = "связь с Telegram" if kind == "telegram" else "перезапуск бота"
                detail = f"{reason} · около {duration(seconds)}"
                at -= seconds
            elif kind == "restart":
                detail = "перезапуск"
            else:
                detail = LABELS[kind]
            lines.append(f"• {stamp(at)} · {detail}")
    return "\n".join(lines)
