"""The test and repair of the second GPU slice: only that slice, only when it does not answer."""
import multiprocessing
import os
import subprocess
import sys
import unittest
from pathlib import Path

from backend.platform.thor import slice_check as sc

ROOT = Path(__file__).resolve().parent.parent
LISTING = ("GPU 0: NVIDIA Thor (UUID: GPU-1)\n"
           "  MIG 2g.0gb      Device  0: (UUID: MIG-aaaa-1)\n"
           "  MIG 1g.0gb      Device  1: (UUID: MIG-bbbb-2)\n")


class Machine:
    """Answers the commands; `opens` holds the result of each opening of the slice, in order."""

    def __init__(self, opens, listing=LISTING, refuse=()):
        self.opens, self.listing, self.refuse, self.done = list(opens), listing, refuse, []

    def __call__(self, command, timeout):
        if command[:2] == ["nvidia-smi", "-L"]:
            return 0, self.listing
        what = " ".join(command[4:])
        self.done.append(what)
        return (1, "In use by another client") if what in self.refuse else (0, "")

    def try_slice(self, uuid):
        assert uuid == "MIG-bbbb-2"
        return self.opens.pop(0)

    def main(self, *args):
        return sc.main(list(args), self, self.try_slice)


AGAIN = ["-gi 2 -dci", "-gi 2 -dgi", "-cgi 78 -C"]


class SliceCheckTests(unittest.TestCase):
    def test_a_slice_that_answers_is_left_alone(self):
        m = Machine([sc.ANSWERS])
        self.assertEqual(m.main("--repair"), sc.ANSWERS)
        self.assertEqual(m.done, [])

    def test_a_blocked_slice_is_made_again(self):
        m = Machine([sc.BLOCKED, sc.ANSWERS])
        self.assertEqual(m.main("--repair"), sc.ANSWERS)
        self.assertEqual(m.done, AGAIN)

    def test_it_gives_up_after_two_tries(self):
        m = Machine([sc.BLOCKED] * 3)
        self.assertEqual(m.main("--repair"), sc.BLOCKED)
        self.assertEqual(m.done, AGAIN * 2)

    def test_without_repair_it_only_reports(self):
        m = Machine([sc.BLOCKED])
        self.assertEqual(m.main(), sc.BLOCKED)
        self.assertEqual(m.done, [])

    def test_a_test_that_cannot_run_changes_nothing(self):
        for m in (Machine([sc.UNKNOWN]), Machine([], listing="No devices found\n"),
                  Machine([], listing=LISTING.replace("1g", "2g"))):
            self.assertEqual(m.main("--repair"), sc.UNKNOWN)
            self.assertEqual(m.done, [])

    def test_a_slice_in_use_is_not_created_twice(self):
        m = Machine([sc.BLOCKED], refuse=("-gi 2 -dci",))
        self.assertEqual(m.main("--repair"), sc.BLOCKED)
        self.assertEqual(m.done, ["-gi 2 -dci"])

    def test_the_plain_profile_is_used_when_the_first_is_refused(self):
        m = Machine([sc.BLOCKED, sc.ANSWERS], refuse=("-cgi 78 -C",))
        self.assertEqual(m.main("--repair"), sc.ANSWERS)
        self.assertEqual(m.done, AGAIN + ["-cgi 80 -C"])

    def test_a_program_that_hangs_is_ended(self):
        def forever(_uuid):
            while True:
                pass
        self.assertEqual(sc.try_slice("x", 0.5, forever), sc.BLOCKED)
        self.assertEqual(multiprocessing.active_children(), [])
        self.assertIsNone(sc.run([sys.executable, "-c", "while True: pass"], 0.5)[0])

    def test_the_result_of_the_test_program(self):
        self.assertEqual(sc.try_slice("x", 5, lambda _uuid: sc.ANSWERS), sc.ANSWERS)
        self.assertEqual(sc.try_slice("x", 5, lambda _uuid: sc.UNKNOWN), sc.UNKNOWN)
        self.assertEqual(sc.try_slice("x", 5, lambda _uuid: os.kill(os.getpid(), 9)), sc.UNKNOWN)

    def test_the_file_runs_alone(self):
        """It is installed as a single file, outside the project."""
        text = Path(sc.__file__).read_text(encoding="utf-8")
        self.assertNotIn("backend.", text.split('"""', 2)[2])
        done = subprocess.run([sys.executable, "-I", "-c", f"import runpy; runpy.run_path({sc.__file__!r})"])
        self.assertEqual(done.returncode, 0)

    def test_the_scripts_call_the_installed_file(self):
        installed = "/usr/local/sbin/rapidalert-slice-check"
        slicing = (ROOT / "scripts/create-thor-mig.sh").read_text(encoding="utf-8")
        self.assertIn(f"SLICE_CHECK={installed}\n", slicing)
        self.assertIn('"$SLICE_CHECK" --repair || true', slicing)
        self.assertLess(slicing.index("--repair"), slicing.index("chmod 666"))
        guard = (ROOT / "scripts/rapidalert-boot-guard.sh").read_text(encoding="utf-8")
        self.assertIn(f"SLICE_CHECK={installed}\n", guard)
        self.assertNotIn("--repair", guard)
        self.assertIn(f"SLICE_CHECK_BIN={installed}\n", (ROOT / "scripts/setup_always_on.sh").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
