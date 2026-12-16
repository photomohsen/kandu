# Kandu over MCP: a guide for outside systems

Any outside system, such as an assistant on another machine, can read Kandu and give the user's yes through MCP. `kandu mcp` serves every tool of the `kandu` command (`bin/kandu`) over MCP's stdio transport, reached through SSH on the brain. No port is opened, and there is no token: each outside system, a **caller**, is known by its own SSH key.

The caller stands in for the user. Every tool is open to it, the merge yes included, and wherever Kandu waits for the user's yes, the caller's yes counts. The caller takes responsibility for each yes it gives.

## Connect

The MCP ships off. The user turns it on, once for the install and once for each caller:

1. In `local/kandu.yaml` on the brain, turn it on and name each caller:

   ```yaml
   mcp:
     enabled: true          # also in the dashboard's settings tab, under Kandu's options
     callers: [assistant]   # one name per outside system
   ```

2. On the caller's machine, make a key for it alone: `ssh-keygen -t ed25519 -f ~/.ssh/kandu-assistant`.
3. On the brain, print the line for that key:

   ```
   bin/kandu mcp key-line assistant --key kandu-assistant.pub
   ```

   It prints one `authorized_keys` line: `restrict,command="…/bin/kandu mcp --caller assistant" ssh-ed25519 AAAA… kandu-mcp-assistant`. `restrict` takes away the shell, port forwarding and every other SSH feature, and `command=` makes the key run only the MCP, as that caller, whatever the client asks. Kandu writes no key anywhere itself: the user adds the line to `~/.ssh/authorized_keys` of the brain's user.
4. The outside system starts the server as an MCP stdio server, with the command `ssh -i ~/.ssh/kandu-assistant kandu@brain.example.net kandu mcp` (the forced command runs whatever is typed after the host).

`kandu mcp --caller NAME` refuses to start, and says why, while `mcp.enabled` is false or NAME is not in `mcp.callers`. To shut a caller out, take its name out of `mcp.callers`, or its line out of `authorized_keys`.

## What the server speaks

JSON-RPC 2.0, one message a line, as MCP's stdio transport says: `initialize`, `ping`, `tools/list` and `tools/call`. `tools/list` gives every tool below, each with its input schema. A tool's arguments are its command's arguments by name: a flag such as `--blocked-by` is `blocked_by`, a flag given once for each value, such as `--criterion`, is a list, and what the command reads on stdin is the argument `stdin`. `caller` is never an argument: the server sets it from the key.

A call runs the same function as the command, with `--json`, so its answer is the command's JSON: in the result's text, and as `structuredContent`. A tool that fails comes back with `isError: true` and Kandu's one-line reason; the server keeps running. An unknown tool, or a message that is not JSON-RPC, is a JSON-RPC error.

Each call is in Kandu's event log as `mcp_called`, with the caller's name, the tool and whether it was refused, never with the text it sent. Each change a write tool makes is also logged as `tool_called` with the caller's name.

## The tools

Each tool is the same as its command, `bin/kandu TOOL … --json` on the brain. Run `bin/kandu TOOL --help` for its arguments. Answers are short: ids, states, one line, links. They never hold a whole page, a token, a secret or a value of the install's private config: each one found is written `<REDACTED>`.

### Reading

| Tool | Command | What it gives |
|---|---|---|
| `projects` | `kandu projects` | each project with its repos, its board and whether it is paused |
| `tasks` | `kandu tasks --project P [--state COLUMN] [--since TIME]` | a project's tasks: id, title, column, a one-line status and link |
| `task` | `kandu task OWNER/REPO#N` | one task: its stage, PR, checks, review, merge, deploy, live check, question and wait |
| `changes` | `kandu changes [--cursor C]` | the events after a cursor, and the next cursor; with none, from the start of today |
| `health` | `kandu health` | the timers, the dashboard, whether Kandu is stopped, and the week's usage |
| `brief` | `kandu brief P` | a project's brief, one item a line, and Bazras's reports not read yet |
| `requests` | `kandu requests` | requests not yet tasks |
| `splits` | `kandu splits` | split proposals that wait for the user |
| `held` | `kandu held` | tasks held for a forbidden area |
| `debt` | `kandu debt` | tasks parked in Technical debt |
| `questions` | `kandu questions` | open questions reviews left for the user |
| `order` | `kandu order ID` | one order: its tasks with their column, status and why each is blocked, and its counts |
| `orders` | `kandu orders` | the open orders, each with how many of its tasks are done, in progress, blocked or waiting |
| `decisions` | `kandu decisions [--project P]` | every point that waits for the user, each with its task, options and the tool that answers |

### Orders and tasks

Each takes an idempotency key, `key`.

| Tool | Command | What it does |
|---|---|---|
| `order_add` | `kandu order_add --key K` | saves a request, its words in `stdin`; the id it gives is the order's |
| `order_map` | `kandu order_map --key K ID [--project P]` | saves the request's decision map, in `stdin`, one line each starting with ✅, ❓, ⏳ or ✂️ |
| `order_close` | `kandu order_close --key K ID` | closes a request once its tasks exist; it stays an order |
| `create_task` | `kandu create_task --key K --project P --title T --criterion C … --priority P --kind K [--fingerprint F]` | proposes a task, then creates it on its proposal's fingerprint, with the agent label (see below) |
| `answer` | `kandu answer --key K OWNER/REPO#N QUESTION_ID` | answers a review's question, the answer in `stdin` |
| `raise_priority` | `kandu raise_priority --key K OWNER/REPO#N` | raises a task to High: it goes next, once the work in hand ends |
| `promote_debt` | `kandu promote_debt --key K OWNER/REPO#N --title T --priority P --kind K --size S` | gives a parked task its refined text, in `stdin`, and fields, and moves it to Backlog |
| `brief_add` | `kandu brief_add --key K P SECTION` | adds one line, in `stdin`, to a section of a project's brief |

