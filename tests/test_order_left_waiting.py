"""An MCP order left waiting for its caller over 7 days is named once on Telegram, only while
`mcp.tell_waiting_orders` is on. GitHub, the agent runs and Telegram are fakes."""
from datetime import timedelta

from kandu import config, notify

from tests.test_supervisor import NOW, Base

CALLER = "assistant"


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def send(self, text, buttons=None):
        self.sent.append(text)


class LeftWaitingTest(Base):
    def setUp(self):
        super().setUp()
        self.telegram = FakeTelegram()
        notifier = notify.Notifier(self.store, self.telegram, config.NOTIFY_EVENTS, "en")
        self.store.listeners.append(notifier.on_event)

    def order(self, order_id, stage, days):
        at = (NOW - timedelta(days=days)).isoformat(timespec="seconds")
        self.store.write_request({"id": order_id, "text": "Add a dark mode", "caller": CALLER, "owner": "review",
                                  "placed_at": at, "stage": stage, "stage_at": at, "run": "t"})

    def told(self):
        return [text for text in self.telegram.sent if "has waited for" in text]

    def test_off_by_default_nothing_is_told(self):
        self.assertFalse(config.Mcp().tell_waiting_orders)
        self.assertFalse(self.config.settings.mcp.tell_waiting_orders)  # the example config leaves it off
        self.order("assistant-1", {"stage": "question", "questions": [{"id": "q1", "text": "Which page?"}]}, 8)
        self.cycle()
        self.assertEqual(self.told(), [])
        self.assertEqual(self.events("order_left_waiting"), [])

    def test_an_order_waiting_over_7_days_is_named_once(self):
        self.config.settings.mcp.tell_waiting_orders = True
        self.order("assistant-1", {"stage": "question", "questions": [{"id": "q1", "text": "Which page?"}]}, 8)
        self.cycle()
        self.cycle()
        self.clock[0] = NOW + timedelta(days=3)
        self.cycle()
        told = self.told()
        self.assertEqual(len(told), 1, told)
        self.assertIn("assistant-1", told[0])
        self.assertIn(CALLER, told[0])
        self.assertEqual([e["order"] for e in self.events("order_left_waiting")], ["assistant-1"])

    def test_each_stage_that_waits_for_the_caller_counts_and_no_other(self):
        self.config.settings.mcp.tell_waiting_orders = True
        self.order("a-question", {"stage": "question", "questions": [{"id": "q1", "text": "Which page?"}]}, 8)
        self.order("a-final", {"stage": "final", "project": "website", "tasks": [{"title": "t"}]}, 8)
        self.order("a-call-error", {"stage": "error", "line": "say which page", "fixed_by": "call"}, 8)
        self.order("an-owner-error", {"stage": "error", "line": "the run failed", "fixed_by": "owner"}, 8)
        self.order("reviewing", {"stage": "reviewing"}, 8)
        self.order("young", {"stage": "question", "questions": [{"id": "q1", "text": "Which page?"}]}, 6)
        self.cycle()
        self.assertEqual(sorted(e["order"] for e in self.events("order_left_waiting")),
                         ["a-call-error", "a-final", "a-question"])
        self.assertEqual(len(self.told()), 3)

    def test_a_closed_order_is_not_told(self):
        self.config.settings.mcp.tell_waiting_orders = True
        self.order("gone", {"stage": "withdrawn"}, 8)
        self.store.write_request({**self.store.requests()[0], "closed": True})
        self.cycle()
        self.assertEqual(self.events("order_left_waiting"), [])

    def test_the_setting_is_read_from_the_config(self):
        path = self.local / "kandu.yaml"
        path.write_text(path.read_text().replace("callers: []", "callers: []\n  tell_waiting_orders: true"))
        self.assertTrue(config.load_config(self.local).settings.mcp.tell_waiting_orders)
