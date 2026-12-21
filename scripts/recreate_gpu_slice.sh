#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
#  RapidAlert — recreate the SECOND GPU slice without rebooting
#
#  Use when rapidalert_vllm_1 keeps exiting with
#      "CUDA error: CUDA-capable device(s) is/are busy or unavailable"
#  and the kernel log shows "NVRM: Xid ... 13, Graphics Exception" at
#  each start: the slice was reported as created at boot but faults on
#  first use (seen after the power loss of 2026-11-21 / 23).
#
#  It destroys and recreates ONLY GPU instance 2 (the 1g slice used by
#  rapidalert_vllm_1). GPU instance 1 is never named in a destroy
#  command, and rapidalert_vllm_0 keeps serving throughout.
#
#  The backend does NOT survive it: on 2026-11-23 the backend's own GPU
#  session on slice 1 faulted at the moment the slice was recreated
#  (kernel "Xid 31 ... MMU Fault", then CUDA errors in the trigger and
#  the decoders) and the process then hung on shutdown. That first run
#  recreated the slice by calling the boot script, which also re-issues
#  "enable MIG mode"; this version does not, but whether that call or
#  the recreate itself caused the fault is not proven. So the backend is
#  restarted at the end either way (about 30 s without the dashboard).
#  Its launcher then starts a fresh rapidalert_vllm_1 on the new slice.
#
#  Usage:   sudo ./scripts/recreate_gpu_slice.sh
# ═══════════════════════════════════════════════════════════════════
set -uo pipefail

# Refuse to run from any checkout other than the one the service runs from (see scripts/tree_guard.sh).
RAPIDALERT_TREE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$RAPIDALERT_TREE/scripts/tree_guard.sh"

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo:  sudo $0"
    exit 1
fi

GPU=0
GI=2                          # GPU instance of the second slice. Never change this to 1.
CNAME="rapidalert_vllm_1"
BACKEND_PGREP='^python3 -m uvicorn backend\.main:app '

echo "== GPU instances before"
nvidia-smi mig -lgi
nvidia-smi mig -lci

if ! nvidia-smi mig -lgi | grep -Eq "^\|[[:space:]]+${GPU}[[:space:]].*[[:space:]]${GI}[[:space:]]"; then
    echo "GPU instance ${GI} is not listed; nothing to destroy. Creating it."
else
    # The backend's watchdog restarts the container every few minutes. A container that is
    # running holds the slice and makes the destroy fail, so stop it and try again if it races us.
    destroyed=0
    for attempt in 1 2 3 4 5 6; do
        docker stop -t 5 "${CNAME}" >/dev/null 2>&1 || true
        if nvidia-smi mig -dci -i "${GPU}" -gi "${GI}" -ci 0; then
            destroyed=1
            break
        fi
        echo "Compute instance on GPU instance ${GI} is busy (attempt ${attempt}); retrying in 5s ..."
        sleep 5
    done
    if [[ ${destroyed} -ne 1 ]]; then
        echo "❌ Could not destroy the compute instance on GPU instance ${GI}. Nothing else was changed."
        exit 1
    fi
    if ! nvidia-smi mig -dgi -i "${GPU}" -gi "${GI}"; then
        echo "❌ Could not destroy GPU instance ${GI}. Its compute instance is gone; run this script again."
        exit 1
    fi
    echo "✅ GPU instance ${GI} destroyed."
fi

# Create the slice again: profile 78 (1g + media engine), or 80 (plain 1g) if 78 is refused.
# Deliberately NOT done through create-thor-mig.sh: that script also re-issues persistence mode
# and "enable MIG mode", which have no business being sent to a GPU with running clients.
if ! nvidia-smi mig -i "${GPU}" -cgi 78 -C; then
    echo "Profile 78 refused; trying profile 80 ..."
    if ! nvidia-smi mig -i "${GPU}" -cgi 80 -C; then
        echo "❌ Could not create the slice. GPU instance ${GI} is now MISSING; a reboot will recreate it."
        exit 1
    fi
fi
chmod 666 /dev/nvidia-caps/nvidia-cap* 2>/dev/null || true

echo "== GPU instances after"
nvidia-smi mig -lgi
nvidia-smi mig -lci
ls -la /dev/nvidia-caps/

# Restart the backend: its GPU session does not survive the slice change (see the header).
# SIGKILL, not a polite stop: with a faulted GPU session it hung on shutdown for minutes.
echo "== restarting the RapidAlert backend (new GPU session)"
if systemctl is-active --quiet rapidalert 2>/dev/null; then
    pkill -9 -f "${BACKEND_PGREP}" 2>/dev/null || true     # systemd (Restart=always) relaunches run.sh
    echo "Backend stopped; the rapidalert service restarts it in about 5 s and starts ${CNAME} on the new slice."
else
    echo "The rapidalert service is not active: start it, or run ./run.sh as the normal user."
fi
echo
echo "Done. The dashboard is back in about 30 s; the second model container needs about 4 minutes to load."
