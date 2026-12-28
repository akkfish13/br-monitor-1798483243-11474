"""Telegram notifier for the public BLACK RUSSIA occupancy feed."""
import json
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

URL = "https://api.blackrussia.online/servers.json"
MSK = timezone(timedelta(hours=3))


@dataclass(frozen=True)
class Server:
    number: int
    name: str
    online: int
    limit: int
    status: str

    @property
    def available(self):
        # Zero is ambiguous during restarts. Treat unknown statuses conservatively.
        return self.online > 0 and self.status.casefold() in ("", "online", "on", "active", "онлайн", "работает")

    @property
    def free(self):
        return max(0, self.limit - self.online) if self.available else None

    @property
    def title(self):
        return f"№{self.number:02d} · {self.name}"

    @property
    def icon(self):
        return "⚪" if not self.available else ("🟢" if self.free else "🔴")

    def info(self):
        lines = [f"{self.icon} {self.title}"]
        if not self.available:
            lines.append("Доступность не подтверждена. " + (self.status or "Онлайн равен нулю."))
        else:
            lines.append(f"Игроков: {min(self.online, self.limit)} из {self.limit}")
            lines.append(f"Свободно мест: {self.free}")
            if self.online > self.limit:
                lines.append(f"Возможная очередь: ≈{self.online - self.limit}")
        return "\n".join(lines)


def parse(rows):
    if not isinstance(rows, list):
        raise ValueError("Unexpected server list")
    result = {}
    for item in rows:
        try:
            number, online, limit = (int(str(item[k])) for k in ("id", "online", "maxonline"))
            name = str(item.get("firstname") or item.get("name") or "").split("|")[-1].strip()
            status = str(item.get("status") or "").strip()[:60]
            if not (0 < number <= 99999 and 0 <= online <= 1000000 and 0 < limit <= 1000000):
                continue
            if name and len(name) <= 40 and name.isprintable():
                result[number] = Server(number, name, online, limit, status)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    if not result:
        raise ValueError("No valid data")
    return dict(sorted(result.items()))


def download():
    req = Request(URL, headers={"Accept": "application/json", "User-Agent": "BR-Notifier/1.0", "Cache-Control":"no-cache"})
    with urlopen(req, timeout=10) as r:
        if not r.url.startswith("https://"):
            raise ValueError("HTTPS required")
        date = r.headers.get("Date")
        if int(r.headers.get("Age", "0")) > 90 or (date and time.time() - parsedate_to_datetime(date).timestamp() > 90):
            raise ValueError("Expired response")
        raw = r.read(1000001)
    if len(raw) > 1000000:
        raise ValueError("Response too large")
    return parse(json.loads(raw))


class Feed:
    def __init__(self, interval=30, loader=download, clock=time.monotonic):
        self.interval, self.loader, self.clock = interval, loader, clock
        self.due, self.received, self.rows = 0, None, {}
        self.stamp = ""
        self.failed = False

    def refresh(self):
        if self.clock() < self.due:
            return
        try:
            self.rows = self.loader()
            self.received = self.clock()
            self.stamp = datetime.now(MSK).strftime("%d.%m %H:%M:%S МСК")
            self.failed = False
        except Exception as exc:
            self.failed = True
            logging.warning("Список серверов недоступен (%s). Повтор через %s с.", type(exc).__name__, self.interval)
        self.due = self.clock() + self.interval

    @property
    def fresh(self):
        return self.received is not None and not self.failed and self.clock() - self.received <= self.interval + 10

    def footer(self):
        if not self.rows:
            return "⚠️ Не удалось получить список серверов. Попробуй позже."
        return ("Обновлено " if self.fresh else "⚠️ Старые данные от ") + self.stamp


