# State files

Kandu keeps its runtime record in `state/` (gitignored, readable only by its user). This format is part of the integration interface (DESIGN §7). A change that breaks it raises `v`.

```
state/
  current.json            what is happening now
  bazras.json             the project Bazras is looking at, only while it looks
  events/2026-10-30.jsonl what happened that day, one JSON event per line
  requests/<id>.json      what the user asked for; closed, it stays as an order, with `closed` and no map. A reviewed
                          order also holds `caller`, `owner: review`, its `stage`, `placed_at` and `stage_at` (when it was placed
                          and entered its stage) and its run's token, `run`; it is never deleted; once
                          its run ended, the `session` a reply resumes; once replied to, `replies` (how many) and,
                          until its run takes them, the caller's answers, `reply`; once its caller said yes,
                          `approved` (the final text's fingerprint) and `created`, each issue made for it so far
                          (`place`, 0 the spec, `id`, `url`, `title`, `placed` once on the board)
  tool-keys/<hash>.json   one idempotency key of a caller of the kandu command: its tool, a hash of its input, and its result
  didban/<session>.json   what one Didban session spent and did
  flights/<key>.json      a session opened from the dashboard: its link, with its tmux socket and prompt beside it
  flown/<session>.json    what one free flight, Zanbourdar or Kanduban session spent and did, after it ended
  zanbourdar-reports/*.txt  a report of Zanbourdar's for Didban's next start, forgotten once it is shown
  gh/2026-11-03.jsonl     each gh call Kandu and its agents made that day, and samples of GitHub's limit
  renames.json            each project rename, oldest first: `old`, `new` and `at`
  watchdog-heartbeat      when the watchdog last ran every check to its end
  watchdog.json           what the watchdog's next pass must know of the last one
```

## Rules
- The event log is append-only, and nothing is ever edited. Reports such as tokens by day are computed from it.
- A renamed project keeps its history: an event whose `project` is a rename's `old`, written at or before its `at`, is read with its `new` name, each rename in turn. The file in `events/` keeps the name it was written with.
- Each event type has a fixed set of fields, enforced in `kandu/state.py`. The values are not inspected, so a caller must never pass a task's text, command output, a prompt or a secret.
- Timestamps are ISO 8601 with the machine's offset. A day's file is that machine's local date.
- A reader splits lines on `\n` only, and skips any line that does not parse: a crash can cut one off. The next event starts on a new line.

## Common fields

| Field | Meaning |
|---|---|
| `v` | format version, currently `1` |
| `ts` | time of the event |
| `type` | one of the types below |

`task` is `owner/repo#number` and `project` is the name in the registry. Both are `null` on a `run_finished` of the supervisor that belongs to no task; reports count such a run under `no_task`.

## Event types

