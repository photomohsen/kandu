"""The dashboard's data call on a long event log (#224): the same answer as before, without reading the log again and
again. The guards count reads and steps, never the clock."""
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from kandu import queen
from kandu.dashboard import Api, flower_marks
from kandu.github import BoardItem
from kandu.state import StateStore
from tests.test_dashboard import Base, REPO, TOKEN

START = datetime(2026, 10, 1, 8, 0, tzinfo=timezone(timedelta(hours=1)))
TASKS = 12


# How the log was read before #224, kept word for word as the answer to compare with.
class OldStore(StateStore):
    def events(self, day):
        path = self.events_dir / f"{day}.jsonl"
        if not path.exists():
            return []
        return self._renamed([json.loads(line) for line in path.read_bytes().split(b"\n") if line], self.renames())


def old_look_start(events, finished):
    run = next((e for e in events if e["type"] == "run_finished" and e.get("run_id") == finished["run_id"]), None)
    if run is None or not isinstance(run.get("duration_ms"), int):
        return datetime.fromisoformat(finished["ts"])
    start = datetime.fromisoformat(run["ts"]) - timedelta(milliseconds=run["duration_ms"])
    return start.replace(microsecond=0) + timedelta(seconds=1 if start.microsecond else 0)


def old_standing_questions(events):
    asks, reopened, shapes = {}, {}, {}
    for event in events:
        task = event.get("task")
        if event["type"] == "queen_finished":
            start = old_look_start(events, event)
            for key in [key for key, when in reopened.items() if when <= start]:
                asks.pop(key, None)
                del reopened[key]
            continue
        if not task:
            continue
        if event["type"] == "queen_decided" and event["action"] == "ask_user":
            asks[task] = event
            reopened.pop(task, None)
        elif task in asks and (event["type"] in queen.MOVED_ON + queen.USER_ACTED or event["type"] == "queen_decided"):
            del asks[task]
            reopened.pop(task, None)
        elif task in asks and task not in reopened and queen._new_on(event, shapes.get(task, ())):
            reopened[task] = datetime.fromisoformat(event["ts"])
        shapes.setdefault(task, set()).add(queen._shape(event))
    return sorted(asks.values(), key=lambda e: e["ts"])


class Steps(list):
    """A list that counts each event a loop takes from it."""
    taken = 0

    def __iter__(self):
        for event in super().__iter__():
            Steps.taken += 1
            yield event


