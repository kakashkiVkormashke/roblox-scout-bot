import io
import json
from pathlib import Path
import tempfile
import os
import socket
import urllib.error
import time
import unittest
from unittest.mock import patch

from bot import ApiError, Bot, DEFAULT_FILTERS, Store, Telegram, card, extract_games, matches, request_json
from bot import main, Roblox, selected_themes


NOW = 1_800_000_000


def game(uid=1, **fields):
    result = dict(id=uid, rootPlaceId=uid * 10, name="Forest horror", description="Play together",
                  playing=1200, rating=85, votes=100, created="2027-01-01T00:00:00Z", tags=["horror"])
    result.update(fields)
    return result


def filters(**values):
    return dict(DEFAULT_FILTERS, mode="mixed", **values)


class FakeTelegram:
    def __init__(self):
        self.messages = []

    def send(self, chat, text, keyboard=None):
        self.messages.append((chat, text, keyboard))

    def call(self, method, **params):
        return True


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "scout.db"
        self.store = Store(self.path)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_sent_and_settings_survive_reopen(self):
        self.store.record([game()], NOW)
        self.store.set("filters", filters(theme="horror"))
        self.store.mark_sent(1)
        self.store.db.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.get("filters")["theme"], "horror")
        self.assertEqual(self.store.candidates(filters(), NOW), [])
        self.store.reset_sent()
        self.assertEqual(len(self.store.candidates(filters(), NOW)), 1)

    def test_growth_requires_history_then_uses_measured_interval(self):
        growth = dict(filters(min_players=100), mode="growth")
        self.store.record([game(playing=100)], NOW - 3600)
        self.assertEqual(self.store.candidates(growth, NOW - 3600), [])
        self.store.record([game(playing=160)], NOW)
        row = self.store.candidates(growth, NOW)[0]
        self.assertEqual(row["growth"], 60)
        self.assertEqual(row["growth_hours"], 1)

    def test_stale_data_and_zero_baseline_do_not_make_growth(self):
        self.store.record([game(playing=0)], NOW - 3600)
        self.store.record([game(playing=200)], NOW)
        self.assertEqual(self.store.candidates(dict(filters(), mode="growth"), NOW), [])
        self.assertEqual(self.store.candidates(filters(), NOW + 7201), [])