| Type | Fields |
|---|---|
| `supervisor_woke` | none |
| `supervisor_slept` | `reason`, `next_wake`, `limit_ends`: when the limit the sleep is for ends, as an ISO time: Claude's reset of the 5-hour or weekly usage, the start of the weekly pace's next day, or local midnight for the queen's daily token limit; `null` when the sleep is for no limit or its end is not known. Events written before it have no `limit_ends` |
| `queen_decided` | `task`, `project`, `action`, `note`; `bring_base: true` only on a `rework` that orders the base merged in first |
| `notes_sized` | `task`, `project`, `run_id`, `head_sha`, `notes` |
| `debt_reported` | `task`, `project`, `finding`, `title`, `body`, `size`, `reason` |
| `debt_parked` | `task`, `project`, `finding`, `url`, `note` |
| `queen_finished` | `run_id`, `brief`, `backlog`, `by_hand`, `splits`: each split proposal she was shown, as `task@version` |
| `queen_held` | `run_id`, `brief`, `decisions`, `backlog`, `by_hand`, `splits`: a look of hers that ended after the user pressed Stop; its decisions are carried out, and her `queen_finished` recorded, on the first cycle after the resume |
| `queen_step_done` | `task`, `project`, `action`, `decided`, `result`, `summary`, `head_sha`, `run_id` |
| `queen_opened` | `task`, `project`, `url` |
| `loop_stopped` | `task`, `project`, `action`, `reason` |
| `queen_refused` | `task`, `project`, `action`, `head_sha`, `reason` |
| `task_picked` | `task`, `project` |
| `task_placed` | + `machine`: the task's worktree was made there, on a project with a `fallback`; the task stays on that machine |
| `phase_changed` | `task`, `project`, `phase` |
| `decision` | `task`, `project`, `decision`, `reason` |
| `merge_held` | `task`, `project`, `head_sha`, `blockers`: recorded after a `merge_waits` decision whose only reasons are open blockers |
| `worker_pushed` | `task`, `project`, `branch`, `pr_title`, `pr_body`: a first run's worker pushed its branch, saved before Kandu opens the PR, so a PR GitHub refused for a moment opens in a later cycle with no new worker |
| `run_finished` | `task`, `project`, `run_id`, `role`, `models`, `duration_ms`, `is_error` |
| `review_finished` | `task`, `project`, `run_id`, `round`, `head_sha`, `findings`, `blockers`, `door`, `criteria_met`, `wait_for_user`, `user_brief` |
| `user_approved` | `task`, `project`, `head_sha` |
| `user_resumed` | `task`, `project`, `to` |
| `queen_approved` | `task`, `project`, `head_sha`, `note` |
| `queen_accepted_split` | `task`, `project`, `children`, `note`: her reason |
| `copy_not_read` | `detail` |
| `cleaned` | `task`, `project`, `what`, `target`: after the task's merge, or by the sweep once its issue is closed (DESIGN §4), one removal: `what` is `folder` (`target` is its name under `<copy>.kandu-worktrees`), `branch` (the local `kandu/` branch) or `remote_branch` (that branch on GitHub) |
| `clean_kept` | `task`, `project`, `what`, `target`, `reason`: after the task's merge, or in the sweep, a folder or branch stayed, because it holds uncommitted changes or work found neither in the merged PR nor on GitHub; the sweep logs each folder once for each reason; the task's page shows it |
| `folder_swept` | `project`, `repo`, `target`, `outcome`: the sweep and a folder that is no task's, a Kanduban's or a shared checker's checkout under `<copy>.kandu-worktrees`: `outcome` is `removed`, or why it stays, logged once for each reason |
| `clean_finished` | `task`, `project`, `pr`: the cleanup after this PR's merge is done; it is not looked at again |
| `priority_raised` | `task`, `project` |
| `task_sized` | `task`, `project`, `run_id`, `size`, `files`, `door`, `criteria`, `slices` |
| `slice_created` | `task`, `project`, `parent` |
| `task_split` | `task`, `project`, `children` |
| `blocker_drop_asked` | `task`, `project`, `blocker`, `reason`: the queen, or code for a blocker that can never be done (a PR closed without a merge, or no issue and no PR), asks the user to drop this blocker from the task's issue; nothing changes until the user says yes |
| `blocker_kept` | `task`, `project`, `blocker`: the user said no, the blocker stays, and it is not asked about again on that task |
| `blocker_dropped` | `task`, `project`, `blocker`: the user said yes, and the blocker left the issue's `## Blocked by` |
| `blocker_rewritten` | `task`, `project`, `old`, `new`, `when` (`split` or `defined`) |
| `split_declined` | `task`, `project` |
| `task_held` | `task`, `project`, `areas`, `reason` |
| `hold_released` | `task`, `project` |
| `question_answered` | `task`, `project`, `head_sha`, `question`, `answer` |
| `notification_sent` | `kind`, `key`, `text`. The queen's question on a task has the key `queen_asks:<task>`; it is sent again only after a `user_approved`, `question_answered` or `user_resumed` of that task |
| `notification_failed` | `kind`, `key`, `reason` |
| `notification_held` | `kind`, `key`, `message`: the day's `notify.max_texts_per_day` was reached, so this message was not sent; the next digest counts it (`message` names the message, never its words) |
| `stop_kept` | `since`: the user chose to keep the stop that began then (the time of `state/stopped`), so no digest goes only to show it; a later stop needs its own |
| `digest_skipped` | `day`: nothing waited for the user at `notify.digest_at`, or only a kept stop or a paused project stood, and no stopped unit was to be named, so no digest went that day. A digest that went is a `notification_sent` of kind `digest`, key `digest:<day>` |
| `unit_started` | `unit`, `why` (`failed`, `never ran`, `no answer` or `late digest`): the watchdog started, or restarted, one of Kandu's own units; three in 24 hours is the limit |
| `unit_given_up` | `unit`, `why`: the unit needed a start past that limit, so the watchdog stopped trying; the user hears once |
| `unit_stopped` | `unit`: an enabled unit that a person stopped; the next digest names it once |
| `unit_clear` | `unit`: a unit given up or stopped runs well again, or is no longer enabled |
| `cycle_killed` | `invocation`, `systemd`'s id of that start: it ended the cycle at its time limit or for want of memory, so the cycle left no `supervisor_slept` |
| `cycle_retried` | `since`, `after` (10, 20 or 40): the watchdog started a cycle early, at least so many minutes after the passing trouble began; 12 in 24 hours is the limit |
| `config_broken` | `problems`: how many problems keep the config from loading, as the watchdog first saw it; never their words. The text to the user has the key `config_broken` and goes once until `config_loads` |
| `config_loads` | none: the config loads again |
| `watchdog_started` | `since`: the dashboard started the timer of a watchdog whose last heartbeat was then (null: never), once per silence |
| `watchdog_silent` | `since`, `timer_on`: the watchdog stayed silent after that start, or its timer is off (`timer_on` false); the user hears once per silence |
| `project_paused` | `project` |
| `project_resumed` | `project` |
| `machine_down` | `machine`, `since`: the machine stopped answering; an outage starts |
| `machine_unreachable` | `machine`, `since`, `waiting`: the outage has lasted `supervisor.unreachable_alert_hours` while `waiting` tasks wait for it; once per outage, and the user hears |
| `machine_up` | `machine`, `since`, `told`: it answers again and the outage that began at `since` ends; `told` says whether the user heard of it, and then hears of its end |
| `project_added` | `project`: the user added a project from the dashboard's form |
| `project_removed` | `project`: the user took a project out of Kandu, from the dashboard or with `kandu.remove` |
| `project_renamed` | `old`, `new`: the user gave a project a new name in its settings pop-up; earlier events are read under `new` (see Rules) |
| `machine_added` | `machine`: the user added a machine from the dashboard's form |
| `machine_changed` | `machine`, `ssh`, `always_on`: the user changed a machine's SSH alias or whether it is always on, from the settings tab; each holds its new value |
| `machine_removed` | `machine`: the user removed a machine from the settings tab |
| `project_setting_changed` | `project`, `setting`, `old`, `new`: the user changed a project's setting in the dashboard's settings section; `old` is what it was, from the state or else the registry. `priority`, `daily_token_limit`, `auto_merge` and `frozen` are written in the registry |
| `project_field_changed` | `project`, `field`, `new`: the user changed one of the project's fields in `projects.yaml` from its settings pop-up (DESIGN §1B), its place among them (`machine`, `path`, `run`, `repos`, `board`, `family`, `description`), or lifted a pause written there (`paused`, false); `new` is the value as written, never a secret value |
| `project_rules_changed` | `project`, `field`: the user changed `repo_rules` or `queen_rules` from its settings pop-up; the text is never logged |
| `project_command_changed` | `project`, `field`: the user changed `test`, `setup_command`, `deploy_command` or `run_local` from its settings pop-up; the command is never logged |
| `pace_changed` | `old`, `new`: the user changed `wake_every_minutes` or `max_cycle_minutes` in the dashboard; each holds both values |
| `project_setting_carried` | `project`, `setting`, `value`: the first cycle after a setting came set it in the state, once, for a project the install already had, so it keeps its earlier behaviour (`queen_answers_one_way`, true) |
| `limits_changed` | `session`, `week` |
| `drop_blockers_changed` | `enabled`: the user let the queen ask to drop a blocker, or stopped her, from the dashboard |
| `notify_changed` | `events`: the kinds of news Kandu sends, as the user chose them from the dashboard |
| `telegram_changed` | `what`: `token`, `chat` or `buttons`, which the user set from the dashboard; never the value |
| `telegram_pressed` | `action` (`a` approve, `y` sure, `n` cancel), `task` and `result` (`asked`, `approved`, `changed`, `refused`, `cancelled`, `no_pr`, `off`, `not_your_chat`, `too_long`, `unknown`): a button pressed in Telegram |
| `requests_shown_changed` | `enabled`: the user showed the open requests on the dashboard, or hid them |
| `clean_merged_changed` | `enabled`: the user turned the cleanup after a merge on or off from the dashboard |
| `setting_changed` | `setting`, `old`, `new`: the user changed an install-wide option in `kandu.yaml` from the settings tab, by its key, such as `github.sync_every_minutes`; never a secret, as none of them is one |
| `first_run_setup_done` | `settings`: the dashboard's first-run setup wrote its answers in `kandu.yaml`, by key: `github.account`, `github.owners`, `language`, `dashboard.theme` and the two usage limits; never a secret |
| `run_tmp_changed` | `machine`, `enabled`, `folder`: the user turned a machine's run temporary folder on or off, or set its folder, from the dashboard |
| `pr_test_output` | `code`: Kandu ran the project's `test` on the pushed branch and wrote the PR body's `pr_test_output` section; the run's exit code |
| `reference_copy_changed` | `enabled`: the user turned the read-only copy of a task's reference on or off from the dashboard |
| `reference_copied` | task, project, `repos` (the repos copied), `paths` (how many): a run was given a read-only copy of a reference |
| `reference_note` | task, project, `note`: why a reference was not, or not wholly, copied; also said once on the task's issue |
| `parallel_changed` | `total` (or null), `projects`: name → number, for those changed |
| `kandu_restarted` | none |
| `wake_requested` | none |
| `group_closed` | `task`, `project` |
| `spec_created` | `task`, `project`: `task` is the spec issue |
| `spec_named` | `task`, `project`, `spec`: the task was created as part of this spec |
| `task_ordered` | `task`, `project`, `order`: the task was created for this order, a request by its id |
| `tool_called` | `tool`, `caller`, `target`: a write tool of the `kandu` command changed something, for this caller; `target` is the order, task or project it changed |
| `order_review_started` | `order`, `caller`, `run_id`: a reviewed order's review run started |
| `order_review_ended` | `order`, `run_id`, `stage`, `reason`: the order's stage once its review run ended, or once Kandu refused to start one (`run_id` null); `reason` says why Kandu set `error`, else null |
| `order_approved` | `order`, `caller`, `fingerprint`: the caller said yes to this version of its order's final text |
| `order_done` | `order`, `caller`, `issues`: every issue of the order's final text exists, and the order closed with stage `done` |
| `order_left_waiting` | `order`, `caller`, `stage`, `since`: with `mcp.tell_waiting_orders` on, the open order has waited for its caller in this stage since `since`, over 7 days; logged once an order, and told once |
| `order_withdrawn` | `order`, `caller`, `stage`: the order's caller took it back before its yes, from this stage; it closed with stage `withdrawn`, and nothing was created |
| `order_needs_owner` | `order`, `caller`, `reason`: the order's stage is an error only the owner can fix (`fixed_by: owner`), set by its run or by Kandu; `reason` is its line |
| `order_replied` | `order`, `caller`: the caller answered its order's questions with `order_reply`, and the order's review run goes on; with the next `order_review_ended` of a run, it times a reply's step for `check_after_seconds` |
| `mcp_called` | `tool`, `caller`, `outcome`: a caller called a tool through `kandu mcp`; `outcome` is `ok` or `refused`, and `tool` is `unknown` for a name that is no tool. What the call sent is never written |
| `spec_closed` | `task`, `project`: the last task that names the spec closed, so the spec did too |
| `deployed` | `task`, `project`, `run_id` |
| `project_checked` | `project`, `passed`, `detail` |
| `main_tested` | `project`, `repo`, `commit`, `run` (1 or 2), `passed`, `failing`: one run of the project's tests on a `main` commit, with the failing tests' names the run's log gave; at most two for a commit |
| `main_red` | `project`, `repo`, `commit`, `failing`, `since`: two runs on this commit failed, so merges wait and no new task starts; `since` is when the red began and stays through later red commits, so the user hears once |
| `main_green` | `project`, `repo`, `commit`: a commit passed after a red one, so the project is no longer red |
| `base_missing` | `project`, `branch`, `repos`: the base branch the project names is not on GitHub in these repos, so none of its tasks starts; recorded when found missing, and again only when the branch or the repos change |
| `base_found` | `project`, `branch`: the missing base branch is on GitHub again, so the project's tasks start again |
| `main_fix_opened` | `project`, `repo`, `commit`, `task`, `url`: the one fix task of a red commit |
| `main_updated` | `project`, `repo`, `commit`, `task`: `main` was brought into a PR that waited on a red one |
| `check_skipped` | `project`, `machine` |
| `project_inspected` | `project`, `run_id`, `passed`, `findings`, `judged` |
| `inspect_changed` | `project`, `enabled`, `at` |
| `backup_made` | `copy`, `files`, `removed` |
| `backup_failed` | `reason` |
| `backup_changed` | `enabled`, `at`, `destination`, `keep` |
| `upstream_checked` | `remote`, `branch`, `behind`, `ahead`: the install's `main` counted against the upstream branch |
| `upstream_check_failed` | `remote`, `branch`, `reason`: git could not fetch or count; the reason holds no password |
| `release_read` | `repo`, `tag`, `url`: the upstream's newest release, read once a day for the header's version badge |
| `release_read_failed` | `repo`, `reason`: GitHub could not say, or the upstream has no release yet |
| `upgrade_read` | `version`: the user pressed «Mark as read» on the upgrade notice; the newest version it showed is read |
| `upstream_task_created` | `task`, `project`, `url`, `behind`: the one task "Bring in updates" made |
| `task_finished` | `task`, `project`, `outcome` |

