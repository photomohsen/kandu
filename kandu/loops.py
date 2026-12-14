"""Blocker loops: tasks that wait for each other, so none of them can start (DESIGN §5).

A task's blockers are its `## Blocked by` references joined with GitHub's "blocked by" relationships. When they
form a ring, A waits for B and B waits for A, or a longer ring, every task in it waits forever. Code finds such a
ring each cycle and offers the user one blocker to drop. Nothing is dropped without the user's yes: the drop goes
through the same path as the queen's ask (`blocker_dropped`).

A loop is written as its tasks in order: `loop[i]` waits for `loop[i + 1]`, and the last waits for the first. The
offer is always the blocker `loop[1]` of `loop[0]`.
"""
from collections import deque

from .queen import ENDED


def name(loop):
    """A loop's identity: its tasks, whatever task it starts from. A task added or removed makes a new loop."""
    return ",".join(sorted(loop))


def _order(key):
    repo, _, number = key.rpartition("#")
    return int(number), repo


def find(edges):
    """The loops in `edges` (task -> the tasks it waits for), one for each group of tasks that wait on each other.

    Each is a shortest ring through its group's oldest task (lowest issue number), turned so that task comes
    first: an older task names a newer one as its blocker less often than the other way round, so its blocker is
    the likeliest to be the one added by mistake. A chain with no ring gives none.
    """
    nodes = set(edges) | {b for bs in edges.values() for b in bs}
    found = []
    for group in _groups(nodes, edges):
        start = min(group, key=_order)
        if len(group) == 1 and start not in edges.get(start, ()):
            continue
        found.append(_ring(start, group, edges))
    return sorted(found, key=lambda loop: _order(loop[0]))


def _groups(nodes, edges):
    """Tarjan's strongly connected components, without recursion."""
    index, low, on_stack, stack, groups = {}, {}, set(), [], []
    counter = 0
    for root in sorted(nodes, key=_order):
        if root in index:
            continue
        work = [(root, iter(sorted(edges.get(root, ()), key=_order)))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            node, children = work[-1]
            child = next(children, None)
            if child is not None:
                if child not in index:
                    index[child] = low[child] = counter
                    counter += 1
                    stack.append(child)
                    on_stack.add(child)
                    work.append((child, iter(sorted(edges.get(child, ()), key=_order))))
                elif child in on_stack:
                    low[node] = min(low[node], index[child])
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                group = set()
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    group.add(member)
                    if member == node:
                        break
                groups.append(group)
    return groups


def _ring(start, group, edges):
    """The shortest ring from `start` back to it, inside its group."""
    came_from = {}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        for child in sorted(edges.get(node, ()), key=_order):
            if child not in group:
                continue
            if child == start:
                ring = [node]
                while ring[-1] != start:
                    ring.append(came_from[ring[-1]])
                return list(reversed(ring))
            if child not in came_from:
                came_from[child] = node
                queue.append(child)
    return [start]  # not reached: a group of more than one always holds a ring through each of its tasks


def told(events):
    """The loops already told, by `name`. A loop whose offered blocker was dropped is told again if it comes back."""
    names, offered = set(), {}
    for event in events:
        if event["type"] == "blocker_loop_found":
            names.add(name(event["loop"]))
            offered[(event["task"], event["blocker"])] = name(event["loop"])
        elif event["type"] == "blocker_dropped":
            names.discard(offered.pop((event["task"], event["blocker"]), None))
    return names


def asks(events):
    """The loops whose offer waits for the user's yes, oldest first: one per loop.

    A Drop or a Keep answers it, and a task of the loop that ended ends it. Whether the issues still hold the
    loop is for the caller to check.
    """
    open_asks = {}
    for event in events:
        if event["type"] == "blocker_loop_found":
            open_asks[name(event["loop"])] = {"task": event["task"], "project": event["project"],
                                              "blocker": event["blocker"], "loop": list(event["loop"]),
                                              "ts": event["ts"]}
        elif event["type"] in ("blocker_dropped", "blocker_kept"):
            open_asks = {key: ask for key, ask in open_asks.items()
                         if (ask["task"], ask["blocker"]) != (event.get("task"), event.get("blocker"))}
        elif event["type"] == "task_finished" and event["outcome"] in ENDED:
            open_asks = {key: ask for key, ask in open_asks.items() if event["task"] not in ask["loop"]}
    return list(open_asks.values())


def edges_of(loop):
    """The (task, blocker) pairs that make the ring."""
    return [(task, loop[(i + 1) % len(loop)]) for i, task in enumerate(loop)]
