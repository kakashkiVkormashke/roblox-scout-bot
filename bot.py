"""Personal Roblox discovery bot. Python 3.11+, standard library only."""
from __future__ import annotations

import argparse
import html
import http.client
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import secrets
import signal
import socket
import ssl
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("scout")
BUILD = "scout-popular-new-access-20261213"
FILTER_PROFILE = "popular-new-v1"
MIN_RATING_VOTES = 50
INVITED_USERNAMES = {"bertabernes"}
THEMES = {
    "all": ("Все темы", []),
    "horror": ("Хорроры", ["horror", "scary", "backrooms", "хоррор"]),
    "anime": ("Аниме", ["anime", "battlegrounds", "jujutsu", "аниме"]),
    "simulator": ("Симуляторы", ["simulator", "simulation", "симулятор"]),
    "tycoon": ("Тайкуны", ["tycoon", "тайкун"]),
    "survival": ("Выживание", ["survival", "survive", "выживание"]),
    "obby": ("Обби", ["obby", "platformer", "parkour", "обби"]),
    "rpg": ("RPG", ["rpg", "role playing"]),
    "racing": ("Гонки", ["racing", "driving", "race", "гонки"]),
}
SORTS = ("top-trending", "up-and-coming", "top-playing-now", "fun-with-friends")


def selected_themes(value):
    """Accept saved single-theme settings as well as a new multiple selection."""
    values = [value] if isinstance(value, str) else value
    if not values or "all" in values:
        return ["all"]
    return [key for key in THEMES if key in values] or ["all"]


def theme_label(value):
    return ", ".join(THEMES[key][0] for key in selected_themes(value))


class ApiError(Exception):
    def __init__(self, service, status=0, retry_after=0, detail="ошибка соединения/ответа"):
        super().__init__(f"{service}: HTTP {status}" if status else f"{service}: {detail}")
        self.service = service
        self.status = status
        self.retry_after = retry_after


def network_detail(error):
    """Classify failures without printing URLs, credentials or response bodies."""
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "истекло время ожидания"
    if isinstance(reason, socket.gaierror):
        return "ошибка DNS"
    if isinstance(reason, ssl.SSLError):
        return "ошибка TLS/сертификата"
    if isinstance(reason, ValueError):
        return "сервер вернул некорректный JSON"
    if isinstance(reason, (http.client.HTTPException, ConnectionError)):
        return "соединение прервано"
    return "сетевая ошибка (" + type(reason).__name__ + ")"


def request_json(url, payload=None, timeout=25, attempts=3):
    """Never include full URL in errors: Telegram URLs contain the bot token."""
    service = urllib.parse.urlsplit(url).hostname
    body = json.dumps(payload).encode() if payload is not None else None
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=body, headers={
            "User-Agent": "RobloxScoutBot/1.0", "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                result = json.load(response)
            if isinstance(result, dict) and result.get("ok") is False:
                raise ApiError(service, result.get("error_code", 0),
                               result.get("parameters", {}).get("retry_after", 0))
            return result
        except urllib.error.HTTPError as error:
            retry = 0
            try:
                retry = json.loads(error.read()).get("parameters", {}).get("retry_after", 0)
            except (ValueError, AttributeError):
                pass
            if error.code == 429 or error.code >= 500:
                if attempt < attempts - 1:
                    delay = (5 * 2 ** attempt) if error.code == 429 else 2 ** attempt
                    time.sleep(min(max(retry, delay), 60))
                    continue
            raise ApiError(service, error.code, retry) from None
        except (OSError, ValueError, http.client.HTTPException) as error:
            if attempt == attempts - 1:
                raise ApiError(service, detail=network_detail(error)) from None
            time.sleep(2 ** attempt)


def extract_games(value):
    """Extract universe IDs, skipping sponsored placements and non-game search rows."""
    result = {}
    def walk(node):
        if isinstance(node, dict):
            if node.get("isSponsored"):
                return
            if node.get("contentGroupType") not in (None, "Game", "Games"):
                return
            uid = node.get("universeId")
            if str(uid).isdigit() and int(uid) > 0:
                result[int(uid)] = node
            for child in node.values():
                if isinstance(child, (dict, list)):
                    walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)
    walk(value)
    return result