`role` is `supervisor`, `queen`, `bazras`, `splitter`, `worker`, `reviewer` or `live_check`; a `bazras` run has no task, and its `project` is the one it looked at. `models` maps each model a run used to its tokens:

```json
{"v": 1, "ts": "2026-10-30T12:00:00+01:00", "type": "run_finished",
 "task": "acme-org/website#12", "project": "website", "run_id": "r-41",
 "role": "worker", "duration_ms": 94000, "is_error": false,
 "models": {"claude-sonnet-5-5": {"input": 2100, "output": 8400, "cache_read": 91000, "cache_creation": 12000}}}
```

The numbers come from `modelUsage` in the `result` event of `claude --output-format stream-json`.

`review_finished` is written for every review round, even with no findings. `findings` and `blockers` are counts, `round` starts at 1 and `door` is `two-way` or `one-way`. The text of a finding is not logged here. The merge gate reads this event, not the PR comment, because a worker uses the same account and could write one. `wait_for_user` holds the reviewer's one-line questions; `criteria` is a short hash of the issue's acceptance criteria as that review read them, or null in a review logged before Kandu kept one; `queen_refused` is code refusing the queen's yes to `head_sha`, with why; `project_checked` is the end-of-cycle check; `check_skipped` is one that did not run because the project's machine did not answer, before or during it. `project_inspected` is Bazras's daily look: `findings` is a count, `judged` says whether an agent judged them, and the report itself stays in `local/reports/bazras/`, never in the log; `log-offsets.json` there remembers how far each of the project's log files was read. `inspect_changed` is the user turning Bazras on or off for a project in the dashboard; `at` is null when the project takes `bazras.at`. `backup_made` is a daily backup (DESIGN §12): `copy` is the new copy's file name, `files` how many files it holds and `removed` the names of the old copies it removed. `backup_failed` holds a reason that names no file's content; no copy was made or removed. `backup_changed` is the user setting the backup in the dashboard.

