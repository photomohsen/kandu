"""Telegram messages and the sessions opened from the dashboard speak in the install's theme, in the user's language
(DESIGN §7): Hive reads as before, and another theme's words replace the roles' and things' names."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from kandu import notify, telegram_bot
from kandu.config import NOTIFY_EVENTS, AgentMemory
from kandu.flights import Flights
from kandu.notify import Message
from kandu.state import StateStore
from tests.test_kanduban import FakeMachines
from tests.test_theme import own_theme

SITE = {"en": {"queen": "foreman", "queen_her": "his", "free_flight": "walk-through", "free_flights": "walk-throughs",
               "worker": "crew member", "didban": "Site office", "zanbourdar": "Architect",
               "kanduban": "Site manager"},
        "fa": {"queen": "سرکارگر", "free_flight": "بازدید", "free_flights": "بازدیدها", "worker": "کارگر ساختمانی",
               "didban": "دفتر کارگاه", "zanbourdar": "معمار", "kanduban": "مدیر کارگاه"}}
STUCK = {"en": "🔴 Stuck: Kandu cannot go on without you\n", "fa": "🔴 گیر کرده: کندو بدون تو جلو نمی‌رود\n"}


class Adapter:
    def __init__(self):
        self.sent = []

    def send(self, text, buttons=None):
        self.sent.append((text, buttons))


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.local = self.root / "local"
        own_theme(self.local, vocabulary=SITE)


class TelegramMessageTest(Base):
    def notifier(self, theme, language):
        telegram = SimpleNamespace(bot_token_env="TOKEN", chat_id_env="CHAT", buttons=True)
        settings = SimpleNamespace(
            notify=SimpleNamespace(adapter="telegram", telegram=telegram, events=list(NOTIFY_EVENTS), language=language),
            language="en", supervisor=SimpleNamespace(queen=True), dashboard=SimpleNamespace(theme=theme))
        store = StateStore(self.root / f"state-{theme}-{language}")
        notifier = notify.notifier_for(settings, store, self.local)
        notifier.adapter = Adapter()
        return notifier, store

    def said(self, theme, language, message):
        notifier, _ = self.notifier(theme, language)
        notifier.tell(message)
        return notifier.adapter.sent[0][0].split("\n" + notify.RULE)[0]  # the footer is the same in every theme

    def test_with_hive_a_message_reads_as_before_in_english_and_persian(self):
        trouble = Message("failure", "queen_trouble")
        self.assertEqual(self.said("hive", "en", trouble),
                         STUCK["en"] + "The queen could not finish her look. The details are on the dashboard.")
        self.assertEqual(self.said("hive", "fa", trouble),
                         STUCK["fa"] + "ملکه نتوانست بررسی‌اش را تمام کند. جزئیات در داشبورد است.")

    def test_another_theme_names_the_roles_by_its_words_in_english(self):
        self.assertEqual(self.said("site", "en", Message("failure", "queen_trouble")),
                         STUCK["en"] + "The foreman could not finish his look. The details are on the dashboard.")
        left = self.said("site", "en", Message("needs_decision", "flight_left_open", values={"task": "o/r#7"}))
        self.assertIn("its walk-through is still open. End it from the Walk-throughs list", left)
        self.assertNotIn("flight", left)

    def test_another_theme_names_the_roles_by_its_words_in_persian(self):
        self.assertEqual(self.said("site", "fa", Message("failure", "queen_trouble")),
                         STUCK["fa"] + "سرکارگر نتوانست بررسی‌اش را تمام کند. جزئیات در داشبورد است.")
        stuck = self.said("site", "fa", Message("failure", "card_stuck", values={"task": "o/r#7"}))
        self.assertIn("جای هیچ کارگر ساختمانیی را نمی‌گیرد", stuck)

    def test_a_message_that_waits_on_the_user_says_its_wait_in_the_themes_words(self):
        for language, queen, didban in (("en", "foreman", "ask Site office about it"), ("fa", "سرکارگر", "دفتر کارگاه")):
            notifier, store = self.notifier("site", language)
            store.record("queen_decided", task="o/r#7", project="site", action="ask_user", note="")
            notifier.on_event(store.last_event("queen_decided"))
            said = notifier.adapter.sent[-1][0]
            self.assertIn(queen, said)
            self.assertIn(didban, said)  # the wait's next step
            self.assertNotIn("{{", said)

    def test_a_ready_pr_carries_its_approve_button_in_the_notification_language(self):
        notifier, store = self.notifier("site", "fa")
        store.record("review_finished", criteria=None, task="o/r#7", project="site", run_id="r", round=1, head_sha="a" * 40,
                     criteria_met=True, findings=[], blockers=[], door="two_way", wait_for_user=False, user_brief="")
        notifier.tell(Message("pr_ready", "pr_ready", values={"task": "o/r#7"}))
        self.assertEqual(notifier.adapter.sent[0][1]["inline_keyboard"][0][0]["text"], "✅ تأیید ادغام")

    def test_the_bots_buttons_and_answers_come_from_the_themes_words(self):
        api = SimpleNamespace(theme_name=lambda: "site", local_dir=self.local,
                              config=SimpleNamespace(settings=SimpleNamespace(
                                  notify=SimpleNamespace(language="fa"), language="en")))
        bot = telegram_bot.Bot(api, approve=None)
        with mock.patch("kandu.telegram_bot.messages", wraps=notify.messages) as read:
            self.assertEqual(bot._words()["tg_cancel"], "انصراف")
        read.assert_called_once_with("fa", "site", self.local)


class SessionTest(Base):
    def setUp(self):
        super().setUp()
        self.machines = FakeMachines()
        copy = self.root / "website"
        copy.mkdir()
        self.project = SimpleNamespace(name="website", machine="brain", path=str(copy), repos=["acme-org/website"])
        self.store = StateStore(self.root / "state")

    def flights(self, theme):
        machine = SimpleNamespace(name="brain", reach="local")
        dashboard = SimpleNamespace(bind="127.0.0.1", port=8000, theme=theme)
        config = SimpleNamespace(machine=lambda name: machine, settings=SimpleNamespace(agent_memory=AgentMemory(), dashboard=dashboard))
        return Flights(config, self.store, self.root / "logs", run=self.machines, clock=lambda: 1_800_000_000.0,
                       spawn=lambda work: work(), projects_dir=self.root / "projects", local_dir=self.local)

    def prompts(self, theme, language):
        """The prompt each kind of session is started with, by its kind."""
        flights = self.flights(theme)
        with mock.patch("kandu.didban.check_brain", return_value=("ok", "config ok")), \
             mock.patch("kandu.didban.waiting", return_value={}):
            flights.open_didban(language)
        flights.open_zanbourdar(language)
        flights.open_kanduban(self.project, language)
        flights.open_task(self.project, "acme-org/website", 6, language)
        found = {}
        for record in flights.list()["open"]:
            found[record["kind"]] = (self.store.flights_dir / f"{record['key']}.md").read_text(encoding="utf-8")
        for record in flights.list()["open"]:
            flights.close(record["key"])
        return found

    def test_with_hive_no_session_is_told_a_theme(self):
        for language in ("en", "fa"):
            prompts = self.prompts("hive", language)
            self.assertEqual(len(prompts), 4)
            for kind, prompt in prompts.items():
                # The install's own path is not the prompt's words: a checkout's folder may be named for a theme.
                prompt = prompt.replace(str(Path(notify.__file__).resolve().parent.parent), "")
                self.assertNotIn("theme", prompt, kind)
                self.assertNotIn("introduce yourself", prompt, kind)

    def test_each_session_introduces_itself_by_the_themes_name_in_english(self):
        prompts = self.prompts("site", "en")
        self.assertEqual(len(prompts), 4)
        for kind, name in (("didban", "Site office"), ("zanbourdar", "Architect"), ("kanduban", "Site manager"),
                           ("task", "walk-through")):
            prompt = prompts[kind]
            self.assertIn(f"introduce yourself as {name},", prompt, kind)
            self.assertIn("queen = foreman", prompt, kind)
            self.assertIn("Didban = Site office", prompt, kind)
            self.assertIn("In your prompts, GitHub, commits and code they keep Kandu's words.", prompt, kind)
            self.assertIn("peak English", prompt, kind)

    def test_each_session_is_told_the_themes_names_in_persian(self):
        prompts = self.prompts("site", "fa")
        self.assertEqual(len(prompts), 4)
        for kind, name in (("didban", "دفتر کارگاه"), ("zanbourdar", "معمار"), ("kanduban", "مدیر کارگاه"),
                           ("task", "بازدید")):
            prompt = prompts[kind]
            self.assertIn(f"introduce yourself as {name},", prompt, kind)
            self.assertIn("queen = سرکارگر", prompt, kind)
            self.assertIn("free flight = بازدید", prompt, kind)
            self.assertIn("peak Persian", prompt, kind)
            # A word the theme lacks is Hive's in that language.
            self.assertIn("meadow = مرغزار", prompt, kind)

    def test_the_session_prompt_itself_keeps_kandus_words(self):
        prompt = self.prompts("site", "en")["zanbourdar"]
        self.assertIn("Zanbourdar", prompt.replace("Zanbourdar = Architect", ""))


if __name__ == "__main__":
    unittest.main()
