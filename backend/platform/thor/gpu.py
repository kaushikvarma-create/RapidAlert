"""
Which GPU the backend process sees: the rule of run.sh (pinned in tests/golden/serve_argv.json).

  1. wanted = backend_mig_uuid of system.json when it is set and not empty, else mig_uuid of
     vllm_endpoints[0], else '' (also '' when the file cannot be read).
  2. When wanted is not empty and the output of `nvidia-smi -L` contains it, CUDA_VISIBLE_DEVICES
     = wanted.
  3. Otherwise 0. A backend_mig_uuid that is not listed gets no second try with the endpoint's.
  4. nvidia-smi missing or failing counts as not listed.

`nvidia-smi -L` goes through the runner (backend/platform/thor/runner.py). Importing this module
creates and opens nothing.
"""
from __future__ import annotations

from typing import Any, Tuple

LIST_TIMEOUT_SEC = 30.0
DEFAULT_DEVICE = "0"


def wanted_device(settings: Any) -> str:
    """Step 1, as the python3 -c of run.sh prints it. settings: the parsed file, None when unreadable."""
    if settings is None:
        return ""
    try:
        endpoints = settings.get("vllm_endpoints", [])
        value = settings.get("backend_mig_uuid") or (endpoints[0].get("mig_uuid", "") if endpoints else "")
    except Exception:           # run.sh: any error of the python3 -c gives ''
        return ""
    return str(value)


def visible_devices(settings: Any, runner) -> Tuple[str, str]:
    """(value for CUDA_VISIBLE_DEVICES, the line run.sh would log)."""
    wanted = wanted_device(settings)
    if wanted:
        listed = runner.run(["nvidia-smi", "-L"], timeout=LIST_TIMEOUT_SEC)
        if listed.returncode == 0 and wanted in listed.stdout:
            return wanted, f"backend pinned to GPU slice {wanted}"
        return DEFAULT_DEVICE, (f"configured GPU slice {wanted!r} is not active on this host; "
                                "backend using the primary GPU (device 0)")
    return DEFAULT_DEVICE, "backend using the primary GPU (device 0)"
