# A run's temporary folder and the socket path limit

## What happened
The merge gate ran the tests on one PR head twice. Both runs failed the same 24 tests, and none came from the PR.

- 22 browser tests: Chrome stopped with
  `FATAL:process_singleton_posix.cc: Socket path too long: <run folder>/com.google.Chrome.XXXXXX/SingletonSocket`.
- 2 subtests of the job check test in `tests/test_handoff.py`: it looked for write words such as `merge` and
  `close` in each allowed rule, the install's folder included. A checkout whose folder name held `merged` or
  `closed` failed it.

The same head passed every test from a short path.

## Cause
With `run_tmp: true`, each run gets its own temporary folder under the machine's `run_tmp_dir`, and Kandu sets
`TMPDIR` to it. `Host.run_folder` in `kandu/runner.py` named that folder after the whole systemd unit:
`kandu-<run id>-<8 hex>`, 38 characters such as `kandu-r-20261210154453-1592b3-f0e0ed3c`.

Chrome puts a Unix socket about 41 bytes under `TMPDIR`. Linux refuses a socket path longer than 107 bytes
(108 with the closing NUL). So the base folder could be at most about 27 characters once `~` is expanded.
`/home/<user>/kandu-tmp` fits. `/home/<user>/.cache/kandu-tmp` does not: the path reaches 109 bytes, and every
browser test fails in every merge gate on that machine.

## Fix
- `Host.run_folder` names the folder `kandu-<the unit's 8 hex>`, 14 characters. The stale cleanup in
  `Host.in_run_folder` still finds it by `kandu-*`. The base folder can now be about 51 characters long.
- The job check test removes the install's folder from a rule before it looks for write words.

Test: `test_the_folder_name_stays_short_however_long_the_run_id` in `tests/test_runner.py`.

## Keep in mind
Any program that makes a Unix socket under `TMPDIR` has the same limit. Keep `run_tmp_dir` short: a base folder
longer than about 50 characters brings the failure back.
