#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
#  RapidAlert — keep the Thor up, and bring it back when a start goes wrong
#
#  What is known (26 Nov 2026):
#   - The Thor starts by itself whenever power is APPLIED (a replug starts
#     it; the auto power-on jumper on header J42 is in place).
#   - Once the board has switched itself off with the adapter still live,
#     nothing on the board switches it back on. A clock-chip wake alarm was
#     tried on 26 Nov 2026 (alarm 2 minutes ahead, then power off): the
#     board stayed off until it was replugged. So that is NOT in this
#     script any more, and this script contains no command that powers the
#     machine off. Only re-applying power from outside covers that case.
#
#  What this script does install:
#   1. Kernel crash -> restart after 10 s (the default here was "stop forever").
#   2. No sleep: sleep, suspend and hibernate are disabled outright.
#   3. GPU slicing that retries. On the cold start of 26 Nov 2026 the
#      slicing step was refused once ("In use by another client"), went on
#      regardless and left the GPU without slices: the display server then
#      crashed at every start, so there was no desktop, no AnyDesk and no
#      RapidAlert until a second start. (Installs scripts/create-thor-mig.sh.)
#      It also tests the second slice before anything uses it and makes it
#      again if it does not answer (backend/platform/thor/slice_check.py).
#   4. Boot guard. A root service that checks, four minutes after every
#      start, that the GPU slices, the desktop session and AnyDesk are up;
#      repairs what it can; RESTARTS (never powers off) the machine as a
#      last resort, at most three times in a row; then keeps watching AnyDesk.
#   5. Login hook made harmless. /etc/gdm3/PostSession/Default ran
#      "killall -9 -u $USER" every time a desktop session ended, which
#      killed RapidAlert and AnyDesk along with it.
#   6. Fan earlier and harder: full speed from 80 C instead of 100 C
#      (the board switches itself off at 114 C). Checked after the change;
#      put back automatically if the fan service does not accept it.
#
#   7. Cool-down guard. At 98 C for 15 s it stops RapidAlert and its model
#      containers so the board idles; 10 minutes after the board is back at
#      75 C or below it starts RapidAlert again. Mails at each step. It
#      stops and starts the APPLICATION only, never the machine.
#   8. Black box as its own service, so heat and power keep being recorded
#      while RapidAlert is stopped or restarting.
#
#  Already in place and left alone: the hardware watchdog (a frozen system
#  is reset after 2 minutes).
#
#  Usage:
#     sudo ./scripts/setup_always_on.sh            install (safe to repeat)
#     sudo ./scripts/setup_always_on.sh --undo     remove everything and put the originals back
#          ./scripts/setup_always_on.sh --status   show what is in place (no sudo needed)
#
#  Originals: before changing anything, the first install copies every file it
#  replaces to /var/backups/rapidalert-always-on/original/ and never overwrites that
#  copy; every later run adds a dated copy beside it. --undo restores from "original".
# ═══════════════════════════════════════════════════════════════════
set -uo pipefail

RTC=/sys/class/rtc/rtc0                      # nvvrs-pseq-rtc: the power sequencer's clock
GUARD_BIN=/usr/local/sbin/rapidalert-wake-guard
GUARD_UNIT=/etc/systemd/system/rapidalert-wake-guard.service
SYSCTL_FILE=/etc/sysctl.d/90-rapidalert-always-on.conf
WAKE_AFTER_SEC=300
SLEEP_TARGETS="sleep.target suspend.target hibernate.target hybrid-sleep.target suspend-then-hibernate.target"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MIG_BIN=/usr/local/bin/create-thor-mig.sh
SLICE_CHECK_BIN=/usr/local/sbin/rapidalert-slice-check
BOOTGUARD_BIN=/usr/local/sbin/rapidalert-boot-guard
BOOTGUARD_UNIT=/etc/systemd/system/rapidalert-boot-guard.service
BACKUP_ROOT=/var/backups/rapidalert-always-on      # originals of everything this script replaces
THERMAL_BIN=/usr/local/sbin/rapidalert-thermal-guard
THERMAL_UNIT=/etc/systemd/system/rapidalert-thermal-guard.service
BLACKBOX_UNIT=/etc/systemd/system/rapidalert-blackbox.service
GDM_HOOK=/etc/gdm3/PostSession/Default
FAN_CONF=/etc/nvfancontrol.conf
RUN_USER="$(stat -c %U "${REPO_DIR}")"                # the desktop user: owner of this checkout
MODE="${1:-install}"

as_desktop_user() {
    # Run a command as the desktop user with access to that user's service manager.
    runuser -u "${RUN_USER}" -- env XDG_RUNTIME_DIR="/run/user/$(id -u "${RUN_USER}")" HOME="$(getent passwd "${RUN_USER}" | cut -d: -f6)" "$@"
}