class FilterTests(unittest.TestCase):
    def test_new_mode_excludes_old_and_future_projects(self):
        from datetime import datetime, timezone
        f = dict(filters(), mode="new", max_age_days=30)
        for days, expected in [(10, True), (31, False), (-1, False)]:
            created = datetime.fromtimestamp(NOW - days * 86400, timezone.utc).isoformat()
            self.assertEqual(matches(game(created=created), f, NOW), expected)

    def test_popular_new_profile_enforces_year_online_rating_and_votes(self):
        from datetime import datetime, timezone
        def date(days):
            return datetime.fromtimestamp(NOW - days * 86400, timezone.utc).isoformat()
        good = game(playing=500, rating=80, votes=50, created=date(365))
        self.assertTrue(matches(good, DEFAULT_FILTERS, NOW))
        for field in [dict(created=date(366)), dict(playing=499), dict(rating=79.9), dict(votes=49)]:
            self.assertFalse(matches(dict(good, **field), DEFAULT_FILTERS, NOW))

    def test_low_votes_unknown_rating_and_low_online(self):
        for fields in [dict(votes=49), dict(rating=None), dict(rating=79), dict(playing=499)]:
            self.assertFalse(matches(game(**fields), filters(), NOW))
        self.assertTrue(matches(game(rating=None, votes=0), filters(min_rating=0), NOW))

    def test_theme_matches_whole_words_or_search_tags(self):
        self.assertTrue(matches(game(name="Scary forest", tags=[]), filters(theme="horror"), NOW))
        self.assertFalse(matches(game(name="Horrormania", description="", tags=[]), filters(theme="horror"), NOW))
        self.assertTrue(matches(game(name="Unrelated title"), filters(theme="horror"), NOW))

    def test_multiple_themes_accept_any_selected_theme(self):
        f = filters(theme=["horror", "racing"])
        self.assertTrue(matches(game(name="Driving club", tags=[]), f, NOW))
        self.assertTrue(matches(game(), f, NOW))
        self.assertFalse(matches(game(name="Anime fighters", description="", tags=["anime"]), f, NOW))
        self.assertEqual(selected_themes("horror"), ["horror"])
        self.assertEqual(selected_themes(["racing", "all"]), ["all"])

    def test_multiple_searches_merge_same_universe_once(self):
        rb = Roblox()
        def get(host, path, **params):
            if path == "/v1/games":
                return {"data": [game()]}
            if "search" in path:
                return {"items": [{"universeId": 1, "totalUpVotes": 90, "totalDownVotes": 10}]}
            return {"items": [{"universeId": 1}]}
        with patch.object(rb, "get", side_effect=get) as fetch:
            rows, warnings = rb.discover(["horror", "racing"])
        queries = [c.kwargs["searchQuery"] for c in fetch.call_args_list if "searchQuery" in c.kwargs]
        self.assertEqual(queries, ["horror", "racing"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tags"], ["horror", "racing"])

    def test_skip_advertisements_and_non_game_search_results(self):
        data = {"rows": [{"isSponsored": True, "universeId": 1},
                         {"contentGroupType": "User", "items": [{"universeId": 2}]},
                         {"contentGroupType": "Games", "items": [{"universeId": 3}]}]}
        self.assertEqual(list(extract_games(data)), [3])

    def test_card_cannot_inject_telegram_html(self):
        text = card(game(name="<b>oops</b>", description="a & b"))
        self.assertIn("&lt;b&gt;oops&lt;/b&gt;", text)
        self.assertIn("a &amp; b", text)
        self.assertIn("/games/10", text)


class BotTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.tg = FakeTelegram()
        self.rb = unittest.mock.Mock()
        self.rb.discover.return_value = ([game()], [])
        self.bot = Bot(self.tg, self.store, self.rb, owner=42)
        self.store.set("filters", filters())

    def tearDown(self):
        self.store.db.close()

    def message(self, text, sender=42, kind="private"):
        return {"message": {"from": {"id": sender}, "chat": {"id": sender, "type": kind}, "text": text}}

    def test_existing_profile_is_upgraded_once_without_losing_themes_or_history(self):
        self.store.set("filter_profile", None)
        self.store.set("filters", filters(theme=["horror", "survival"], min_players=100, max_age_days=90))
        self.store.mark_sent(7)
        upgraded = Bot(self.tg, self.store, self.rb, owner=42)
        saved = upgraded.filters()
        self.assertEqual(saved["theme"], ["horror", "survival"])
        self.assertEqual((saved["mode"], saved["max_age_days"], saved["min_players"], saved["min_rating"]),
                         ("new", 365, 500, 80))
        self.assertEqual(self.store.db.execute("SELECT id FROM sent").fetchone()[0], 7)
        self.store.set("filters", dict(saved, min_players=750))
        restarted = Bot(self.tg, self.store, self.rb, owner=42)
        self.assertEqual(restarted.filters()["min_players"], 750)

    def invited_message(self, user_id=84, username="bertabernes", text="/start"):
        update = self.message(text, user_id)
        update["message"]["from"]["username"] = username
        return update

    def test_invite_pins_id_survives_rename_and_rejects_reassigned_username(self):
        self.bot.handle(self.invited_message())
        self.assertIn(84, self.bot.guests)
        self.assertEqual(self.store.get("access_bindings"), {"bertabernes": 84})
        self.tg.messages.clear()
        self.bot.handle(self.invited_message(99))
        self.assertEqual(self.tg.messages, [])
        self.bot.handle(self.invited_message(84, "new_username", "/pause"))
        self.assertFalse(self.bot.guests[84].store.get("enabled"))
        restored = Bot(self.tg, self.store, self.rb, owner=42)
        restored.handle(self.invited_message(84, "new_username", "/menu"))
        self.assertIn(84, restored.guests)
        self.assertFalse(restored.guests[84].store.get("enabled"))

    def test_invited_preferences_pause_and_history_are_isolated(self):
        self.bot.handle(self.invited_message())
        guest = self.bot.guests[84]
        guest.store.set("filters", filters(theme=["anime", "racing"]))
        self.assertEqual(self.bot.filters()["theme"], "all")
        self.bot.handle(self.invited_message(text="/pause"))
        self.assertTrue(self.store.get("enabled", True))
        self.store.record([game()])
        self.store.mark_sent(1)
        self.assertEqual(len(guest.store.candidates(filters())), 1)
        guest.store.mark_sent(1)
        self.assertEqual(guest.store.candidates(filters()), [])
        guest.store.reset_sent()
        self.assertEqual(self.store.candidates(filters()), [])
        self.assertEqual(len(guest.store.candidates(filters())), 1)
        guest.store.record([game()])
        self.assertIsNotNone(guest.store.get("last_scan"))

    def test_invite_is_only_accepted_from_private_start(self):
        self.bot.handle(self.invited_message(text="/find"))
        self.assertEqual(self.bot.guests, {})
        update = self.invited_message()
        update["message"]["chat"]["type"] = "group"
        self.bot.handle(update)
        self.assertEqual(self.bot.guests, {})

    def test_only_owner_in_private_chat_can_change_settings(self):
        self.bot.handle(self.message("/pause", sender=99))
        self.bot.handle(self.message("/pause", kind="group"))
        self.assertTrue(self.store.get("enabled", True))
        self.assertEqual(self.tg.messages, [])
        self.bot.handle(self.message("/pause"))
        self.assertFalse(self.store.get("enabled"))

    def test_pairing_requires_exact_secret(self):
        self.bot.owner = None
        self.bot.handle(self.message("/pair incorrect", sender=99))
        self.assertIsNone(self.bot.owner)
        self.bot.handle(self.message("/pair " + self.bot.pair_code))
        self.assertEqual(self.bot.owner, 42)
        self.assertEqual(self.store.get("owner"), 42)

    def test_successful_delivery_is_not_repeated(self):
        with patch.object(self.bot.stop, "wait"):
            self.bot.scan(42, manual=True)
            self.bot.scan(42, manual=True)
        cards = [text for _, text, _ in self.tg.messages if "Открыть в Roblox" in text]
        self.assertEqual(len(cards), 1)

    def test_failed_delivery_does_not_mark_game_sent(self):
        def send(chat, text, keyboard=None):
            if "Открыть в Roblox" in text:
                raise ApiError("telegram", 429)
        self.tg.send = send
        with self.assertRaises(ApiError):
            self.bot.scan(42, manual=True)
        self.assertEqual(len(self.store.candidates(filters())), 1)

    def test_changed_theme_discards_old_scan_and_queues_latest_settings(self):
        def discover(theme):
            self.bot.busy = True
            update = {"callback_query": {"id": "cb", "from": {"id": 42}, "data": "theme:anime",
                       "message": {"chat": {"id": 42, "type": "private"}}}}
            self.bot.handle(update)
            update["callback_query"]["data"] = "themes:apply"
            self.bot.handle(update)
            return [game()], []
        self.rb.discover.side_effect = discover
        self.bot.scan(42, manual=True)
        self.assertEqual(self.bot.jobs.get_nowait(), 42)
        self.assertEqual(self.bot.filters()["theme"], ["anime"])
        self.assertFalse(any("Открыть в Roblox" in text for _, text, _ in self.tg.messages))

    def test_pause_blocks_auto_but_not_manual_search(self):
        self.store.set("enabled", False)
        self.bot.scan(42)
        self.assertEqual(self.tg.messages, [])
        with patch.object(self.bot.stop, "wait"):
            self.bot.scan(42, manual=True)
        self.assertTrue(any("Открыть в Roblox" in text for _, text, _ in self.tg.messages))

    def test_queue_is_bounded_when_buttons_are_pressed_repeatedly(self):
        for _ in range(10):
            self.bot.enqueue(42)
        self.assertEqual(self.bot.jobs.qsize(), 1)

    def callback(self, action):
        self.bot.handle({"callback_query": {"id": "cb", "from": {"id": 42}, "data": action,
                        "message": {"message_id": 9, "chat": {"id": 42, "type": "private"}}}})

    def test_multiple_choices_only_apply_when_confirmed_and_persist(self):
        self.callback("themes")
        self.callback("theme:horror")
        self.callback("theme:survival")
        self.assertEqual(self.bot.filters()["theme"], "all")
        self.assertTrue(self.bot.jobs.empty())
        self.callback("themes:apply")
        self.assertEqual(self.bot.filters()["theme"], ["horror", "survival"])
        restored = Bot(self.tg, self.store, self.rb, owner=42)
        self.assertEqual(restored.filters()["theme"], ["horror", "survival"])

    def test_cancel_and_all_selection(self):
        self.callback("themes")
        self.callback("theme:horror")
        self.callback("theme:anime")
        self.callback("theme:all")
        self.assertEqual(self.bot.theme_draft, ["all"])
        self.callback("theme:horror")
        self.callback("themes:cancel")
        self.assertEqual(self.bot.filters()["theme"], "all")

    def test_empty_selection_cannot_be_applied(self):
        self.callback("themes")
        self.callback("theme:horror")
        self.callback("theme:horror")
        self.callback("themes:apply")
        self.assertEqual(self.bot.filters()["theme"], "all")
        self.assertTrue(self.bot.jobs.empty())

    def test_delivery_retry_reuses_fresh_unsent_results(self):
        self.store.record([game()])
        with patch.object(self.bot.stop, "wait"):
            self.bot.scan(42, manual=True)
        self.rb.discover.assert_not_called()
        self.assertEqual(self.store.candidates(filters()), [])


class NetworkTests(unittest.TestCase):
    def test_dns_reason_is_preserved_without_leaking_url(self):
        error = urllib.error.URLError(socket.gaierror(-2, "secret URL"))
        with patch("urllib.request.urlopen", side_effect=error), patch("time.sleep"):
            with self.assertRaises(ApiError) as caught:
                request_json("https://api.telegram.org/bot123:SECRET/getMe")
        self.assertIn("DNS", str(caught.exception))
        self.assertNotIn("SECRET", str(caught.exception))
        self.assertNotIn("secret URL", str(caught.exception))

    def test_bothost_token_fallback_and_explicit_priority(self):
        for explicit, expected in [("", "123:HOST_TEST"), ("456:EXPLICIT_TEST", "456:EXPLICIT_TEST")]:
            with tempfile.TemporaryDirectory() as folder, \
                 patch.dict(os.environ, {"BOT_TOKEN": "123:HOST_TEST", "TELEGRAM_BOT_TOKEN": explicit,
                                         "DATA_DIR": folder}, clear=True), \
                 patch("sys.argv", ["bot.py"]), patch("bot.load_env"), \
                 patch("bot.signal.signal"), patch("bot.Store"), \
                 patch("bot.Telegram") as telegram, patch("bot.Bot") as runner:
                main()
                telegram.assert_called_once_with(expected)
                runner.return_value.run.assert_called_once()

    def test_api_error_does_not_expose_token_in_url(self):
        with patch("urllib.request.urlopen", side_effect=OSError("secret token")), patch("time.sleep"):
            with self.assertRaises(ApiError) as error:
                request_json("https://api.telegram.org/bot123:SECRET/getMe")
        self.assertNotIn("SECRET", str(error.exception))

    def test_send_is_not_retried_after_ambiguous_network_failure(self):
        with patch("urllib.request.urlopen", side_effect=OSError("timeout")) as call:
            with self.assertRaises(ApiError):
                Telegram("123:SECRET").send(42, "hello")
        self.assertEqual(call.call_count, 1)


if __name__ == "__main__":
    unittest.main()
