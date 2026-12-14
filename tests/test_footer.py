"""The footer every Telegram text ends with (DESIGN §8): one function adds it, once, on every send path."""
import json
import socket
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from kandu import footer, notify, telegram_bot
from kandu.notify import Message, Telegram

WINTER = datetime(2026, 12, 10, 15, 35, tzinfo=timezone.utc)
SUMMER = datetime(2026, 7, 10, 15, 35, tzinfo=timezone.utc)


class FooterTest(unittest.TestCase):
    def test_the_two_lines_name_the_sender_its_source_the_real_host_and_the_zone(self):
        said = footer.with_footer("🔴 Stuck", "failure", "kandu/notify.py", now=WINTER, zone="Europe/Berlin")
        self.assertEqual(said.splitlines(), ["🔴 Stuck", footer.RULE, "⏱ Kandu · failure · kandu/notify.py",
                                             f"💻 {socket.gethostname()} · 2026-12-10 16:35 CET"])

    def test_summer_time_says_so(self):
        said = footer.footer("x", "y", "box", now=SUMMER, zone="Europe/Berlin")
        self.assertTrue(said.endswith("💻 box · 2026-07-10 17:35 CEST"))

    def test_without_a_zone_it_is_the_machines_own(self):
        local = WINTER.astimezone().strftime("%Y-%m-%d %H:%M %Z").strip()
        self.assertTrue(footer.footer("x", "y", "box", now=WINTER).endswith(f"· {local}"))
        self.assertTrue(footer.footer("x", "y", "box", now=WINTER, zone="Nowhere/City").endswith(f"· {local}"))

    def test_an_edited_or_resent_text_keeps_exactly_one_footer(self):
        once = footer.with_footer("Line one\nLine two", "a", "s", "box", WINTER)
        again = footer.with_footer(once, "b", "s", "box", SUMMER)
        self.assertEqual(again.count(footer.RULE), 1)
        self.assertEqual(footer.body(again), "Line one\nLine two")
        self.assertIn("⏱ Kandu · b · s", again)

    def test_a_rule_inside_the_body_is_not_taken_for_the_footer(self):
        text = f"before\n{footer.RULE}\nnot a footer"
        self.assertEqual(footer.body(text), text)

    def test_a_long_text_is_cut_to_telegrams_limit_and_keeps_its_footer(self):
        for letter in ("a", "😀", "س"):
            said = footer.with_footer(letter * 5000, "s", "w", "box", WINTER)
            self.assertLessEqual(len(said.encode("utf-16-le")) // 2, footer.TELEGRAM_LIMIT, letter)
            self.assertTrue(said.endswith(footer.footer("s", "w", "box", WINTER)), letter)
            self.assertIn("…\n" + footer.RULE, said, letter)

    def test_the_source_is_the_systemd_unit_when_there_is_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            cgroup = Path(tmp) / "cgroup"
            cgroup.write_text("0::/user.slice/user-1000.slice/user@1000.service/app.slice/kandu-dashboard.service\n")
            self.assertEqual(footer.source("kandu/x.py", cgroup), "kandu-dashboard.service")
            cgroup.write_text("0::/user.slice/user-1000.slice/session-3.scope\n")
            self.assertEqual(footer.source("kandu/x.py", cgroup), "kandu/x.py")
            self.assertEqual(footer.source("kandu/x.py", Path(tmp) / "none"), "kandu/x.py")


class SendPathsTest(unittest.TestCase):
    """Every way Kandu puts a text in the chat ends it with the footer."""

    def test_a_notification_ends_with_the_footer_of_its_kind(self):
        said = notify._render(Message("usage_limit", "queen_limit", "sleep:queen_limit:2026-12-14",
                                      values={"since": "2026-12-14 09:00"}), "en", machine="box", now=WINTER,
                              zone="Europe/Berlin")
        lines = said.splitlines()
        self.assertEqual(lines[0][0], "🔴")
        self.assertEqual(lines[-3:], [footer.RULE, f"⏱ Kandu · usage_limit · {footer.source(notify.SOURCE)}",
                                      "💻 box · 2026-12-10 16:35 CET"])

    def test_each_usage_limit_keeps_its_own_key_and_carries_the_footer(self):
        week = notify.message_for({"type": "supervisor_slept", "ts": "2026-12-14T09:00:00+01:00",
                                   "reason": "weekly usage at 91%, limit 90%, resets 2026-12-18T20:00+01:00"})
        session = notify.message_for({"type": "supervisor_slept", "ts": "2026-12-14T09:00:00+01:00",
                                      "reason": "5-hour usage at 95%, limit 90%, resets 2026-12-14T12:00+01:00"})
        queen = notify.message_for({"type": "supervisor_slept", "ts": "2026-12-14T09:00:00+01:00",
                                    "reason": "the queen reached her daily token limit"})
        self.assertEqual([week.key, session.key, queen.key],
                         ["sleep:limit:week", "sleep:limit:session", "sleep:queen_limit:2026-12-14"])
        for message in (week, session, queen):
            said = notify._render(message, "fa", machine="box", now=WINTER)
            self.assertEqual(said.count(footer.RULE), 1)
            self.assertTrue(said.splitlines()[-2].startswith("⏱ Kandu · usage_limit · "))
            self.assertNotIn("⚪", said)

    def test_the_adapter_adds_a_footer_to_a_text_without_one_and_keeps_one_that_has_it(self):
        reply = mock.MagicMock()
        reply.__enter__.return_value.read.return_value = json.dumps({"ok": True})
        opener = mock.Mock(return_value=reply)
        with mock.patch.dict("os.environ", {"TOKEN": "t", "CHAT": "1"}), \
                mock.patch("kandu.notify.urllib.request.urlopen", opener):
            Telegram("TOKEN", "CHAT", "box").send("plain")
            Telegram("TOKEN", "CHAT", "box").send(footer.with_footer("made", "failure", "w", "box", WINTER))
        sent = [dict(p.split("=", 1) for p in call.args[0].data.decode().split("&")) for call in opener.call_args_list]
        texts = [notify.urllib.parse.unquote_plus(fields["text"]) for fields in sent]
        self.assertTrue(texts[0].startswith("plain\n" + footer.RULE + "\n⏱ Kandu · notify · "))
        self.assertEqual(texts[1].count(footer.RULE), 1)
        self.assertIn("⏱ Kandu · failure · w", texts[1])

    def test_the_bot_sends_and_edits_through_say_and_refuses_a_text_without_a_footer(self):
        with mock.patch.object(telegram_bot.urllib.request, "urlopen") as opener:
            with self.assertRaises(telegram_bot.TelegramError):
                telegram_bot.call("t", "sendMessage", {"chat_id": "1", "text": "no footer"})
            with self.assertRaises(telegram_bot.TelegramError):
                telegram_bot.call("t", "editMessageText", {"chat_id": "1", "message_id": 2, "text": "no footer"})
            opener.assert_not_called()
        with mock.patch.object(telegram_bot, "call") as call:
            first = footer.with_footer("old", "a", "w", "box", WINTER)
            telegram_bot.say("t", "1", first, "telegram_pressed", "box", method="editMessageText", message_id=2)
        method, params = call.call_args.args[1], call.call_args.args[2]
        self.assertEqual((method, params["message_id"]), ("editMessageText", 2))
        self.assertEqual(params["text"].count(footer.RULE), 1)
        self.assertIn("⏱ Kandu · telegram_pressed · ", params["text"])


if __name__ == "__main__":
    unittest.main()