COMMANDS = {
    "start": "Главное меню",
    "servers": "Все серверы",
    "free": "Где больше свободных мест",
    "alerts": "Мои уведомления",
    "stop": "Отключить все уведомления",
    "help": "Как пользоваться ботом",
    "id": "Мой Telegram ID",
}
HOME = [[("📋 Все серверы", "list:0"), ("🟢 Есть места", "free:0")],
        [("🔔 Мои уведомления", "alerts"), ("Помощь", "help")]]
BACK = [("🏠 Меню", "start")]
PAGE = 10
ALIASES = dict(enumerate("""
ред грин блю еллоу оранж пурпл лайм пинк черри блэк индиго вайт маджента кримсон голд азур платинум аква грей айс чилли чоко
москва спб уфа сочи казань самара ростов анапа екб краснодар арзамас новосибирск грозный саратов омск иркутск волгоград воронеж
белгород махачкала владикавказ владивосток калининград челябинск красноярск чебоксары хабаровск пермь тула рязань мурманск пенза курск
архангельск оренбург киров кемерово тюмень тольятти иваново ставрополь смоленск псков брянск орел ярославль барнаул липецк ульяновск
якутск тамбов братск астрахань чита кострома владимир калуга новгород таганрог вологда тверь томск ижевск сургут подольск магадан
череповец норильск астана ташкент минск аляска
""".split(), 1))
OTHER = {"питер":24,"санктпетербург":24,"екатеринбург":31,"блек":10,"мск":23,"блу":3,"рэд":1,"новосиб":34}


class ApiError(Exception):
    def __init__(self, code, delay=0):
        self.code, self.delay = code, delay
        super().__init__(str(code))


class Telegram:
    def __init__(self, token):
        self.base = "https://api.telegram.org/bot" + token + "/"

    def call(self, method, **params):
        req = Request(self.base + method, data=json.dumps(params).encode(),
                      headers={"Content-Type": "application/json"})
        try:
            with urlopen(req, timeout=params.get("timeout", 0) + 12) as res:
                body = json.load(res)
        except HTTPError as exc:
            try:
                body = json.load(exc)
            except ValueError:
                raise ApiError(exc.code) from None
        if not body.get("ok"):
            if method == "editMessageText" and "message is not modified" in body.get("description", ""):
                return
            raise ApiError(body.get("error_code", 0), body.get("parameters", {}).get("retry_after", 0))
        return body["result"]

    def show(self, chat, text, buttons, edit=None):
        markup = {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in buttons]}
        args = dict(chat_id=chat, text=text, reply_markup=markup)
        if edit is not None:
            try:
                return self.call("editMessageText", message_id=edit, **args)
            except ApiError as exc:
                if exc.code != 400:
                    raise
        return self.call("sendMessage", **args)


