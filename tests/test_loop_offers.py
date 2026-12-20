"""A loop that forms anyway, by hand on GitHub, is found each cycle and offered to the user once (DESIGN §5)."""
import unittest

from kandu import loops

R = "acme-org/website"
A, B, C, D = (f"{R}#{n}" for n in (1, 2, 3, 4))


def found(loop, task, blocker, ts="2026-10-30T12:00:00+00:00"):
    return {"type": "blocker_loop_found", "task": task, "project": "website", "blocker": blocker, "loop": loop, "ts": ts}


class FindTest(unittest.TestCase):
    def test_two_tasks_blocked_by_each_other_are_a_loop(self):
        self.assertEqual(loops.find({A: {B}, B: {A}}), [[A, B]])

    def test_a_ring_of_three_is_a_loop(self):
        self.assertEqual(loops.find({B: {C}, C: {A}, A: {B}}), [[A, B, C]])

    def test_a_chain_with_no_loop_is_none(self):
        self.assertEqual(loops.find({A: {B}, B: {C}, C: set(), D: {A}}), [])

    def test_a_task_blocked_by_itself_is_a_loop(self):
        self.assertEqual(loops.find({A: {A}}), [[A]])

    def test_the_offer_frees_the_oldest_task_whatever_the_ring_starts_from(self):
        loop = loops.find({C: {A}, A: {B}, B: {C}})[0]
        self.assertEqual((loop[0], loop[1]), (A, B))

    def test_two_loops_apart_are_both_found(self):
        other = "acme-org/internal-tool"
        self.assertEqual(loops.find({A: {B}, B: {A}, f"{other}#7": {f"{other}#8"}, f"{other}#8": {f"{other}#7"}}),
                         [[A, B], [f"{other}#7", f"{other}#8"]])

    def test_tasks_hanging_off_a_loop_are_not_in_it(self):
        self.assertEqual(loops.find({A: {B}, B: {A}, C: {A}, D: {C}}), [[A, B]])

    def test_a_shortest_ring_is_offered(self):
        self.assertEqual(loops.find({A: {B, C}, B: {C}, C: {A}}), [[A, C]])

    def test_the_name_does_not_depend_on_where_the_ring_starts(self):
        self.assertEqual(loops.name([B, C, A]), loops.name([A, B, C]))
        self.assertNotEqual(loops.name([A, B]), loops.name([A, B, C]))


class AsksTest(unittest.TestCase):
    def test_a_loop_is_told_once_and_again_after_its_blocker_was_dropped(self):
        events = [found([A, B], A, B)]
        self.assertEqual(loops.told(events), {loops.name([A, B])})
        events.append({"type": "blocker_dropped", "task": A, "project": "website", "blocker": B})
        self.assertEqual(loops.told(events), set())

    def test_a_kept_blocker_keeps_the_loop_told(self):
        events = [found([A, B], A, B), {"type": "blocker_kept", "task": A, "project": "website", "blocker": B}]
        self.assertEqual(loops.told(events), {loops.name([A, B])})
        self.assertEqual(loops.asks(events), [])

    def test_an_open_offer_waits_until_answered(self):
        ask = loops.asks([found([A, B], A, B)])
        self.assertEqual([(a["task"], a["blocker"], a["loop"]) for a in ask], [(A, B, [A, B])])
        self.assertEqual(loops.asks([found([A, B], A, B),
                                     {"type": "blocker_dropped", "task": A, "project": "website", "blocker": B}]), [])

    def test_a_task_of_the_loop_that_ended_ends_its_offer(self):
        events = [found([A, B, C], A, B), {"type": "task_finished", "task": C, "project": "website", "outcome": "merged"}]
        self.assertEqual(loops.asks(events), [])

    def test_the_ring_edges(self):
        self.assertEqual(loops.edges_of([A, B, C]), [(A, B), (B, C), (C, A)])


if __name__ == "__main__":
    unittest.main()
