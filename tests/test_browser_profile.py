"""A browser test's Chrome profile is removed cleanly (#233): each driver waits for its browser to exit before it
exits, on success and on failure, and the test removes the profile even when a late write lands in it."""
import os
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from tests.test_looks import NODE, ROOT, chrome_profile, remove_profile

# A browser that ignores the polite stop, as a busy Chrome can for a while; it says its pid and lives a minute.
STUBBORN = """
process.on("SIGTERM", () => {});
console.log(process.pid);
setTimeout(() => {}, 60000);
"""
# A driver as each drive_*.js is: it starts the browser, then ends through the shared stop on success or failure.
DRIVER = """
const {spawn} = require("child_process");
const browser = spawn(process.execPath, ["-e", %s], {stdio: ["ignore", "pipe", "ignore"]});
const {stop, fail} = require(%s)(browser);
browser.stdout.once("data", pid => {
  require("fs").writeFileSync(process.argv[2], String(pid).trim());
  if (process.argv[3] === "fail") fail("the page broke"); else stop(0);
});
"""


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie is gone for the profile's sake: it holds no files.
    stat = Path(f"/proc/{pid}/stat")
    return not (stat.exists() and stat.read_text().split(") ")[-1].startswith("Z"))


@unittest.skipUnless(NODE, "needs node")
class DriverStopTest(unittest.TestCase):
    def drive(self, path):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "pid"
            script = DRIVER % (repr(STUBBORN), repr(str(ROOT / "tests" / "browser_stop.js")))
            start = time.monotonic()
            done = subprocess.run([NODE, "-", str(pidfile), path], input=script, capture_output=True, text=True,
                                  timeout=30)
            took = time.monotonic() - start
            pid = int(pidfile.read_text())
        self.addCleanup(lambda: alive(pid) and os.kill(pid, signal.SIGKILL))
        return done, pid, took

    def test_a_driver_that_succeeds_exits_only_after_its_browser(self):
        done, pid, took = self.drive("ok")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(alive(pid), "the browser outlived the driver")
        self.assertLess(took, 10)

    def test_a_driver_that_fails_exits_only_after_its_browser_and_says_why(self):
        done, pid, took = self.drive("fail")
        self.assertEqual(done.returncode, 1)
        self.assertIn("the page broke", done.stderr)
        self.assertFalse(alive(pid), "the browser outlived the driver")
        self.assertLess(took, 10)


class RemoveProfileTest(unittest.TestCase):
    def test_a_file_written_while_the_profile_is_removed_does_not_stop_the_removal(self):
        profile = tempfile.mkdtemp()
        for n in range(200):
            (Path(profile) / f"cache-{n}").write_text("x")
        stop = threading.Event()

        def late_writer():  # as a Chrome helper still flushing its cache
            n = 0
            while not stop.is_set() and n < 400:
                try:
                    (Path(profile) / f"late-{n}").write_text("x")
                except OSError:
                    pass
                n += 1
                time.sleep(0.002)
        writer = threading.Thread(target=late_writer)
        writer.start()
        try:
            remove_profile(profile)
        finally:
            stop.set()
            writer.join()
        self.assertFalse(Path(profile).exists())

    def test_a_profile_is_gone_after_the_block_even_when_the_block_fails(self):
        with self.assertRaises(RuntimeError):
            with chrome_profile() as profile:
                (Path(profile) / "Default").mkdir()
                raise RuntimeError("the driver broke")
        self.assertFalse(Path(profile).exists())


if __name__ == "__main__":
    unittest.main()