class Roblox:
    def __init__(self):
        self.session = str(uuid.uuid4())
        self.request_lock = threading.Lock()

    def get(self, host, path, **params):
        with self.request_lock:
            time.sleep(1)
            return request_json(f"https://{host}{path}?{urllib.parse.urlencode(params)}")

    def discover(self, theme):
        found, warnings, tags = {}, [], {}
        for sort in SORTS:
            try:
                data = self.get("apis.roblox.com", "/explore-api/v1/get-sort-content",
                                sessionId=self.session, sortId=sort, device="computer", country="all")
                games = extract_games(data)
                if not games:
                    warnings.append(f"Пустая подборка {sort}")
                found.update(games)
            except ApiError as error:
                warnings.append(str(error))
        chosen = selected_themes(theme)
        search_themes = chosen if chosen != ["all"] else [key for key in THEMES if key != "all"]
        for key in search_themes:
            term = THEMES[key][1][0]
            try:
                data = self.get("apis.roblox.com", "/search-api/omni-search",
                                searchQuery=term, sessionId=self.session, pageType="games")
                games = extract_games(data)
                found.update(games)
                for uid in games:
                    tags.setdefault(uid, set()).add(key)
            except ApiError as error:
                warnings.append(str(error))
        if not found:
            raise ApiError("Roblox: источники не вернули игры")
        ids = sorted(found)[:600]
        details = []
        for start in range(0, len(ids), 50):
            batch = ids[start:start + 50]
            try:
                rows = self.get("games.roblox.com", "/v1/games", universeIds=",".join(map(str, batch))).get("data", [])
                for row in rows:
                    if not row.get("id") or not row.get("rootPlaceId") or row.get("isContentRestricted"):
                        continue
                    original = found.get(row["id"], {})
                    up, down = original.get("totalUpVotes", 0), original.get("totalDownVotes", 0)
                    row["rating"] = round(up * 100 / (up + down), 1) if up + down else None
                    row["votes"] = up + down
                    row["tags"] = sorted(tags.get(row["id"], set()))
                    details.append(row)
            except ApiError as error:
                warnings.append(str(error))
        if not details:
            raise ApiError("Roblox: статистика недоступна")
        return details, warnings


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS games(id INTEGER PRIMARY KEY, data TEXT NOT NULL, observed REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS observations(id INTEGER, ts REAL, players INTEGER, PRIMARY KEY(id,ts));
            CREATE INDEX IF NOT EXISTS obs_time ON observations(ts);
            CREATE TABLE IF NOT EXISTS sent(id INTEGER PRIMARY KEY, ts REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS sent_scoped(scope TEXT, id INTEGER, ts REAL NOT NULL, PRIMARY KEY(scope,id));
        """)

    def get(self, key, default=None):
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, json.dumps(value)))

    def record(self, games, now=None):
        now = time.time() if now is None else now
        with self.lock, self.db:
            for game in games:
                uid = game["id"]
                self.db.execute("INSERT OR REPLACE INTO games VALUES(?,?,?)", (uid, json.dumps(game), now))
                latest = self.db.execute("SELECT MAX(ts) FROM observations WHERE id=?", (uid,)).fetchone()[0]
                if latest is None or now - latest >= 600:
                    self.db.execute("INSERT INTO observations VALUES(?,?,?)", (uid, now, game.get("playing", 0)))
            self.db.execute("DELETE FROM observations WHERE ts<?", (now - 30 * 86400,))
            self.db.execute("DELETE FROM games WHERE observed<?", (now - 30 * 86400,))
            self.db.execute("INSERT OR REPLACE INTO settings VALUES('last_scan',?)", (json.dumps(now),))

    def candidates(self, filters, now=None, scope=""):
        now = time.time() if now is None else now
        with self.lock:
            rows = self.db.execute("SELECT * FROM games WHERE observed>?", (now - 7200,)).fetchall()
            sent = ({r[0] for r in self.db.execute("SELECT id FROM sent_scoped WHERE scope=?", (scope,))}
                    if scope else {r[0] for r in self.db.execute("SELECT id FROM sent")})
            result = []
            for row in rows:
                game = json.loads(row["data"])
                if game["id"] in sent or not matches(game, filters, now):
                    continue
                # Closest measured baseline to 24h ago, with at least 30min of history.
                old = self.db.execute("SELECT players,ts FROM observations WHERE id=? AND ts<=? ORDER BY ABS(ts-?) LIMIT 1",
                                      (game["id"], row["observed"] - 1800, row["observed"] - 86400)).fetchone()
                game["growth"] = None
                if old and row["observed"] - old["ts"] <= 30 * 3600 and old["players"] > 0:
                    game["growth"] = (game.get("playing", 0) - old["players"]) * 100 / old["players"]
                    game["growth_hours"] = (row["observed"] - old["ts"]) / 3600
                if filters["mode"] == "growth" and (game["growth"] is None or game["growth"] < filters["min_growth"]):
                    continue
                game["observed"] = row["observed"]
                game["score"] = math.log1p(game.get("playing", 0)) + max(-5, min(10, (game["growth"] or 0) / 30))
                result.append(game)
            return sorted(result, key=lambda g: g["score"], reverse=True)

    def mark_sent(self, uid, scope=""):
        with self.lock, self.db:
            if scope:
                self.db.execute("INSERT OR REPLACE INTO sent_scoped VALUES(?,?,?)", (scope, uid, time.time()))
            else:
                self.db.execute("INSERT OR REPLACE INTO sent VALUES(?,?)", (uid, time.time()))

    def reset_sent(self, scope=""):
        with self.lock, self.db:
            if scope:
                self.db.execute("DELETE FROM sent_scoped WHERE scope=?", (scope,))
            else:
                self.db.execute("DELETE FROM sent")


class ScopedStore:
    """Share game statistics, but isolate each invited user's preferences/history."""
    def __init__(self, base, user_id):
        self.base = base
        self.scope = str(user_id)

    def get(self, key, default=None):
        return self.base.get("user:" + self.scope + ":" + key, default)

    def set(self, key, value):
        self.base.set("user:" + self.scope + ":" + key, value)

    def record(self, games, now=None):
        self.base.record(games, now)
        self.set("last_scan", time.time() if now is None else now)

    def candidates(self, filters, now=None):
        return self.base.candidates(filters, now, self.scope)

    def mark_sent(self, uid):
        self.base.mark_sent(uid, self.scope)

    def reset_sent(self):
        self.base.reset_sent(self.scope)


DEFAULT_FILTERS = {"theme": "all", "mode": "new", "min_players": 500,
                   "min_rating": 80, "max_age_days": 365, "min_growth": 25}


def matches(game, filters, now):
    if game.get("playing", 0) < filters["min_players"]:
        return False
    if filters["min_rating"] and (game.get("rating") is None or game["rating"] < filters["min_rating"] or game.get("votes", 0) < MIN_RATING_VOTES):
        return False
    themes = selected_themes(filters["theme"])
    haystack = " ".join(str(game.get(k, "")) for k in ("name", "description", "genre", "genre_l1", "genre_l2")).casefold()
    if themes != ["all"] and not any(
        theme in game.get("tags", []) or any(
            re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", haystack)
            for word in THEMES[theme][1]) for theme in themes
    ):
        return False
    if filters["mode"] == "new":
        try:
            created = datetime.fromisoformat(game["created"].replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError):
            return False
        if not 0 <= now - created <= filters["max_age_days"] * 86400:
            return False
    return True


def card(game):
    rating = f'{game["rating"]}%' if game.get("rating") is not None else "нет данных"
    created = html.escape(str(game.get("created", "нет данных"))[:10])
    genre = html.escape(str(game.get("genre_l2") or game.get("genre_l1") or game.get("genre", "не указан")))
    growth = "Рост: пока недостаточно замеров"
    if game.get("growth") is not None:
        growth = f'Онлайн: {game["growth"]:+.0f}% за {game["growth_hours"]:.1f} ч по замерам бота'
    description = re.sub(r"\s+", " ", game.get("description", "")).strip()[:350]
    return (f'<b>{html.escape(game["name"][:160])}</b>\n'
            f'🎮 Онлайн: {game.get("playing", 0):,} · 👍 {rating} ({game.get("votes", 0)} голосов)\n'
            f'🏷 {genre} · Создана: {created}\n'
            f'📈 {growth}\n\n{html.escape(description)}\n\n'
            f'<a href="https://www.roblox.com/games/{int(game["rootPlaceId"])}">▶ Открыть в Roblox</a>')


class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, **params):
        # A timed-out send may already have reached Telegram. Do not retry it
        # blindly and produce duplicate cards. Read requests remain retryable.
        attempts = 1 if method == "sendMessage" else 3
        return request_json(self.base + method, params, timeout=45, attempts=attempts)["result"]

    def send(self, chat, text, keyboard=None):
        params = dict(chat_id=chat, text=text, parse_mode="HTML", link_preview_options={"is_disabled": True})
        if keyboard:
            params["reply_markup"] = {"inline_keyboard": keyboard}
        return self.call("sendMessage", **params)


def button(text, data):
    return {"text": text, "callback_data": data}


class Bot:
    def __init__(self, telegram, store, roblox, interval=3600, owner=None, allow_guests=True):
        self.tg, self.store, self.rb = telegram, store, roblox
        self.interval = interval
        self.owner = int(owner) if owner else store.get("owner")
        self.pair_code = secrets.token_hex(4)
        self.jobs = queue.Queue(maxsize=1)
        self.stop = threading.Event()
        self.busy = False
        self.scan_lock = threading.Lock()
        self.theme_draft = None
        self.allow_guests = allow_guests
        self.guests = {}
        self.guest_threads = {}
        self.workers_running = False
        # Apply the requested new profile to existing installations once, keeping
        # themes, owner, sent history and measured statistics intact. Subsequent
        # restarts must not undo the owner's changes made through commands.
        if store.get("filter_profile") != FILTER_PROFILE:
            saved = dict(DEFAULT_FILTERS, **store.get("filters", {}))
            for key in ("mode", "min_players", "min_rating", "max_age_days"):
                saved[key] = DEFAULT_FILTERS[key]
            store.set("filters", saved)
            store.set("filter_profile", FILTER_PROFILE)
        if owner:
            store.set("owner", self.owner)

    def guest(self, user_id):
        if user_id not in self.guests:
            child = Bot(self.tg, ScopedStore(self.store, user_id), self.rb,
                        self.interval, user_id, allow_guests=False)
            child.stop = self.stop
            self.guests[user_id] = child
        child = self.guests[user_id]
        if self.workers_running and user_id not in self.guest_threads:
            thread = threading.Thread(target=child.worker, daemon=True)
            self.guest_threads[user_id] = thread
            thread.start()
        return child

    def route_guest(self, update, sender, chat, text):
        if not self.allow_guests or sender.get("id") != chat.get("id"):
            return
        bindings = self.store.get("access_bindings", {})
        user_id = sender.get("id")
        if not isinstance(user_id, int) or user_id <= 0:
            return
        username = sender.get("username", "").casefold()
        if user_id not in bindings.values():
            # Match the Telegram-supplied username only once, then pin its numeric
            # ID. Renaming or reassigning the username cannot grant a new account.
            command = text.split(maxsplit=1)[0].split("@")[0] if text else ""
            if username not in INVITED_USERNAMES or username in bindings or command != "/start":
                return
            bindings[username] = user_id
            self.store.set("access_bindings", bindings)
        self.guest(user_id).handle(update)

    def filters(self):
        return dict(DEFAULT_FILTERS, **self.store.get("filters", {}))

    def menu(self, chat):
        f = self.filters()
        mode = {"new": "Новинки", "growth": "Быстро растут", "mixed": "Подборка"}[f["mode"]]
        enabled = self.store.get("enabled", True)
        self.tg.send(chat, f'<b>Roblox Scout</b>\nТемы: {theme_label(f["theme"])}\n'
                     f'Режим: {mode}\nОт {f["min_players"]} игроков, рейтинг от {f["min_rating"]}%\n'
                     f'Новинки: до {f["max_age_days"]} дней; минимум {MIN_RATING_VOTES} голосов при фильтре рейтинга.\n'
                     f'Автопоиск: {"включён" if enabled else "пауза"}, каждые {self.interval // 60} мин.\n'
                     'Новинки — по дате создания проекта, подборка — все подходящие игры.\n'
                     'Настройки: /help', [
                         [button("🔎 Найти варианты", "find"), button("🎯 Тематика", "themes")],
                         [button("🆕 Новинки", "mode:new"), button("📈 Растут", "mode:growth")],
                         [button("🎲 Подборка", "mode:mixed"), button("⏸ Пауза" if enabled else "▶ Включить", "toggle")],
                     ])

    def themes_menu(self, chat, message_id=None):
        chosen = self.theme_draft
        if chosen is None:
            chosen = selected_themes(self.filters()["theme"])
            self.theme_draft = chosen.copy()
        keys = list(THEMES)
        keyboard = [[button(("✅ " if key in chosen else "⬜ ") + THEMES[key][0], "theme:" + key)
                     for key in keys[i:i+2]] for i in range(0, len(keys), 2)]
        keyboard.append([button("✔ Применить", "themes:apply"), button("Отмена", "themes:cancel")])
        text = ("<b>Выбери одну или несколько тематик</b>\n"
                "Подойдут игры хотя бы из одной выбранной темы. «Все темы» снимает отдельные отметки.\n"
                "Выбрано: " + (theme_label(chosen) if chosen else "ничего") + "\nНажми «Применить».")
        if message_id is not None:
            self.tg.call("editMessageText", chat_id=chat, message_id=message_id, text=text,
                         parse_mode="HTML", reply_markup={"inline_keyboard": keyboard})
        else:
            self.tg.send(chat, text, keyboard)

    def enqueue(self, chat):
        with self.scan_lock:
            if not self.jobs.empty():
                self.tg.send(chat, "Поиск уже запланирован. Применю последние настройки.")
                return
            self.jobs.put_nowait(chat)
        self.tg.send(chat, "Ищу в подборках Roblox и по тематике. Обычно это занимает до минуты.")

    def scan(self, chat, manual=False):
        filters = self.filters()
        # Reuse fresh unsent results on manual retry, especially after a Telegram
        # delivery failure. Automatic scans still refresh public statistics.
        cached = self.store.candidates(filters) if manual else []
        warnings = []
        if not cached:
            games, warnings = self.rb.discover(filters["theme"])
            self.store.record(games)
        if self.stop.is_set() or filters != self.filters():
            return
        candidates = self.store.candidates(filters)[:5 if manual else 3]
        if warnings:
            LOG.warning("Часть источников недоступна (%s): %s", len(warnings), "; ".join(sorted(set(warnings))))
        if not manual and not self.store.get("enabled", True):
            return
        if candidates:
            suffix = " Часть источников временно недоступна." if warnings else ""
            self.tg.send(chat, f'Нашёл {len(candidates)} новых для тебя вариантов.{suffix}')
            for game in candidates:
                if self.stop.is_set() or filters != self.filters() or (not manual and not self.store.get("enabled", True)):
                    break
                self.tg.send(chat, card(game))
                self.store.mark_sent(game["id"])
                self.stop.wait(0.6)
        elif manual:
            self.tg.send(chat, "Новых подходящих вариантов пока нет. Можно сменить тему/режим или снизить фильтры. "
                         "Для режима роста нужны замеры с интервалом хотя бы 30 минут. "
                         "Уже отправленные игры исключены; /reset сбросит список." +
                         (" Часть источников недоступна." if warnings else ""))
        self.store.set("last_error", None)

    def worker(self):
        due = time.monotonic() + 10
        while not self.stop.is_set():
            try:
                chat = self.jobs.get(timeout=1)
                manual = True
            except queue.Empty:
                if not self.owner or not self.store.get("enabled", True) or time.monotonic() < due:
                    continue
                chat, manual = self.owner, False
            with self.scan_lock:
                self.busy = True
            try:
                self.scan(chat, manual)
            except ApiError as error:
                self.store.set("last_error", str(error))
                LOG.warning("Поиск не завершён: %s", error)
                if manual:
                    try:
                        if error.service == "api.telegram.org":
                            text = "Не удалось отправить подборку через Telegram. Игры могли быть найдены, но доставка прервалась. Попробуй /find; подробности в /status."
                        else:
                            text = "Поиск Roblox временно недоступен. Попробуй позже; подробности в /status."
                        self.tg.send(chat, text)
                    except ApiError:
                        pass
            except Exception as error:
                # Do not log exception text/tracebacks containing HTTP URLs or credentials.
                LOG.error("Ошибка поиска: %s", type(error).__name__)
                self.store.set("last_error", type(error).__name__)
            finally:
                with self.scan_lock:
                    self.busy = False
                due = time.monotonic() + self.interval

    def handle(self, update):
        callback = update.get("callback_query")
        msg = callback.get("message", {}) if callback else update.get("message", {})
        sender = callback.get("from", {}) if callback else msg.get("from", {})
        chat = msg.get("chat", {})
        if chat.get("type") != "private":
            return
        text = msg.get("text", "").strip()
        if self.owner is None:
            if secrets.compare_digest(text, f"/pair {self.pair_code}"):
                self.owner = sender["id"]
                self.store.set("owner", self.owner)
                self.pair_code = secrets.token_hex(4)
                self.tg.send(chat["id"], "Готово, бот привязан к тебе. Автопоиск включён.")
                self.menu(chat["id"])
                self.enqueue(chat["id"])
            elif text.startswith("/start"):
                self.tg.send(chat["id"], "Отправь /pair и код из консоли запуска, чтобы привязать личного бота.")
            return
        if sender.get("id") != self.owner or chat.get("id") != self.owner:
            self.route_guest(update, sender, chat, text)
            return
        if callback:
            self.tg.call("answerCallbackQuery", callback_query_id=callback["id"])
            action = callback.get("data", "")
        else:
            pieces = text.split(maxsplit=1)
            action = pieces[0].split("@")[0].lstrip("/") if pieces else ""
        chat_id = chat["id"]
        f = self.filters()
        if action in ("start", "menu"):
            self.menu(chat_id)
        elif action == "find":
            self.enqueue(chat_id)
        elif action in ("themes", "theme"):
            self.theme_draft = selected_themes(f["theme"])
            self.themes_menu(chat_id)
        elif action.startswith("theme:") and action[6:] in THEMES:
            chosen = set(self.theme_draft if self.theme_draft is not None else selected_themes(f["theme"]))
            key = action[6:]
            if key == "all":
                if chosen == {"all"}:
                    return
                chosen = {"all"}
            else:
                chosen.discard("all")
                if key in chosen:
                    chosen.remove(key)
                else:
                    chosen.add(key)
            self.theme_draft = [key for key in THEMES if key in chosen]
            self.themes_menu(chat_id, msg.get("message_id"))
        elif action == "themes:apply":
            if not self.theme_draft:
                self.tg.send(chat_id, "Сначала отметь хотя бы одну тему или «Все темы».")
                return
            f["theme"] = self.theme_draft.copy()
            self.store.set("filters", f)
            self.theme_draft = None
            self.menu(chat_id)
            self.enqueue(chat_id)
        elif action == "themes:cancel":
            self.theme_draft = None
            self.menu(chat_id)
        elif action.startswith("mode:") and action[5:] in ("new", "growth", "mixed"):
            f["mode"] = action[5:]
            self.store.set("filters", f)
            self.menu(chat_id)
            self.enqueue(chat_id)
        elif action in ("toggle", "pause", "resume"):
            enabled = not self.store.get("enabled", True) if action == "toggle" else action == "resume"
            self.store.set("enabled", enabled)
            self.menu(chat_id)
            if enabled:
                self.enqueue(chat_id)
        elif action in ("players", "rating", "age", "growth"):
            spec = {"players": ("min_players", 0, 10000000), "rating": ("min_rating", 0, 100),
                    "age": ("max_age_days", 1, 3650), "growth": ("min_growth", 1, 100000)}[action]
            try:
                number = int(text.split()[1])
                if not spec[1] <= number <= spec[2]:
                    raise ValueError
                f[spec[0]] = number
                self.store.set("filters", f)
                self.menu(chat_id)
            except (ValueError, IndexError):
                self.tg.send(chat_id, f'Формат: /{action} число от {spec[1]} до {spec[2]}')
        elif action == "reset":
            self.store.reset_sent()
            self.tg.send(chat_id, "История отправленных игр очищена. /find — новая подборка.")
        elif action == "status":
            last = self.store.get("last_scan")
            date = datetime.fromtimestamp(last, timezone.utc).strftime("%d.%m %H:%M UTC") if last else "ещё не было"
            error = self.store.get("last_error") or "нет"
            self.tg.send(chat_id, f'Версия: {BUILD}\nПоследний сбор: {date}\nПоиск: {"идёт" if self.busy else "ожидание"}\nОшибка: {html.escape(error)}')
        else:
            self.tg.send(chat_id, '<b>Команды</b>\n/find — найти новые варианты\n/themes — тематика\n/menu — режим и автопоиск\n'
                         '/players 500 — минимальный онлайн\n/rating 80 — минимальный % лайков (0 = без фильтра)\n'
                         '/age 365 — возраст проекта в днях для режима «Новинки»\n/growth 25 — минимальный рост в %\n'
                         '/pause — отключить рассылку\n/resume — включить\n/status — состояние\n/reset — повторно разрешить ранее отправленные игры')

    def run(self):
        me = self.tg.call("getMe")
        if self.tg.call("getWebhookInfo").get("url"):
            raise SystemExit("У бота активен webhook. Используй отдельного бота или отключи webhook перед запуском.")
        print(f'Бот: @{me["username"]}; build={BUILD}', flush=True)
        if not self.owner:
            print(f'Открой бота в Telegram и отправь: /pair {self.pair_code}', flush=True)
        else:
            print("Личный бот привязан. /menu — настройки в Telegram.", flush=True)
        thread = threading.Thread(target=self.worker, daemon=True)
        self.workers_running = True
        thread.start()
        for user_id in set(self.store.get("access_bindings", {}).values()):
            self.guest(user_id)
        offset = self.store.get("offset", 0)
        try:
            while not self.stop.is_set():
                try:
                    updates = self.tg.call("getUpdates", offset=offset, timeout=25, allowed_updates=["message", "callback_query"])
                    for update in updates:
                        try:
                            self.handle(update)
                        except ApiError as error:
                            LOG.warning("Telegram: %s", error)
                        except Exception as error:
                            LOG.error("Некорректное обновление Telegram: %s", type(error).__name__)
                        offset = update["update_id"] + 1
                        self.store.set("offset", offset)
                except ApiError as error:
                    if error.status in (401, 409):
                        raise SystemExit("Проверь токен и убедись, что запущен только один экземпляр бота.") from None
                    LOG.warning("Telegram временно недоступен: %s", error)
                    self.stop.wait(max(5, min(error.retry_after, 60)))
        finally:
            self.stop.set()
            thread.join(timeout=3)
            for guest_thread in self.guest_threads.values():
                guest_thread.join(timeout=1)


def load_env():
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Test live Roblox discovery without Telegram")
    parser.add_argument("--theme", choices=THEMES, nargs="+", default=["horror"])
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_env()
    if args.check:
        games, warnings = Roblox().discover(args.theme)
        filters = dict(DEFAULT_FILTERS, theme=args.theme)
        matched = [g for g in games if matches(g, filters, time.time())]
        print(json.dumps({"games": len(games), "matches": len(matched), "warnings": warnings,
                          "examples": [{"name": g["name"], "players": g.get("playing"),
                                        "created": g.get("created"), "rating": g.get("rating"), "votes": g.get("votes"),
                                        "url": f'https://www.roblox.com/games/{g["rootPlaceId"]}'} for g in matched[:3]]}, ensure_ascii=False, indent=2))
        return
    # Bothost provides the token from its standard Bot Token field as BOT_TOKEN.
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("BOT_TOKEN", "")
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Заполни TELEGRAM_BOT_TOKEN в файле .env (образец: .env.example).")
    try:
        interval = max(15, int(os.environ.get("SCAN_MINUTES", "60"))) * 60
        owner_text = os.environ.get("TELEGRAM_OWNER_ID", "").strip()
        owner = int(owner_text) if owner_text else None
        if owner is not None and owner <= 0:
            raise ValueError
    except ValueError:
        raise SystemExit("Проверь SCAN_MINUTES и TELEGRAM_OWNER_ID в .env.") from None
    data_dir = Path(os.environ.get("DATA_DIR", str(ROOT / "data")))
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        bot = Bot(Telegram(token), Store(data_dir / "scout.db"), Roblox(), interval, owner)
        def terminate(signum, frame):
            bot.stop.set()
        signal.signal(signal.SIGTERM, terminate)
        bot.run()
    except KeyboardInterrupt:
        print("Бот остановлен.")
    except ApiError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