def database(path):
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS alerts (
        chat INTEGER, sid INTEGER, target INTEGER, PRIMARY KEY(chat, sid))""")
    db.commit()
    return db


def find_server(query, rows):
    q = query.casefold().replace("ё", "е").strip().lstrip("№#").strip()
    if q.isdecimal() and len(q) <= 6:
        return rows.get(int(q))
    q = q.replace("-", "").replace(" ", "")
    for sid, server in rows.items():
        if q and (q == server.name.casefold().replace("-", "").replace(" ", "")
                  or q == ALIASES.get(sid) or OTHER.get(q) == sid):
            return server
    return None


class Bot:
    def __init__(self, db, tg, feed, owner=None):
        self.db, self.tg, self.feed, self.owner = db, tg, feed, owner
        if owner:
            with db:
                db.execute("DELETE FROM alerts WHERE chat != ?", (owner,))
        self.last_checked = None

    def subscriptions(self, chat):
        return dict(self.db.execute("SELECT sid,target FROM alerts WHERE chat=? ORDER BY sid", (chat,)))

    def remove(self, chat, sid=None):
        with self.db:
            if sid is None:
                self.db.execute("DELETE FROM alerts WHERE chat=?", (chat,))
            else:
                self.db.execute("DELETE FROM alerts WHERE chat=? AND sid=?", (chat, sid))

    def menu(self, chat):
        f = self.feed
        summary = ""
        if f.fresh:
            summary = f"Серверов с местами: {sum(bool(s.free) for s in f.rows.values())} из {len(f.rows)}\n"
        return ("🏁 BLACK RUSSIA  ·  Мониторинг\n\n" + summary +
                f"Мои уведомления: {len(self.subscriptions(chat))}\n{f.footer()}\n\n"
                "Отправь номер или название сервера, например 23, MOSCOW или Москва.", HOME)

    def listing(self, mode, page):
        rows = list(self.feed.rows.values())
        if mode == "free":
            rows = sorted((s for s in rows if s.free), key=lambda s: -s.free) if self.feed.fresh else []
        if not rows:
            return ("Сейчас нет подтверждённых свободных мест.\n" + self.feed.footer(),
                    [[("↻ Проверить", mode+":0")], BACK])
        last = (len(rows)-1)//PAGE
        page = min(last, max(0, page))
        visible = rows[page*PAGE:(page+1)*PAGE]
        buttons = []
        for s in visible:
            count = "?" if s.free is None else ("+"+str(s.free) if s.free else "полон")
            buttons.append([(f"{s.icon} {s.title}  ·  {count}", f"server:{s.number}")])
        nav = []
        if page:
            nav.append(("‹ Назад", f"{mode}:{page-1}"))
        nav.append(("↻ Обновить", f"{mode}:{page}"))
        if page < last:
            nav.append(("Далее ›", f"{mode}:{page+1}"))
        title = "Больше всего мест" if mode == "free" else "Все серверы"
        return (f"{title}  ·  {page+1}/{last+1}\n+N — свободные места, ? — нет данных\n{self.feed.footer()}",
                buttons + [nav, BACK])

    def alerts(self, chat):
        current = self.subscriptions(chat)
        if not current:
            return "🔕 Уведомлений нет. Выбери сервер и нажми кнопку с колокольчиком.", HOME
        buttons = []
        for sid, target in current.items():
            s = self.feed.rows.get(sid)
            title = s.title if s else f"№{sid}"
            buttons.append([(f"{title} · ≥{target}", f"server:{sid}"), ("Отключить", f"off:{sid}")])
        return ("🔔 Мои уведомления\nБот напишет один раз, когда освободится нужное число мест.",
                buttons + [[("Отключить все", "confirm")], BACK])

    def card(self, chat, sid, note=""):
        s = self.feed.rows.get(sid)
        if not s:
            return "Сервер не найден.\n"+self.feed.footer(), HOME
        threshold = self.subscriptions(chat).get(sid)
        lines = [s.info(), self.feed.footer()]
        if note:
            lines += ["", note]
        if threshold:
            lines += ["", f"🔔 Уведомлю один раз, когда будет мест: {threshold} или больше."]
        options = [(f"🔔 ≥{n}", f"watch:{sid}:{n}") for n in (1, 5, 20)
                   if (not self.feed.fresh or (s.free or 0) < n) and n <= s.limit and n != threshold]
        buttons = []
        if options:
            lines += ["", "Выбери минимальное число свободных мест."]
            buttons.append(options)
        elif s.free and self.feed.fresh and not threshold:
            lines += ["", "Места уже есть. Для своего порога отправь, например, "
                      f"/watch {sid} {min(s.limit, s.free+1)}"]
        if threshold:
            buttons.append([("🔕 Отключить", f"off:{sid}")])
        buttons += [[("↻ Обновить", f"server:{sid}"), ("📋 Серверы", f"list:{list(self.feed.rows).index(sid)//PAGE}")], BACK]
        return "\n".join(lines), buttons

    def watch(self, chat, sid, target):
        s = self.feed.rows.get(sid)
        if not s:
            return "Сервер не найден.\n"+self.feed.footer(), HOME
        if not 1 <= target <= s.limit:
            return self.card(chat, sid, f"Укажи порог от 1 до {s.limit}.")
        if self.feed.fresh and (s.free or 0) >= target:
            return self.card(chat, sid, "✅ Уже хватает мест. Новое уведомление не добавлено.")
        active = self.subscriptions(chat)
        if sid not in active and len(active) >= 10:
            return "Уже выбрано 10 серверов. Отключи одно из уведомлений.", HOME
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO alerts VALUES (?,?,?)", (chat, sid, target))
        return self.card(chat, sid, "Сохранено. Можно закрыть Telegram.")

    def route(self, chat, value, callback=False):
        items = value.strip().split()
        cmd = items[0].lower().split("@")[0] if items else ""
        if not callback:
            action = {"/start":"start", "/servers":"list:0", "/free":"free:0", "/alerts":"alerts",
                      "/stop":"stop", "/help":"help", "/id":"id"}.get(cmd, "search")
        else:
            action = value
        if action == "id":
            return f"Твой Telegram ID: {chat}", [BACK]
        if action == "help":
            return (f"Отправь название или номер сервера. Например, RED или 1.\n\n"
                    "🔔 Нажми ≥1, ≥5 или ≥20. Свой порог можно задать командой /watch RED 10. "
                    "Новое значение заменяет прежнее для этого сервера.\n\n"
                    f"Проверяю примерно раз в {self.feed.interval} с. Уведомление одноразовое. "
                    "Места могут занять до входа. Очередь оценивается по превышению лимита.\n\n"
                    "Использую публичный список BLACK RUSSIA. Игровые данные для входа не нужны.", HOME)
        if action == "confirm":
            return "Отключить все уведомления?", [[("Да", "stop"), ("Назад", "alerts")]]
        if action == "stop":
            self.remove(chat)
            return "Все уведомления отключены.", HOME
        if action.startswith("off:"):
            self.remove(chat, int(action.split(":")[1]))
            return self.alerts(chat)
        self.feed.refresh()
        if action == "start":
            return self.menu(chat)
        if action == "alerts":
            return self.alerts(chat)
        if action.startswith(("list:", "free:")):
            mode, page = action.split(":")
            return self.listing(mode, int(page))
        if action.startswith("server:"):
            return self.card(chat, int(action.split(":")[1]))
        if action.startswith("watch:"):
            _, sid, target = action.split(":")
            return self.watch(chat, int(sid), int(target))
        if not self.feed.rows:
            return self.feed.footer(), HOME
        if cmd == "/watch":
            if len(items) not in (2,3) or (len(items)==3 and not (items[2].isdecimal() and len(items[2]) <= 7)):
                return "Пример команды для пяти свободных мест — /watch RED 5", HOME
            s = find_server(items[1], self.feed.rows)
            if s:
                return self.watch(chat, s.number, int(items[2]) if len(items)==3 else 1)
        else:
            s = find_server(value, self.feed.rows)
            if s:
                return self.card(chat, s.number)
        return "Не нашёл сервер. Отправь номер, например 1, или выбери из списка.", HOME

    def handle(self, update):
        cb = update.get("callback_query")
        msg = (cb or update).get("message") or {}
        room = msg.get("chat", {})
        chat = room.get("id")
        if cb:
            try:
                self.tg.call("answerCallbackQuery", callback_query_id=cb["id"])
            except ApiError as e:
                if e.code != 400:
                    raise
        if not chat or room.get("type") != "private" or (self.owner and chat != self.owner):
            return
        value = cb.get("data", "") if cb else msg.get("text", "")
        if not value:
            return
        try:
            text, buttons = self.route(chat, value, bool(cb))
        except (ValueError, IndexError):
            text, buttons = "Открой меню заново.", HOME
        self.tg.show(chat, text, buttons, msg.get("message_id") if cb else None)

    def tick(self):
        if not self.db.execute("SELECT 1 FROM alerts LIMIT 1").fetchone():
            return
        self.feed.refresh()
        if not self.feed.fresh or self.last_checked == self.feed.received:
            return
        self.last_checked = self.feed.received
        rows = self.db.execute("SELECT chat,sid,target FROM alerts ORDER BY chat,sid").fetchall()
        ready = {}
        for chat, sid, target in rows:
            s = self.feed.rows.get(sid)
            if s and (s.free or 0) >= target:
                ready.setdefault(chat, []).append(s)
        for chat, servers in ready.items():
            if not self.feed.fresh:
                break
            lines = ["🔔 Есть свободные места!", self.feed.footer(), ""]
            lines += [f"{s.title} · свободно {s.free} из {s.limit}" for s in servers]
            lines += ["", "Места могут быстро занять. Открой игру и проверь сервер."]
            try:
                self.tg.show(chat, "\n".join(lines), [[("🔔 Мои уведомления", "alerts")], BACK])
            except ApiError as exc:
                if exc.code == 403:
                    self.remove(chat)
                    continue
                raise
            with self.db:
                self.db.executemany("DELETE FROM alerts WHERE chat=? AND sid=?", [(chat, s.number) for s in servers])


def run():
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token or ":" not in token:
        sys.exit("Заполни поле токена Telegram в BotHost (BOT_TOKEN).")
    owner = os.environ.get("OWNER_ID", "").strip()
    if owner and (not owner.isdecimal() or int(owner) < 1):
        sys.exit("OWNER_ID должен быть положительным числом.")
    interval = int(os.getenv("CHECK_SECONDS", "30"))
    if not 20 <= interval <= 300:
        sys.exit("CHECK_SECONDS должен быть от 20 до 300.")
    path = Path(os.getenv("DATA_DIR") or ("/app/data" if Path("/app/data").is_dir() else "data"))
    path.mkdir(parents=True, exist_ok=True)
    tg = Telegram(token)
    bot = Bot(database(path/"br-alerts.sqlite3"), tg, Feed(interval), int(owner) if owner else None)
    offset = None
    initialized = False
    while True:
        try:
            if not initialized:
                tg.call("setMyCommands", commands=[dict(command=k, description=v) for k,v in COMMANDS.items()])
                initialized = True
                logging.info("Telegram подключён. Интервал %s с. Отправь /start.", interval)
            bot.tick()
            wait = 20
            if bot.db.execute("SELECT 1 FROM alerts LIMIT 1").fetchone():
                wait = max(1, min(wait, int(bot.feed.due - bot.feed.clock()) + 1))
            payload = dict(timeout=wait, allowed_updates=["message", "callback_query"], limit=20)
            if offset is not None:
                payload["offset"] = offset
            for update in tg.call("getUpdates", **payload):
                offset = update["update_id"] + 1
                try:
                    bot.handle(update)
                except ApiError as exc:
                    if exc.code not in (400,403):
                        raise
                    logging.warning("Не удалось ответить в чат (Telegram %s).", exc.code)
                bot.tick()
        except ApiError as exc:
            if exc.code in (401,404):
                sys.exit("Проверь токен Telegram в настройках BotHost.")
            if exc.code == 409:
                logging.error("Конфликт getUpdates. Останови вторую копию или отключи webhook.")
            else:
                logging.warning("Ошибка Telegram %s. Повтор подключения.", exc.code)
            time.sleep(max(exc.delay, 5))
        except (OSError, ValueError, sqlite3.Error) as exc:
            logging.warning("Временная ошибка (%s). Повтор через 5 с.", type(exc).__name__)
            time.sleep(5)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if "--check" in sys.argv:
        rows = download()
        print(f"Получено серверов: {len(rows)}. С местами: {sum(bool(s.free) for s in rows.values())}.")
        print(next(iter(rows.values())).info())
    else:
        run()
