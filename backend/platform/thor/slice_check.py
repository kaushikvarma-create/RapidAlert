#!/usr/bin/env python3
"""Does the second GPU slice answer? And, with --repair, make it again if it does not.

After some starts of the machine (10, 16, 29 and 30 Dec 2026) the second slice existed but never
answered the first request of any program: the model server on it hung for days inside the driver,
restarting it did not help, and only making the slice again did.

create-thor-mig.sh runs this with --repair right after slicing, before anything else uses the GPU.
So the slice is also opened for the first time alone, not in the same second as the other one.
The boot guard runs it without --repair four minutes later, and only reports.

Installed as /usr/local/sbin/rapidalert-slice-check by scripts/setup_always_on.sh, so it uses
nothing but the standard library. The first slice is never touched.

Exit: 0 the slice answers, 1 it does not, 2 that could not be found out (nothing is changed then).
"""
import ctypes
import multiprocessing
import os
import re
import subprocess
import sys
import time

GPU = "0"
SECOND = "2"                    # GPU instance of the second slice. Never change this to 1.
ANSWER_SEC = 20                 # a healthy slice answers in 0.2 s, 5 s on a busy machine
REPAIR_TRIES = 2
ANSWERS, BLOCKED, UNKNOWN = 0, 1, 2


def open_slice(uuid: str) -> int:
    """Only in a process of its own (try_slice): a blocked slice never returns from the third call."""
    os.environ["CUDA_VISIBLE_DEVICES"] = uuid
    cuda = ctypes.CDLL("libcuda.so.1")
    device, context = ctypes.c_int(), ctypes.c_void_p()
    if cuda.cuInit(0) or cuda.cuDeviceGet(ctypes.byref(device), 0):
        return UNKNOWN
    if cuda.cuDevicePrimaryCtxRetain(ctypes.byref(context), device):
        return UNKNOWN
    cuda.cuDevicePrimaryCtxRelease_v2(device)
    return ANSWERS


def try_slice(uuid: str, timeout: float = ANSWER_SEC, action=open_slice) -> int:
    child = multiprocessing.get_context("fork").Process(target=lambda: sys.exit(action(uuid)))
    child.start()
    child.join(timeout)
    if child.exitcode is None:
        child.kill()
        child.join(5)
        return BLOCKED
    return ANSWERS if child.exitcode == 0 else UNKNOWN


def run(command, timeout):
    """(exit code, output); the code is None when the command did not end in time."""
    try:
        done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=timeout)
        return done.returncode, done.stdout
    except subprocess.TimeoutExpired:
        return None, ""
    except OSError as exc:
        return 127, str(exc)


def second_slice(run=run):
    """UUID of the second (1g) slice, or None."""
    _, listing = run(["nvidia-smi", "-L"], 30)
    found = re.search(r"MIG 1g\S*\s+Device\s+\d+: \(UUID: (MIG-[0-9a-fA-F-]+)\)", listing)
    return found.group(1) if found else None


def check(run=run, try_slice=try_slice) -> int:
    uuid = second_slice(run)
    return UNKNOWN if uuid is None else try_slice(uuid)


def make_again(run=run) -> bool:
    """Removes the second slice and creates it. Refused by the driver while a program uses it."""
    smi = ["nvidia-smi", "mig", "-i", GPU]
    code, out = run(smi + ["-gi", SECOND, "-dci"], 40)
    if code == 0:
        code, out = run(smi + ["-gi", SECOND, "-dgi"], 40)
    if code != 0:
        say(f"could not remove the slice: {out.strip() or 'no answer'}")
        return False
    for profile in ("78", "80"):          # 1g with the media engine, else plain 1g
        code, out = run(smi + ["-cgi", profile, "-C"], 40)
        if code == 0:
            return True
    say(f"could not create the slice: {out.strip() or 'no answer'}")
    return False


def say(text):
    print(f"[slice check {time.strftime('%F %T')}] {text}", flush=True)


def main(args, run=run, try_slice=try_slice) -> int:
    state = check(run, try_slice)
    if args == ["--repair"]:
        for attempt in range(1, REPAIR_TRIES + 1):
            if state != BLOCKED:
                break
            say(f"the second GPU slice does not answer; making it again (attempt {attempt} of {REPAIR_TRIES})")
            if not make_again(run):
                break
            state = check(run, try_slice)
    say({ANSWERS: "the second GPU slice answers",
         BLOCKED: "ERROR: the second GPU slice does not answer; the second model server will hang on it",
         UNKNOWN: "could not test the second GPU slice; nothing was changed"}[state])
    return state


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