status() {
    echo "== after kernel crash: kernel.panic=$(sysctl -n kernel.panic 2>/dev/null) (0 = stop forever, N = restart after N s)"
    echo "== frozen system:     hardware watchdog $(systemctl show -p RuntimeWatchdogUSec --value 2>/dev/null) (reset if the system freezes)"
    echo "== sleep targets:     $(systemctl is-enabled ${SLEEP_TARGETS} 2>/dev/null | sort | uniq -c | tr '\n' ' ')"
    echo "== GPU slicing script: $(grep -q 'count_slices' ${MIG_BIN} 2>/dev/null && echo 'retrying version installed' || echo 'OLD version (no retry)')"
    echo "== second slice test: $([[ -x ${SLICE_CHECK_BIN} ]] && echo installed || echo 'NOT installed')"
    echo "== boot guard:        $(systemctl is-active rapidalert-boot-guard 2>/dev/null) / $(systemctl is-enabled rapidalert-boot-guard 2>/dev/null)"
    [[ -r /run/rapidalert-boot-guard.status ]] && echo "== last guard check:  $(cat /run/rapidalert-boot-guard.status)"
    echo "== login hook:        $(grep -qE '^[^#]*killall' ${GDM_HOOK} 2>/dev/null && echo 'STILL KILLS the user processes when a desktop session ends' || echo 'harmless')"
    echo "== fan curve:         $(grep -q 'rapidalert' ${FAN_CONF} 2>/dev/null && echo 'full speed from 80 C' || echo 'factory (full speed only at 100 C)') | fan service $(systemctl is-active nvfancontrol 2>/dev/null) | now $(cat /sys/class/hwmon/hwmon*/rpm 2>/dev/null | head -1) rpm at $(( $(cat /sys/class/thermal/thermal_zone0/temp) / 1000 )) C"
    echo "== cool-down guard:   $(systemctl is-active rapidalert-thermal-guard 2>/dev/null) / $(systemctl is-enabled rapidalert-thermal-guard 2>/dev/null)$([[ -r /run/rapidalert-thermal-guard.status ]] && echo " | $(cat /run/rapidalert-thermal-guard.status)")"
    echo "== black box service: $(systemctl is-active rapidalert-blackbox 2>/dev/null) / $(systemctl is-enabled rapidalert-blackbox 2>/dev/null) | last reading $(( $(date +%s) - $(stat -c %Y "$(ls -t ${REPO_DIR}/data/blackbox/*.jsonl 2>/dev/null | head -1)" 2>/dev/null || echo 0) )) s ago"
    echo "== old wake guard:    $(systemctl is-active rapidalert-wake-guard 2>/dev/null) (should be inactive: it did not work on this board)"
    local keeper_status="/run/user/$(id -u "${RUN_USER}" 2>/dev/null)/rapidalert-remote-keeper.status"
    echo "== AnyDesk keeper:    $([[ -r ${keeper_status} ]] && cat "${keeper_status}" || echo "NOT running (install: ${REPO_DIR}/scripts/rapidalert-remote-keeper.sh --install, as ${RUN_USER}, no sudo)")"
    echo "== GPU slices now:    $(nvidia-smi -L 2>/dev/null | grep -c 'MIG ') of 2 | AnyDesk: $(ss -H -tnp state established 2>/dev/null | awk '/\("anydesk"/ && $4 !~ /^(127\.|\[::1\]|\[::ffff:127\.)/ {f=1} END {print (f ? "online" : "not online")}')"
}

if [[ "${MODE}" == "--status" ]]; then status; exit 0; fi

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo:  sudo $0 ${MODE}"
    exit 1
fi
original_of() {
    # Path of the saved original of file $1: from "original", else from the oldest dated copy
    # that holds it (a file this script only started to touch in a later version is there).
    if [[ -e "${BACKUP_ROOT}/original$1" ]]; then echo "${BACKUP_ROOT}/original$1"; return; fi
    local d
    for d in $(ls -d ${BACKUP_ROOT}/20* 2>/dev/null | sort); do
        if [[ -e "$d$1" ]]; then echo "$d$1"; return; fi
    done
}

backup_originals() {
    # Keep the FIRST copy for good: a second install must never overwrite the true originals.
    local dir="${BACKUP_ROOT}/original"
    if [[ ! -d "${dir}" ]]; then
        mkdir -p "${dir}"
        for f in ${MIG_BIN} ${SLICE_CHECK_BIN} ${SYSCTL_FILE} ${BOOTGUARD_BIN} ${BOOTGUARD_UNIT} ${GDM_HOOK} ${FAN_CONF} ${THERMAL_BIN} ${THERMAL_UNIT} ${BLACKBOX_UNIT}; do
            if [[ -e "$f" ]]; then
                mkdir -p "${dir}$(dirname "$f")" && cp -p "$f" "${dir}$f"
            else
                echo "$f" >> "${dir}/DID_NOT_EXIST.txt"
            fi
        done
        {
            echo "taken: $(date '+%F %T')"
            echo "kernel.panic=$(sysctl -n kernel.panic)"
            echo "sleep targets: $(systemctl is-enabled ${SLEEP_TARGETS} 2>/dev/null | tr '\n' ' ')"
        } > "${dir}/STATE_BEFORE.txt"
        echo "Originals saved in ${dir}"
    else
        echo "Originals already saved in ${dir} (left untouched)"
    fi
    # And a dated copy of what is there right now, on every run.
    local now="${BACKUP_ROOT}/$(date +%Y%m%d_%H%M%S)"
    mkdir -p "${now}"
    for f in ${MIG_BIN} ${SLICE_CHECK_BIN} ${SYSCTL_FILE} ${BOOTGUARD_BIN} ${BOOTGUARD_UNIT} ${GDM_HOOK} ${FAN_CONF} ${THERMAL_BIN} ${THERMAL_UNIT} ${BLACKBOX_UNIT}; do
        [[ -e "$f" ]] && mkdir -p "${now}$(dirname "$f")" && cp -p "$f" "${now}$f"
    done
}

case "${MODE}" in
install)
    backup_originals
    # The wake guard of the first version did not work on this board (tested 26 Nov 2026): remove it.
    systemctl disable --now rapidalert-wake-guard.service >/dev/null 2>&1 || true
    rm -f ${GUARD_UNIT} ${GUARD_BIN}
    echo 0 > ${RTC}/wakealarm 2>/dev/null || true

    cat > ${SYSCTL_FILE} <<EOF
# Installed by RapidAlert scripts/setup_always_on.sh
# After a kernel crash, restart after 10 s instead of stopping forever (the default 0).
kernel.panic = 10
EOF
    sysctl -q -p ${SYSCTL_FILE}

    systemctl mask ${SLEEP_TARGETS} >/dev/null 2>&1

    # Test (and repair) of the second GPU slice, called by the slicing script and the boot guard.
    install -m 755 "${REPO_DIR}/backend/platform/thor/slice_check.py" ${SLICE_CHECK_BIN}

    # GPU slicing that retries and verifies (takes effect at the next start of the machine).
    if ! cmp -s "${REPO_DIR}/scripts/create-thor-mig.sh" ${MIG_BIN}; then
        install -m 755 "${REPO_DIR}/scripts/create-thor-mig.sh" ${MIG_BIN}
    fi

    # Boot guard: slices, desktop and AnyDesk checked and repaired after every start.
    install -m 755 "${REPO_DIR}/scripts/rapidalert-boot-guard.sh" ${BOOTGUARD_BIN}
    cat > ${BOOTGUARD_UNIT} <<UNIT
[Unit]
Description=RapidAlert boot guard (GPU slices, desktop session and AnyDesk after every start)
After=multi-user.target display-manager.service nvidia-mig.service

[Service]
Type=simple
ExecStart=${BOOTGUARD_BIN}
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
UNIT
    systemctl daemon-reload
    systemctl enable rapidalert-boot-guard.service >/dev/null 2>&1
    systemctl restart rapidalert-boot-guard.service

    # AnyDesk keeper: a service of the desktop user that restarts AnyDesk alone when it cannot be
    # reached. A failure here must not stop the rest of the setup.
    as_desktop_user "${REPO_DIR}/scripts/rapidalert-remote-keeper.sh" --install >/dev/null 2>&1 ||
        echo "⚠️  The AnyDesk keeper could not be installed now (no desktop session?). Later, as ${RUN_USER}: ${REPO_DIR}/scripts/rapidalert-remote-keeper.sh --install"

    # Cool-down guard: stops the application at 98 C, starts it again 10 minutes after 75 C.
    install -m 755 "${REPO_DIR}/scripts/rapidalert-thermal-guard.sh" ${THERMAL_BIN}
    cat > ${THERMAL_UNIT} <<UNIT
[Unit]
Description=RapidAlert cool-down guard (stop the application when the board is too hot, start it again when cool)
After=multi-user.target

[Service]
Type=simple
ExecStart=${THERMAL_BIN}
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT

    # Black box as its own service: keeps recording while RapidAlert is stopped or restarting.
    cat > ${BLACKBOX_UNIT} <<UNIT
[Unit]
Description=RapidAlert black box (heat and power recorder)
After=local-fs.target

[Service]
Type=simple
User=clove
Group=clove
WorkingDirectory=${REPO_DIR}
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 -m backend.services.blackbox
Restart=always
RestartSec=5
Nice=-5

[Install]
WantedBy=multi-user.target
UNIT
    systemctl daemon-reload
    systemctl enable rapidalert-thermal-guard.service rapidalert-blackbox.service >/dev/null 2>&1
    systemctl restart rapidalert-thermal-guard.service rapidalert-blackbox.service

    # Login hook: it killed every process of the user (RapidAlert, AnyDesk) whenever a desktop
    # session ended. The original is in ${BACKUP_ROOT}/original.
    if grep -qE '^[^#]*killall' ${GDM_HOOK} 2>/dev/null; then
        printf '#!/bin/sh\n# "killall -9 -u $USER" removed by RapidAlert setup_always_on.sh: it killed RapidAlert and AnyDesk.\nexit 0\n' > ${GDM_HOOK}
        chmod 755 ${GDM_HOOK}
        echo "Login hook made harmless."
    fi

    # Fan: full speed from 80 C (factory: only at 100 C). The table is "margin below 115 C -> fan".
    if ! grep -q 'rapidalert' ${FAN_CONF} 2>/dev/null; then
        python3 - "${FAN_CONF}" <<'FANPY'
import re, sys
path = sys.argv[1]
text = open(path).read()
new_rows = ("\t\t# rapidalert: full speed from 80 C (margin 35), factory curve reached full speed only at 100 C\n"
            "\t\t0\t0\t255\t5371\n\t\t35\t0\t255\t5371\n\t\t45\t0\t192\t4170\n"
            "\t\t55\t0\t140\t2900\n\t\t70\t0\t102\t2300\n\t\t115\t0\t102\t2300\n")
m = re.search(r"(FAN_PROFILE cool \{\n(?:\s*#[^\n]*\n)?)((?:\s*\d+\s+\d+\s+\d+\s+\d+\s*\n)+)", text)
if not m:
    sys.exit("fan table not found; left unchanged")
open(path, "w").write(text[:m.start(2)] + new_rows + text[m.end(2):])
print("Fan curve written.")
FANPY
        rm -f /var/lib/nvfancontrol/status
        systemctl restart nvfancontrol
        sleep 4
        if ! systemctl is-active --quiet nvfancontrol; then
            echo "⚠️ The fan service did not accept the new curve: putting the factory curve back."
            cp -p "$(original_of ${FAN_CONF})" ${FAN_CONF}
            rm -f /var/lib/nvfancontrol/status
            systemctl restart nvfancontrol
        fi
    fi

    sleep 2
    echo "✅ Installed."
    status
    echo
    ;;

--undo)
    systemctl disable --now rapidalert-wake-guard.service 2>/dev/null || true
    systemctl disable --now rapidalert-boot-guard.service 2>/dev/null || true
    as_desktop_user "${REPO_DIR}/scripts/rapidalert-remote-keeper.sh" --uninstall >/dev/null 2>&1 || true
    systemctl disable --now rapidalert-thermal-guard.service rapidalert-blackbox.service 2>/dev/null || true
    rm -f ${THERMAL_BIN} ${THERMAL_UNIT} ${BLACKBOX_UNIT}
    for f in ${GDM_HOOK} ${FAN_CONF}; do
        src="$(original_of "$f")"
        if [[ -n "${src}" ]]; then
            cp -p "${src}" "$f" && echo "Restored the original $f (from ${src})"
        else
            echo "⚠️ No saved original of $f; left as it is."
        fi
    done
    rm -f /var/lib/nvfancontrol/status
    systemctl restart nvfancontrol 2>/dev/null || true
    rm -f ${GUARD_UNIT} ${GUARD_BIN} ${SYSCTL_FILE} ${BOOTGUARD_UNIT} ${BOOTGUARD_BIN} ${SLICE_CHECK_BIN}
    # Put back the original of every file this script replaced.
    src="$(original_of ${MIG_BIN})"
    if [[ -n "${src}" ]]; then
        install -m 755 "${src}" ${MIG_BIN}
        echo "Restored the original ${MIG_BIN} (from ${src})"
    else
        echo "⚠️ No saved original of ${MIG_BIN} in ${BACKUP_ROOT}/original; left as it is."
    fi
    echo 0 > ${RTC}/wakealarm 2>/dev/null || true
    systemctl daemon-reload
    sysctl -q -w kernel.panic=0
    systemctl unmask ${SLEEP_TARGETS} >/dev/null 2>&1
    echo "✅ Removed."
    status
    ;;

*)
    echo "Unknown option ${MODE}. See the header of this script."
    exit 1
    ;;
esac