class LongLogTest(Base):
    def setUp(self):
        super().setUp()
        self.github.board_items.side_effect = lambda board: [
            BoardItem(REPO, n, f"Task {n}", "u", "In review", ["agent"], "") for n in range(1, TASKS + 1)]

    def write_log(self, looks, seed=1):
        """A log of `looks` looks of the queen's, each with her run, after a few events on tasks."""
        rnd, now = random.Random(seed), START
        for look in range(looks):
            for _ in range(5):
                now += timedelta(seconds=rnd.randint(0, 600))
                task = {"task": f"{REPO}#{rnd.randint(1, TASKS)}", "project": "website"}
                kind, fields = rnd.choice([
                    ("queen_decided", {"action": "ask_user", "note": f"question {look}"}),
                    ("queen_decided", {"action": "ask_user", "note": f"question {look}"}),
                    ("decision", {"decision": "merge_waits", "reason": rnd.choice(["CI is pending", "a blocker is open"])}),
                    ("decision", {"decision": "merge_waits", "reason": "CI is pending"}),
                    ("phase_changed", {"phase": rnd.choice(["work", "review"])}),
                    ("review_finished", {"run_id": f"r{look}", "round": 1, "head_sha": f"s{look}", "findings": [],
                                         "blockers": rnd.randint(0, 1), "door": "two-way", "criteria_met": True,
                                         "wait_for_user": [f"why {look}?"], "user_brief": "", "criteria": []}),
                    ("task_finished", {"outcome": rnd.choice(["merged", "blocked", "failed"])}),
                    ("user_approved", {"head_sha": f"s{look - 1}"}),
                ])
                self.store.record(kind, now=now, **task, **fields)
            now += timedelta(seconds=rnd.randint(0, 90))
            if rnd.random() < 0.9:  # else her run is unknown, so the look counts from its end
                self.store.record("run_finished", now=now, task=None, project=None, run_id=f"q{look}", role="queen",
                                  models={}, duration_ms=rnd.randint(0, 400_000), is_error=False)
            self.store.record("queen_finished", now=now, run_id=f"q{look}", brief="b", backlog=[], by_hand=[], splits=[])

    def steps_of_a_state_call(self, looks):
        self.write_log(looks)
        read, Steps.taken = queen.all_events, 0
        with mock.patch.object(queen, "all_events", lambda store: Steps(read(store))):
            self.api.state({})
        return Steps.taken, len(read(self.store))

    def day_files_read(self):
        """The day files one `state` call reads."""
        read, found = Path.read_bytes, []

        def counted(path):
            if path.parent == self.store.events_dir:
                found.append(path.stem)
            return read(path)
        with mock.patch.object(Path, "read_bytes", counted):
            self.api.state({})
        return found

    def test_the_answer_is_the_old_one(self):
        old_store = OldStore(self.store.root)
        old_api = Api(self.config, old_store, self.github, self.root / "logs", TOKEN, timer_on=lambda: True,
                      local_dir=self.api.local_dir)
        standing_seen = 0
        for seed in range(8):
            self.write_log(30, seed)
            new = (flower_marks(self.store), queen.standing_questions(queen.all_events(self.store)), self.api.waiting())
            with mock.patch.object(queen, "standing_questions", old_standing_questions):
                old = (flower_marks(old_store), old_standing_questions(queen.all_events(old_store)), old_api.waiting())
            for name, before, after in zip(("flower_marks", "standing_questions", "waiting"), old, new):
                with self.subTest(name, seed=seed):
                    self.assertTrue(before)
                    self.assertEqual(after, before)
            standing_seen += len(old[1])
            for day in self.store.days():
                (self.store.events_dir / f"{day}.jsonl").unlink()
        self.assertGreater(standing_seen, 8)

    def test_a_state_call_takes_a_fixed_number_of_steps_for_each_event(self):
        steps, events = self.steps_of_a_state_call(looks=200)
        self.assertGreater(events, 1000)
        self.assertLess(steps, 20 * events)  # a search of the log for each look takes hundreds

    def test_a_state_call_reads_each_day_file_once_and_then_only_a_changed_one(self):
        self.write_log(200)
        days = self.store.days()
        self.assertGreater(len(days), 3)
        self.assertEqual(sorted(self.day_files_read()), days)
        self.assertEqual(self.day_files_read(), [])
        self.store.record("supervisor_woke", now=datetime.fromisoformat(f"{days[-1]}T23:59:59+01:00"))
        self.assertEqual(self.day_files_read(), [days[-1]])

    def test_pages_that_ask_with_nothing_new_share_one_reading_of_the_log(self):
        self.write_log(5)
        with mock.patch.object(queen, "standing_questions", wraps=queen.standing_questions) as worked_out:
            for _ in range(3):
                self.api.state({})
        self.assertEqual(worked_out.call_count, 1)

    def test_a_new_event_shows_in_the_next_state_call(self):
        task = {"task": f"{REPO}#1", "project": "website"}
        self.store.record("queen_finished", run_id="q", brief="b", backlog=[], by_hand=[], splits=[])
        self.assertEqual(self.api.state({})["queen"]["questions"], [])
        self.store.record("queen_decided", **task, action="ask_user", note="Which one?")
        state = self.api.state({})
        self.assertEqual(state["queen"]["questions"], [{"task": f"{REPO}#1", "question": "Which one?"}])
        self.assertTrue(state["flowers"][f"{REPO}#1"]["yours"])
        self.store.record("user_resumed", **task, to="worker")
        state = self.api.state({})
        self.assertEqual((state["queen"]["questions"], state["waiting"]), ([], []))

    def test_a_renamed_project_shows_its_new_name_in_the_next_state_call(self):
        now = datetime.now().astimezone()
        self.store.record("review_finished", now=now, task=f"{REPO}#1", project="website", run_id="r", round=1,
                          head_sha="s", findings=[], blockers=0, door="two-way", criteria_met=True,
                          wait_for_user=["Which one?"], user_brief="", criteria=[])
        projects = lambda: {item["project"] for item in self.api.state({})["waiting"] if item["kind"] == "review_question"}
        self.assertEqual(projects(), {"website"})
        self.store.write_renames([{"old": "website", "new": "shop", "at": (now + timedelta(seconds=1)).isoformat()}])
        self.assertEqual(projects(), {"shop"})
