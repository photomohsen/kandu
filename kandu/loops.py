"""Blocker loops (DESIGN §5): tasks that wait for each other, directly or through others, so none of them can start.

A task's blockers are its `## Blocked by` references joined with GitHub's "blocked by" relationships. Code refuses
any blocker that would close a loop: the queen's `block_on`, a new task's `## Blocked by` and an approved split all
pass `refuse_loop`, and the doctor names a loop already among open tasks (`loops_among`).

A loop that forms anyway (a blocker added by hand on GitHub) is found each cycle (`find`), and the user is offered
one blocker to drop. Nothing is dropped without the user's yes: the drop goes through the same path as the queen's
ask (`blocker_dropped`). Such a loop is written as its tasks in order: `loop[i]` waits for `loop[i + 1]`, and the
last waits for the first. The offer is always the blocker `loop[1]` of `loop[0]`.
"""
from collections import deque

from .github import GitHubError, task_blockers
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


class LoopRefused(Exception):
    """Why a blocker may not be added: it would close a loop, or an issue on the way could not be read."""


def _pair(key):
    repo, _, number = key.partition("#")
    return repo, int(number)


def refuse_loop(github, head, blockers, target, tail=None):
    """Raises LoopRefused when one of `blockers`, which `head` would wait on, leads back to `target` by the blockers
    of open tasks: their `## Blocked by` and GitHub's "blocked by" relationships, across repos. The refusal names
    the loop as `head -> blocker -> ... -> tail`; `tail` is `target` unless given. A closed issue waits on nothing,
    so the chain stops there. An issue that cannot be read is refused too, naming it and the chain that led to it,
    rather than risk a loop. `target` None follows every chain only to read it: a task not made yet has no key."""
    wanted = target.lower() if target else None
    paths, todo = {}, deque()
    for key in blockers:
        if key.lower() not in paths:
            paths[key.lower()] = [key]
            todo.append(key)
    while todo:
        key = todo.popleft()
        path = paths[key.lower()]
        if key.lower() == wanted:
            raise LoopRefused(f"it would close a loop: {' -> '.join([head, *path[:-1], tail or target])}")
        try:
            if not github.issue_is_open(*_pair(key)):
                continue
            text = github.issue_text(*_pair(key))
        except GitHubError:
            raise LoopRefused(f"{key} could not be read, so it may close a loop: {' -> '.join([head, *path])}") \
                from None
        for repo, number in task_blockers(text["body"], key.partition("#")[0], text.get("blocked_by")):
            other = f"{repo}#{number}"
            if other.lower() not in paths:
                paths[other.lower()] = [*path, other]
                todo.append(other)


def loops_among(items):
    """Loops among the open board `items` (status not Done), as lists of their tasks' keys in the order they wait:
    `[a, b, a]` when `a` waits on `b` and `b` on `a`. Every task in a loop is in at least one loop named."""
    keys = {f"{i.repo}#{i.number}".lower(): f"{i.repo}#{i.number}" for i in items if i.status != "Done"}
    waits = {key.lower(): [f"{r}#{n}".lower() for r, n in task_blockers(i.body, i.repo, i.blocked_by)
                           if f"{r}#{n}".lower() in keys]
             for i in items if i.status != "Done" for key in [f"{i.repo}#{i.number}"]}
    found, seen = [], set()
    for start in keys:
        if start in seen:
            continue
        paths, todo = {start: [start]}, deque([start])
        while todo:
            key = todo.popleft()
            if start in waits[key]:
                loop = paths[key] + [start]
                found.append([keys[k] for k in loop])
                seen.update(loop)
                break
            for other in waits[key]:
                if other not in paths:
                    paths[other] = [*paths[key], other]
                    todo.append(other)
    return found
