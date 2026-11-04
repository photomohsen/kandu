import subprocess
import unittest

from kandu import compat


@unittest.skipUnless(compat.WINDOWS, "Windows only")
class HideChildWindowsTest(unittest.TestCase):
    def setUp(self):
        original = subprocess.Popen
        self.addCleanup(setattr, subprocess, "Popen", original)
        self.seen = []
        base = self

        class Recorder(original):
            def __init__(self, *args, creationflags=0, **kwargs):
                base.seen.append(creationflags)
                self._child_created = False

        subprocess.Popen = Recorder
        compat.hide_child_windows()

    def test_a_plain_child_gets_no_window(self):
        subprocess.Popen(["git", "--version"])
        self.assertEqual(self.seen, [compat.CREATE_NO_WINDOW])

    def test_explicit_flags_are_kept(self):
        subprocess.Popen(["cmd"], creationflags=0x10)
        self.assertEqual(self.seen, [0x10])

    def test_a_second_call_does_not_wrap_again(self):
        compat.hide_child_windows()
        subprocess.Popen(["cmd"])
        self.assertEqual(self.seen, [compat.CREATE_NO_WINDOW])


if __name__ == "__main__":
    unittest.main()