## current.json
A snapshot, replaced atomically, so a reader never sees half a file.

| Field | Meaning |
|---|---|
| `v` | format version |
| `supervisor` | `awake`, `asleep` or `stopped` |
| `last_reason` | why the last cycle ended |
| `next_wake` | expected time of the next cycle, if the timer is on |
| `usage` | `{"session": percent, "week": percent}`, or `null` if not read |
| `workers` | one object per active task: `task`, `project`, `machine`, `phase`, `started` |
| `queen_run` | the run id of the queen while she is awake, otherwise null |
| `waiting_for_machine` | tasks whose machine was off in the last cycle |
| `unreachable_machines` | each machine that did not answer in the last cycle: `machine`, `since` (when its outage began) and the `tasks` that wait for it, to be sized or worked |

`phase` is `implement`, `review round N`, `sizing notes` or `fix round N`.

## gh/<day>.jsonl
`meter/gh` stands first on the PATH of Kandu, its agents, Didban and dashboard sessions. It runs the real `gh`, the first on the PATH that is no copy of the meter, and writes one line per call:

| Field | Meaning |
|---|---|
| `type` | `call` |
| `caller` | the process that ran it: `supervisor`, `dashboard`, `didban`, `flight-<key>`, … |
| `run` | the agent run it came from, if any; `run_finished` names its role and task |
| `call` | for a call Kandu's own code made, its id: a `cost` line with the same id says what it cost |
| `command` | the first two words, such as `pr view`; `api graphql` or `api rest` for `gh api` |
| `kind` | `graphql` or `rest`: the hourly limit it counts against |
| `exit` | the exit code of `gh` |

