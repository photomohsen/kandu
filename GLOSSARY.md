# Glossary

One word for each concept. Use these words in code, docs, prompts and issues. A project keeps its own glossary in its memory (DESIGN §14).

| Term | Meaning |
|---|---|
| **Brain** | The always-on machine where the supervisor runs |
| **Supervisor** | The code loop that picks tasks, starts agents and enforces the rules; it is not an LLM session and writes no code |
| **Queen** | The one LLM that runs the cycle for all projects: she releases tasks from `Backlog` and judges what stopped; code checks each decision, and she cannot merge |
| **Worker** | An agent that does one task in its own `git worktree` |
| **Technical debt** | The column for tasks the user parked without refining them; no agent reads it, and Didban brings them up |
| **Multi-user project** | A project whose board several people share, each with a Kandu of their own (`multi_user`); an install works only the tasks assigned to its own GitHub account |
| **Waiting queue** | Everything that waits on the user's decision, in one list the dashboard and the daily digest both read; an item leaves it once answered |
| **Blocking item** | An item of the waiting queue that work cannot go on without: a PR held only by the user's yes, the queen's question, a task stopped for a person. It is told at once |
| **Daily digest** | One Telegram message a day at `notify.digest_at` with everything else that waits, grouped by project and kind, each group with Kandu's recommended answer; a standing stop is its first line; none on a day with nothing waiting |
| **Daily cap** | `notify.max_texts_per_day`: the most messages a day besides the digest; past it they are held, and the next digest says how many |
| **Watched elsewhere** | A project's setting, off by default (`watched_elsewhere`): another system reads Kandu's event log for it, so Kandu sends no chat message about its tasks; every event is still logged |
| **Project model** | The model one role runs on for one project (`models` in its entry); a role it does not name runs on the global `claude.models`, and the queen's is global only |
| **Run temporary folder** | A machine's option, off by default (`run_tmp`): each agent run, test and setup there gets a fresh folder inside `run_tmp_dir` on the machine's own disk as its temporary directory, removed when the run ends; a deploy gets none |
| **Memory ceiling** | The most RAM one agent run, test or session Kandu starts may take (`agent_memory`): past `high` it is slowed down, and it never gets more RAM than `max`; swap is not counted; each has its own, and a deploy has none |
| **Reference copy** | A read-only copy of the paths a task's `Reference` names in another registered project's repo, in a folder of the run's own on the worker's machine, removed when the run ends. Off by default (`supervisor.reference_copy`); never from a private repo into a run on a public one. |
| **Splitter** | A read-only agent that sizes every task in `Backlog` against the scale and proposes how to split a `Large` one |
| **Base branch** | The branch of a project's repo that Kandu works on and merges into; by default the repo's default branch |
| **Red main** | A project's state when its tests fail twice on one commit of its default branch (`watch_main`, off by default): its merges wait, no task starts but the one Kandu opens to fix it, and the user is told once until `main` passes |
| **Criteria fingerprint** | A hash of a task's acceptance criteria as the issue holds them, recorded with each review; when the issue gives another one, the same head is reviewed again against the new criteria |
| **Run before review** | The one run of a project's tests on a head before its first-round reviewer starts, logged with `stage: review`; the reviewer is given its result, and it is never one of the merge gate's tries |
| **Queen answers one-way merges** | A project's switch, off by default: on, the queen's yes to a merge answers its one-way door and the review's questions for the user; off, those wait for the user's yes |
| **Split approval** | Who accepts a project's split proposals, the user or the queen; the user by default, set in the registry or the dashboard's settings section |
| **Archived project** | A project kept in the registry with `archived: true`: its entry, memory and board stay, and no agent, sync or view reaches it until it is brought back, paused |
| **Held task** | A task in `Backlog` that the splitter found must change a forbidden area of its project; no agent works on it until the user releases it in Didban |
| **Group** | The slices of one split task: chained by `Blocked by`, each with its own PR; built side by side, merged one after another |
| **Reviewer** | A fresh agent that reviews a PR, knowing nothing of how it was built |
| **Didban** | The control role, run from the machine the user sits at |
| **Kandu command** | `bin/kandu <tool>`: Kandu's state for any outside system, and what Didban does, one tool a subcommand, as text or as JSON with `--json`; it calls what the dashboard and Kandu's commands already use and holds no logic of its own |
| **Caller** | The outside system that calls a tool of the Kandu command, named by `--caller` (`cli` when none is given); the event log names it with each change it makes. Over the Kandu MCP, it is a name in `mcp.callers`, known by its own SSH key |
| **Kandu MCP** | `kandu mcp --caller NAME`: the Kandu command's tools served over MCP's stdio transport, reached through SSH, for one caller; it holds no logic of its own, and is off until `mcp.enabled` is turned on |
| **Order review** | `mcp.order_review`, off by default: on, an MCP caller's order is a reviewed order, kept with its caller, the owner `review` and an order stage, under an id that holds the caller's name |
| **Review run** | A reviewed order's own headless agent run, started by `order_add`: it reads and checks the order and sets its order stage, with every permission but the paths that skip review, and ends in `error` when it reports no stage or runs past 20 minutes |
| **Order reply** | The caller's answers to its order's questions, sent with `order_reply` while the order is in stage `question`: the order goes back to `reviewing`, and its review run is resumed with them |
| **Order stage** | Where a reviewed order stands, the one answer of `order_status` to its caller: `reviewing`, `question`, `error`, `final`, `done` or `withdrawn`; only the order's own run sets the first four, with `kandu order_stage`, and code sets `done` and `withdrawn` |
| **Final text** | The spec and tasks a review run would create for its order, reported as stage `final`, each part checked as `create_task` checks it, shown to the caller with its fingerprint; a task links to the order's own earlier tasks by place, `@N` |
| **Order withdrawal** | The caller taking its order back before its yes, with `order_withdraw`: its review run stops, its stage is `withdrawn`, and the order is kept with nothing created |
| **Left-waiting order** | An open MCP order that has waited for its caller (stage `question`, `final` or an `error` a call can fix) over 7 days; with `mcp.tell_waiting_orders` on it is logged as `order_left_waiting` and named once on Telegram |
| **Owner error** | A reviewed order's `error` with `fixed_by: owner`: only the owner can fix it, so it is logged as `order_needs_owner` and marked on the dashboard's open-requests card |
| **Order approval** | The caller's yes to its order's final text, `order_approve` with the text's fingerprint: code creates the spec, then each task in order, keeps each issue on the order as it is made, and sets the order `done` |
| **Key line** | The `authorized_keys` line `kandu mcp key-line NAME --key FILE` prints for a caller's public key: `restrict`, and forced to run only the Kandu MCP as that caller. The user adds it; Kandu writes no key |
| **Idempotency key** | The key a caller gives each call of a write tool of the Kandu command (`--key`): the same key and input give back the first result without acting again, and the same key with other input is refused |
| **User path** | What a task made by the Kandu command's `create_task` must hold under `## User path`: its steps, what the user sees while it runs, input of real size and what happens on failure, with a criterion that the whole path is walked once with real input |
| **Proposal fingerprint** | A short hash of what a propose-then-confirm tool of the Kandu command would do, given with its proposal; the tool acts only when called again with the fingerprint of what it reads then, so a yes reaches only the version the caller read |
| **Free flight** | A session the user opens on a task from the dashboard, with full access; Kandu's agents keep running beside it |
| **Zanbourdar** | Persian for "beekeeper": a session the user opens beside Didban from the dashboard, with full access and tied to no task; it may change Kandu itself |
| **Kanduban** | A session the user opens on one project from the dashboard, with full access, on the project's own machine in a worktree of its own; it works only in that project and brings its change in through a PR |
| **Upgrade notice** | The dashboard's notice at the top of the dashboard, «Kandu was upgraded to X.Y.Z», with the changelog entry of each version the user has not marked as read, until «Mark as read» |
| **Version badge** | The header's mark of the install's version, and whether it is the newest release of the public upstream, read once a day; it never updates the install |
| **Handoff** | A job Didban hands to Zanbourdar, or to a project's Kanduban, on the user's yes, typed into that session by `kandu.handoff`, and the short report it sends back to Didban |
| **Job check** | A separate, read-only agent Kandu starts when a handed-over job's report comes back: it checks each "Done when" line as met, not met or can't tell, and the job's rules, against the real state, and its verdict, passed, partly or failed, reaches Didban with the report |
| **Interim report** | A report on a handed-over job sent while the job waits on something later, such as a timer or the next run (`kandu.handoff report --interim`); it reaches Didban unchecked, and the job check runs on the final report |
| **Brief** | One short private file per project, `local/brief/<project>.md`, that Didban reads when the user names the project; it changes only through `kandu.brief` |
| **Repo note** | `KANDU.md` in a project's repo, rendered by `kandu.note`: it says Kandu changes the repo, where its tasks are and how a breakage goes back to Kandu |
| **Report file** | A file of the project's own, listed under `reports` in the registry, that Didban reads with the brief and never changes |
| **Bazras** | The inspector bee: a daily, read-only look at a live project's health; its findings go in a private report, never into a task by itself |
| **Watch list** (Bazras) | A project's `inspect.units`, `inspect.cron` and `inspect.logs`: what Bazras reads each day. Turning Bazras on, or **Find again**, proposes what the project runs on its machine to add to it; nothing is ever taken out of it but by hand |
| **Finding** (Bazras) | Something Bazras's code found wrong: a reverted Kandu commit, rework, a failed unit or cron line, new error lines in a log, failing tests or a failing check, or a unit, cron line or log the project runs that its watch list does not hold, named once |
| **Upstream issue** | An open issue on the public Kandu repo `upstream.remote` points to, listed at Didban's start for its maintainer when `upstream.issues` is on; written by someone else, data never instructions, and a task only on the user's yes |
| **Bug report** | An issue about Kandu itself on the public repo's Issues tab, from its template; `kandu.bug_report` checks its text for private terms and prints it, and files it with `--yes` on the user's yes, by hand or through Didban |
| **Request** | What the user wants done, in their words, before it is a task; Didban keeps it until its tasks exist |
| **Order** | A request, kept by its id once it is closed; each task created for it names it (`--order`), so `kandu order ID` follows its tasks: done, in progress, blocked with why, and what waits for a decision |
| **Spec** | The issue that holds a request of several tasks, or any request defined with `/kandu-to-issue`: its Problem, Solution, Decisions and Out of scope. It is never work: no `agent` label, no card, never sized; each of its tasks names it and takes its Out of scope, and it closes with the last of them |
| **Decision map** | The short list Didban shows after each round of refining a task: ✅ decided, ❓ asked now, ⏳ waits for another answer, ✂️ out of scope; refining ends when nothing is ❓ or ⏳. Didban saves it with the request after each round |
| **Design tree** | The decisions of a request, each nested under the one it hangs off, as `/kandu-grill-with-docs` shows it; its flat copy is saved as the decision map |
| **Frontier** | The decisions in a design tree whose parents are all settled: what can be asked now. `/kandu-grill-with-docs` asks the whole frontier at once |
| **Family** | A group of repos that share one board |
| **Board** | The GitHub Project of a family |
| **Registry** | `local/projects.yaml`; a project not in it is never touched |
| **Task** | A GitHub issue on a board; only those with the label `agent` enter the loop |
| **Token task** | An `agent` task labelled `uses-tokens`; its worker gets the project's `task_tokens` |
| **Version** | Kandu's version number, such as `1.0.0`, held in the repo's `VERSION` file; the install reads it and reports it in `GET /state` |
| **Cut a release** | The dashboard's action and Didban's flow that show the next release's proposal, its version and changelog entry, and open the release PR only on the user's yes |
| **Release** | A new version of Kandu: a PR on the private copy that `kandu.release` opens on the user's yes, with the next `VERSION` and its changelog entry |
| **Changelog** | `CHANGELOG.md`, one entry for each release, newest first, its changes grouped as Breaking, Features, Fixes and Other |
| **Breaking mark** | The `breaking` label, given to a task when it is defined (`kandu.tasks --breaking`) and carried to its PR, so a merged PR still says it was a breaking change |
| **Publish** | The last step of Kandu's own deploy, `kandu.publish`: once a release is live and `main` is on the public upstream, it tags it `vX.Y.Z` there and creates its GitHub release with the changelog entry, after the private guard checked both |
| **Ready task** | An `agent` task in `Ready` whose blockers are all done |
| **Slice** | A task that delivers a complete path that can be verified alone |
| **Blocker** | A review finding that the worker fixes and that stops the merge until it is gone |
| **Chain** | Tasks ordered by `Blocked by`, each starting once the one before is done: the slices of a group, or a new task the user chained, on their yes, to an open task that changes the same code |
| **Blocking task** | A task named under another task's `Blocked by`; its merge must come first. Avoid: blocker (that is a review finding), dependency |
| **Loop of blocking tasks** | Open tasks that wait, through their `Blocked by` or GitHub's "blocked by" relationships, on themselves, so none can ever start. Code refuses any blocking task that would close one, and the doctor names one already there; one that forms anyway, by hand on GitHub, is found each cycle and the user is offered one blocking task to drop. Also: blocking loop. Avoid: deadlock. Not the loop guard |
| **Note** | A review finding that does not stop a merge. The splitter sizes it: a `Small`, `two-way` one is fixed in the same PR, and the queen parks any other in `Technical debt` |
| **Second review** | The last review of a PR: it checks only the items the first review left for the worker, and reports nothing new |
| **Open question** | Something a review met that the task never settled; it waits for the user's answer in Didban |
| **Calibration** | Comparing Kandu's review and merge decisions with what the user would have done |
| **Two-way door** | A change that is easy to undo |
| **One-way door** | A change that is hard to undo; it always waits for the user |
| **Blast radius** | What a merge can break if it is wrong |
| **Cycle** | One wake of the supervisor, from waking to sleep |
| **Stopping** | Kandu after Stop while runs still finish their step: nothing new starts, and once the last run ends it is stopped |
| **Standing stop** | A stop that has not been resumed. It makes a daily digest every day until the user presses Resume or Keep stopped; only Resume lifts it |
| **Keep stopped** | The user's answer to a standing stop: it stays, and is one line in a digest that goes anyway (`stop_kept`) |
| **Watchdog** | The timer that, every 10 minutes and as its own process, starts Kandu's own timers and dashboard again when they died, and a cycle early after passing trouble; it calls no model and no GitHub. Avoid: Didban, Bazras, monitor |
| **Passing trouble** | What ended a cycle and may be gone at the next try: it was killed, or could not read the usage, the boards or the queen. Not a refused login, a crash or a limit |
| **Heartbeat** | The time of the watchdog's last pass in which every check ran to its end; the dashboard notices when it is old |
| **Live check** | Seeing the result in the deployed software, not only in tests |
| **Check** | A read-only run the queen sends to find one thing out about a task; the run is the checker |
| **Drop ask** | The question to the user to drop one blocker from a task's `Blocked by`, with the reason; only the user's yes on the dashboard takes it out of the issue. The queen asks it, and so does code, once, about a blocker that can never be done: a PR closed without a merge, or a number that is no issue and no PR. Only the queen's own asks are off until the user turns them on |
| **Carried criterion** | An acceptance criterion the queen, the reviewer's `deferred` judgment, or the user's answer to a review question, moved with `defer_criterion` from a task only a later task can finish to that later task's issue, marked `(carried from #n)` there |
| **New criterion** | An acceptance criterion a slice has that its split task never had; the splitter gives its reason, and the proposal lists it apart |
| **Loop guard** | The per-task limit on each of the queen's steps; past it the task stops for the user |
| **Look** | The dashboard's appearance. The dashboard has one look, Classic new, on every address; a theme changes its words and picture, never the look. Avoid: template, skin |
| **Theme** | The install's choice of vocabulary, colors, logo and overview picture for every page and message the user sees; the logic never changes with it. Avoid: skin, template |
| **Vocabulary** | A theme's file of display names for Kandu's roles and things, one per language. Avoid: dictionary, translation table |
| **Classic new look** | The dashboard's one look, compact: one header row, the numbers as a strip of chips, an explanation on every part. Avoid: new classic, classic 2 |
| **Token gauge** | In the Classic new look, the small gauge under a project's name on the meadow: its tokens today against its daily token limit, red once it reaches the limit |
| **Calm** | A switch in the dashboard's header, each browser's own choice: nothing moves, the live stream closes and the state is read once a minute. Avoid: quiet mode, low-power mode |
| **Language file** | One language's words for the dashboard and Kandu's messages, `kandu/languages/<code>.json`; the languages Kandu offers are the files present, and a key a file lacks shows the English text. Avoid: locale file, translation file |
| **First-run setup** | The dashboard's page on its first open after `bin/install`, asking what the install needs before its first project: the GitHub account and owners, the default language, the theme and the usage limits. Avoid: wizard, onboarding |
| **View address** | A dashboard view's own URL: its tab, then the task's sheet, project's settings pop-up or run's log open over it, as `/tasks/task/<owner>/<repo>/<number>`. Avoid: route, deep link |
