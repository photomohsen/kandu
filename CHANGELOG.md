# Changelog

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
