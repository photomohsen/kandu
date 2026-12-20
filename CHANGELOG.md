# Changelog

## 3.0.0 - 2026-12-19

### Breaking
- Close every MCP path that makes a task without review while orders are reviewed (#326)

### Features
- MCP orders keep a caller and a stage behind mcp.order_review (#319)
- Each MCP order starts a headless review run of its own, with every permission but the paths that skip review (#320)
- The MCP caller answers an order's questions, and its own review run goes on (#321)
- An MCP order's review shows its final text, and the caller's yes creates its tasks (#322)
- Every MCP order is kept in its stage, and the dashboard and Didban show the open ones (#323)
- An MCP caller lists its own open orders and withdraws one before its yes (#324)
- Name an MCP order left waiting for its caller over 7 days once on Telegram (#325)

### Other
- MCP: drop split and hold decisions whose task closed, and take back ids written <REDACTED>
- Merge pull request #304 from 25mordad/fix/mcp-stale-splits-redacted-ids
- Handoff: open a session claude can start from an MCP call, and say when it ends at once
- Merge pull request #305 from 25mordad/fix/handoff-claude-on-path
- Didban starts at once: list parked tasks from the copy, and read the log once for waiting splits
- Merge pull request #306 from 25mordad/fix/didban-fast-start

## 2.5.1 - 2026-12-17

**Update required:** this release fixes bugs in earlier versions.

### Fixes
- Fixes from a critical review: cut-off runs, cycle deadline, forbidden areas, queen and sync cost (#302)

## 2.5.0 - 2026-12-16

### Features
- Bug fixes reach other installs: required-update badge and auto release of fixes (#300)

## 2.4.0 - 2026-12-16

### Features
- Let the queen move a criterion only a later task can meet (#292)
- Let the user's answer move a criterion to a later task (#294)
- Make each slice criterion name where it comes from (#296)

### Fixes
- Refuse any blocker that would close a loop (#295)
- Let the reviewer defer a criterion to a task that waits on this one (#297)
- Bound review rounds: carry a review over a clean base merge, review a resolved merge alone, cap a PR's reviews (#298)

## 2.3.0 - 2026-12-16

### Features
- A project watched by another system gets no chat messages about its tasks (#246)
- The limits dialog sets today's own limit while the weekly pace is on (#251)
- One kandu command with read-only tools in JSON (#270)
- Follow an order: its tasks, how far each got, and what waits for a decision (#274)
- Write tools in the kandu command: orders, tasks and answers, with idempotency keys and propose-then-confirm (#275)
- The usage-limit message names the limit and when it ends (#278)
- Write tools for the board's yeses: splits, held tasks, send back and drop blocker (#277)
- Write tools for release, project removal, bug reports, upstream issues and hand-offs (#279)
- Write the merge yes tool: approve_merge (#287)
- Review a head again when its issue's criteria change (#289)
- Serve the kandu tools over MCP, one SSH key per caller, with a guide for outside systems (#290)

### Fixes
- kandu.doctor checks boards from the board copy; --live reads each board from GitHub once (#247) (#248)
- A waiting task whose issue the user closes ends by itself, with its questions (#259)
- A task folder whose unfinished merge git refuses to cancel is cleaned when nothing would be lost (#271)
- A queen's step ends as failed when Kandu's tries for it run out (#272)
- The queen's rework on a conflicting PR merges the base first (#273)
- Clicking a failed Kanduban opens a new one (#276)
- Send back after a second review buys one more round (#291)

### Other
- README: status is in daily use; weekly pace; Windows not supported yet; fix list numbering

## 2.2.0 - 2026-12-12

### Features
- Give the queen her issues, PRs and last run results in her prompt (#168)
- Run the queen in one turn with no tools (#184)
- Run a head's tests once before review and give the reviewer the result (#190)
- Move the shared dashboard tests onto Classic new (#191)
- Let the merge gate use the head's test run from before review (#194)
- Serve only Classic new and remove Kandu Clean and Classic (#192)
- Install Kandu on Linux with one command: bin/install (#195)
- Remove the default-look setting and its API (#193)
- Change Kandu's install-wide options from the settings tab (#198)
- Change a project's rules, secret location, reports and Bazras checks from its settings pop-up (#199)
- Edit and remove a machine in the settings tab (#197)
- Move the dashboard's and messages' text to one file per language (#196)
- Change a project's test and setup commands, deploy, allowed tools and run_local from its settings pop-up (#200)
- Themes with their own vocabulary, and the Hive theme (#201)
- Change where and how a project runs from its settings pop-up (#202)
- The Plain theme: Kandu with no metaphor, in English and Persian (#204)
- Telegram messages and dashboard sessions use the theme's names (#205)
- The Construction theme: Kandu as a building site, with a 2.5D site plan (#206)
- Choose the theme and the default language in the settings tab (#203)
- First-run setup on the dashboard's first open after bin/install (#207)
- Turning Bazras on proposes what the project runs: its units, cron lines and logs (#211)
- A per-project setting to work one task at a time until merged (#218)
- Defining a task proposes a chain when it changes the same code as an open one (#220)
- Didban lists new issues from the public Kandu repo, and one becomes a task only on the user's yes (#231)
- Bug reports go to the public repo's Issues tab: template, README, and a dry-run report command (#234)
- File a bug report upstream on --yes, and have Didban offer it (#235)
- Didban offers to close an upstream issue once the task made from it is done (#225) (#237)

### Fixes
- A deploy pull waits for a busy live copy, and logs git's whole message (#209)
- A task waits to start until its blockers are done (#217)
- Never size a closed task, and move its Backlog or Ready card to Done (#219)
- A run's temporary folder is named kandu-<8 hex>, so a socket under it fits Linux's 107-byte limit (#228)
- Every other browser test waits for Chrome to exit and removes its profile reliably (#236)
- The gh meter passes over other copies of itself, so the release command no longer times out (#243)
- The theme browser tests count tasks only once the board has drawn, or fail saying so (#242)
- The upgrade-notice browser test waits for Chrome to exit before removing its profile (#232)
- The theme browser tests leave the upgrade notice's changelog out of the other-theme word check (#244)

## 2.1.0 - 2026-12-05

### Features
- Agents start lean: only their role's tools, no CLAUDE.md, memory, MCP or skills (#162)

## 2.0.0 - 2026-12-05

### Breaking
- Relicense Kandu under PolyForm Noncommercial 1.0.0 (#148)

### Features
- Show a dismissible "Kandu was upgraded" notice with the new version's changelog (#125)
- Give a task's spec to its worker, reviewers and splitter (#132)
- Name the source and cover every decision when defining tasks (#131)
- Give a run a read-only copy of a reference from another project's repo (#133)
- Mark a project "main is red" and hold it until main passes (#142)
- Bring main into the PRs that waited on a red main once it passes (#146)
- Didban recommends from the project's own cases, not from habit (#153)
- Workers name a clash between the issue and the project, and the review asks (#154)
- Archive a project: a soft delete short of removing it (#155)
- Weekly pace: spread the weekly limit over Claude's week (#156)
- Weekly limit: 50% when kandu.yaml names none (#157)

### Fixes
- Never kill a working session because its link scrolled off the screen (#130)
- Test a failed head once more in the merge gate, then wait (#145)
- Run one merge test at a time for each project (#144)
- Show a PR waiting on failed tests, with a "test again" control (#143)
- Show Bazras's judge why a unit failed, and tell it to run one command per call (#151)
- Release: take a PR's kind from its label, skip the last release's commits (#158)

### Other
- Let the version test accept any release from 1.0.0 on
- Open the test browser without the system keyring
- Merge pull request #134 from 25mordad/fix/version-test
- Bazras: one finding per commit that changed again what Kandu changed (#152)

## 1.1.0 - 2026-11-21

### Features
- Add python -m kandu.release to propose and open a release PR (#109)
- Add «Cut a release» to the dashboard and teach Didban (#110)
- Tag and publish a merged release on the public upstream after the deploy (#111)
- Show the install's version in every look's header, and whether it is the latest (#103)
- Choose the model per project and role (#119)
- Give each run its own temporary folder on the machine's disk, removed when the run ends (#121)

### Fixes
- Pick up a task whose local branch is ahead of its PR head, and stop clearly on drift (#115)
- Settle a drifted task branch on pickup without losing commits (#116)

### Other
- Zanbourdar reports before waiting on a later done-condition (#118)
