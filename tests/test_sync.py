import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from kandu.state import StateStore
from kandu.sync import ended_unseen, wake_for_ends

KEY = "o/site#1"


class Copy:
    """The two copy reads the wake uses: a task's newest PR and its issue's closure."""

    def __init__(self):
        self.prs, self.closures = {}, {}

    def copied_pr_of(self, repo, issue):
        return self.prs.get(f"{repo}#{issue}")

    def copied_closure(self, repo, number):
        return self.closures.get(f"{repo}#{number}")


class WakeForEndsTest(unittest.TestCase):
    """A PR merged or an issue closed on GitHub while the supervisor sleeps starts a cycle at the next sync, so the
    task lands and its card moves without waiting for the timer."""

    def setUp(self):
        self.store = StateStore(Path(tempfile.mkdtemp()))
        self.config = SimpleNamespace(projects=[SimpleNamespace(name="website", paused=False)])
        self.copy = Copy()
        self.starts = []
        self.answer = True  # what systemd says when asked for a cycle: True started, None one runs, False failed
        self.store.record("task_picked", task=KEY, project="website")
        self.store.record("task_finished", task=KEY, project="website", outcome="blocked")

    def start_cycle(self):
        self.starts.append(1)
        return self.answer

    def wake(self):
        return wake_for_ends(self.config, self.copy, self.store, self.start_cycle)

    def merged(self, number=2):
        self.copy.prs[KEY] = {"number": number, "state": "MERGED"}

    def test_a_pr_merged_by_hand_starts_a_cycle_once(self):
        self.merged()
        self.assertEqual(self.wake(), [KEY])
        self.assertEqual(len(self.starts), 1)
        self.assertEqual(self.store.last_event("woken_for_end", task=KEY)["why"], "merged #2")
        self.assertEqual(self.wake(), [])  # a cycle that could not land it is not started again for it
        self.assertEqual(len(self.starts), 1)

    def test_an_issue_closed_by_hand_starts_a_cycle(self):
        self.copy.closures[KEY] = {"reason": "NOT_PLANNED", "by": None}
        self.assertEqual(self.wake(), [KEY])

    def test_a_task_still_open_starts_nothing(self):
        self.copy.prs[KEY] = {"number": 2, "state": "OPEN"}
        self.assertEqual(self.wake(), [])
        self.assertEqual(self.starts, [])

    def test_an_end_kandu_recorded_starts_nothing(self):
        self.merged()
        self.store.record("task_finished", task=KEY, project="website", outcome="merged")
        self.assertEqual(self.wake(), [])
        self.assertEqual(self.starts, [])

    def test_a_paused_project_starts_nothing(self):
        self.merged()
        self.config.projects[0].paused = True
        self.assertEqual(ended_unseen(self.config, self.copy, self.store), [])

    def test_nothing_starts_while_kandu_is_stopped(self):
        self.merged()
        self.store.stop_file.parent.mkdir(parents=True, exist_ok=True)
        self.store.stop_file.touch()
        self.assertEqual(self.wake(), [])
        self.assertEqual(self.starts, [])

    def test_while_a_cycle_runs_it_tries_again_at_the_next_sync(self):
        # The running cycle may have looked at the task before the merge, so the wake is not spent on it.
        self.merged()
        self.answer = None
        self.assertEqual(self.wake(), [])
        self.assertIsNone(self.store.last_event("woken_for_end", task=KEY))
        self.answer = True
        self.assertEqual(self.wake(), [KEY])

    def test_a_new_pr_merged_later_wakes_it_again(self):
        self.merged(2)
        self.wake()
        self.merged(5)
        self.assertEqual(self.wake(), [KEY])
        self.assertEqual(len(self.starts), 2)


if __name__ == "__main__":
    unittest.main()