`create_task` also takes `--repo` (when the project has several), `--size` (by default the smallest its criteria fit), `--deadline YYYY-MM-DD`, `--blocked-by ISSUE` (once for each) and `--order ID`, the order it is made for.

### The user's yeses

Each proposes first, and acts only on its proposal's fingerprint. Each takes an idempotency key.

| Tool | Command | The yes it gives |
|---|---|---|
| `split_approve` | `kandu split_approve --key K OWNER/REPO#N [--fingerprint F]` | to a split proposal: its slices become tasks |
| `split_change` | `kandu split_change --key K OWNER/REPO#N [--fingerprint F]` | splits a task in Needs split into the slices in `stdin`, as JSON: a list of `{title, body, size, files, door}` |
| `split_decline` | `kandu split_decline --key K OWNER/REPO#N [--fingerprint F]` | declines a split: the task goes to Backlog to be sized again |
| `release_held` | `kandu release_held --key K OWNER/REPO#N [--fingerprint F]` | releases a held task to be sized again |
| `send_back` | `kandu send_back --key K OWNER/REPO#N [--fingerprint F]` | sends a stopped task back to work, as the dashboard's button does |
| `drop_blocker` | `kandu drop_blocker --key K OWNER/REPO#N --blocker OWNER/REPO#M [--fingerprint F]` | drops a blocker the queen asked to drop, as the dashboard's button does |
| `defer_criterion` | `kandu defer_criterion --key K OWNER/REPO#N --criterion C --on OWNER/REPO#M [--question ID] [--fingerprint F]` | moves criterion C, which only a later task can meet, to that task, which must wait on this one; the proposal names both tasks and the criterion's text, it is refused where the queen's move is, and done through the same code. With `--question`, the answer in `stdin` closes that review question. The task is then reviewed again |
| `approve_merge` | `kandu approve_merge --key K OWNER/REPO#N [--fingerprint F]` | the merge yes for the task's reviewed head, as the dashboard's approve button gives it; the supervisor then merges on its own rules |
| `release` | `kandu release --key K [--repo OWNER/NAME] [--fingerprint F]` | Kandu's next version and changelog entry: opens the release PR on the private copy |
| `remove_project` | `kandu remove_project --key K P [--without-memory-pr] [--fingerprint F]` | removes a project from Kandu; the proposal says what is removed and what stays |
| `bug_report` | `kandu bug_report --key K --title T [--fingerprint F]` | files a bug report on Kandu, its body in `stdin`, on the public repo; one with a private word is refused |
| `close_upstream_issue` | `kandu close_upstream_issue --key K N [--fingerprint F]` | posts the comment naming the fix and closes an upstream issue whose task is Done |
| `handoff` | `kandu handoff --key K [--project P] [--language L] [--fingerprint F]` | hands a job, in `stdin`, to Zanbourdar or to the project's Kanduban; the job ends with a `Done when:` line and what is true once it is done, else it is refused |

## Propose, then confirm

A tool that needs a yes, `create_task` and every tool in the last table, first returns its proposal: what it would do, read now, and a `fingerprint`, a short hash of that proposal. Nothing changes. To act, call the same tool again with the same arguments, a `key`, and `fingerprint` set to that value. If what the proposal reads has changed since, such as a moved head or a split proposed again, the fingerprint no longer matches: the call is refused, does nothing, and names the new fingerprint, so read the proposal again before confirming. A yes thus reaches only the version the caller read.

## Idempotency keys

Every tool that creates or changes something takes `key`, up to 128 letters, digits, `.`, `_`, `:` and `-`, kept per caller. Calling again with the same key and the same input gives back the first result without acting again, even after a restart, so a call whose answer was lost can be sent again safely. The same key with other input, or for another tool, is refused: a new call takes a new key. A proposal keeps nothing: the key is kept by the call that acts.

## The task contract of `create_task`

A task holds the whole user path, or `create_task` refuses it, naming each part missing. Its body, in `stdin`, has the task's sections (Goal, Current behavior, How to test, Out of scope) and a `## User path` with a `###` section with text for each of:

- `Steps`: what the user does, step by step;
- `What the user sees while it runs`;
- `Input of real size`: the size of real input it must handle;
- `On failure`: what happens, and what the user sees, when it fails.

One `criterion` must say that the whole path is walked once with real input. The tool writes the criteria and the blockers into the body's own sections, so the body holds neither `## Acceptance criteria` nor `## Blocked by`. It also refuses what Kandu refuses for any task: text not in English, a private word in a public repo, an unknown order, a `Large` size. The task is made with the `agent` label, in Backlog with its fields, and Kandu works it as any other.

## Following an order

An order is a request kept with its tasks. `order_add` gives its id; give it as `order` to each `create_task` made for it, and `order_close` it once its tasks exist. `order ID` then follows it: each task's column and state (done, in progress, blocked, or waiting for a decision), why a blocked one is blocked, and which decisions it waits for, with the counts of each. `orders` gives every open order with its counts. `decisions` lists every point that waits for the user, each with its options and the tool that answers it. `changes`, called again with the cursor it gave, gives only what happened since.

## What is never offered

- No tool merges, pushes, deploys or closes a task: Kandu does these by its own rules. `approve_merge` is the only way a caller reaches a merge.
- No comment tool: no agent acts on a comment.
- No HTTP transport, OAuth or token: only stdio, through SSH, one key per caller.
- No answer holds a whole page, a token, a secret or anything from the install's private config.