No other argument is kept. Kandu's own GraphQL queries ask GitHub what they cost, and a `cost` line keeps the answer: `call` and `points`. A call without one counts as one point, the least a call costs. The dashboard adds a `limit` line every five minutes with `graphql_used`, `graphql_reset`, `rest_used` and `rest_reset` as GitHub reports them, so points that no counted call explains came from outside Kandu. `.venv/bin/python -m kandu.ghmeter` shows a day's points by hour, caller and command.

## gh/backoff.json
Exists after GitHub refused a call for a rate limit, primary or secondary: `until` (Unix seconds), `why` (GitHub's answer, first line) and `refusals` (how many in a row). Until then no Kandu process calls GitHub, and the dashboard says when it tries again. `meter/gh` keeps it for every `gh` an agent runs too: during it, a call waits until `until` and then goes, and a rate-limit answer to an agent's call writes this file the same way. The wait is the reset GitHub gives for a spent limit; without one it is a minute, doubled with each refusal in a row, at most an hour. The first call that goes through removes the file.

## Other files
`state/stopped` exists while the user has stopped the supervisor: no run, merge, deploy or cycle starts, and each run at work finishes its step. The file is empty, and its own time is when the stop began. `state/paused/<project>` exists while the user has paused that project. `state/project-settings.json` maps a project's name to the settings the user chose in the dashboard, such as `{"website": {"split_approval": "user", "queen_answers_one_way": true}}`; one named there wins over the registry, and one not named there comes from it. `state/settings-carried` exists once the first cycle after `queen_answers_one_way` came has carried it (`project_setting_carried`), so it runs only once. `state/bazras.json` names the project Bazras is looking at, only while it looks, and `state/bazras.lock` is held during its run. `state/version-read` holds the newest version the user marked as read in the upgrade notice, such as `1.2.0`; without it, only the install's own version is unread. `state/clean-since` holds the time of the first cycle that had the cleanup after a merge; only a PR merged after it is cleaned up. `state/supervisor.lock` is held during a cycle, `state/split.lock` while a split is accepted. The full stream of each agent run is in `logs/<run_id>.jsonl`, readable only by Kandu's user, and is not part of this interface.
