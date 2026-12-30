#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
#  RapidAlert boot guard (runs as root, installed by setup_always_on.sh)
#
#  After every start of the machine three things must be up, and on
#  2026-11-26 none of them was until someone restarted it by hand:
#     1. the two GPU slices,
#     2. the desktop session of the user (the X server had crashed ten
#        times and the login manager had given up),
#     3. AnyDesk (it starts from the desktop session).
#  This guard checks them, repairs what it can, and restarts the machine
#  as a last resort. It never restarts more than MAX_BAD_BOOTS times in a
#  row, so a fault that a restart does not cure cannot become a loop.
#  Afterwards it keeps watching AnyDesk.
#
#  Log:    /var/log/rapidalert-boot-guard.log
#  Status: /run/rapidalert-boot-guard.status   (read by the app's boot report mail)
# ═══════════════════════════════════════════════════════════════════
set -u
LOG=/var/log/rapidalert-boot-guard.log
STATUS=/run/rapidalert-boot-guard.status
STATE_DIR=/var/lib/rapidalert-guard
BAD_BOOTS_FILE=${STATE_DIR}/consecutive_bad_boots
RUN_USER=clove
SETTLE_SEC=${GUARD_SETTLE_SEC:-240}     # a good start has AnyDesk online about 2 minutes after boot
MAX_BAD_BOOTS=3
MIG_SCRIPT=/usr/local/bin/create-thor-mig.sh
SLICE_CHECK=/usr/local/sbin/rapidalert-slice-check
ACTIONS=""

mkdir -p "${STATE_DIR}"
log()  { echo "$(date '+%F %T') [boot $(cut -c1-8 /proc/sys/kernel/random/boot_id)] $*" >> "${LOG}"; }
act()  { ACTIONS="${ACTIONS}${ACTIONS:+; }$*"; log "ACTION: $*"; }

slices_ok()   { [ "$(nvidia-smi -L 2>/dev/null | grep -c 'MIG ')" -ge 2 ]; }
session_ok()  {
    local s
    for s in $(loginctl list-sessions --no-legend 2>/dev/null | awk '{print $1}'); do
        if [ "$(loginctl show-session "$s" -p Name --value 2>/dev/null)" = "${RUN_USER}" ] &&
           [ "$(loginctl show-session "$s" -p Type --value 2>/dev/null)" = "x11" ] &&
           [ "$(loginctl show-session "$s" -p State --value 2>/dev/null)" = "active" ]; then
            return 0
        fi
    done
    return 1
}
# Online = an AnyDesk process holds an open connection to a server outside this machine (it keeps
# one to its relay for as long as it can be reached). Read from the connection table. Do NOT ask
# AnyDesk itself: every 'anydesk --get-status' leaves file handles open in its service, which
# stopped working at 16,384 of them on 27 and 28 Nov 2026 while the command still said "online".
anydesk_state() {
    if ss -H -tnp state established 2>/dev/null |
       awk '/\("anydesk"/ && $4 !~ /^(127\.|\[::1\]|\[::ffff:127\.)/ {found=1} END {exit !found}'; then
        echo online
    elif pgrep -x anydesk >/dev/null 2>&1; then
        echo offline
    else
        echo "not running"
    fi
}
anydesk_ok()    { [ "$(anydesk_state)" = "online" ]; }
internet_ok()   { ping -c1 -W3 1.1.1.1 >/dev/null 2>&1 || ping -c1 -W3 8.8.8.8 >/dev/null 2>&1; }

write_status() {
    local s a i
    slices_ok && s=ok || s=MISSING
    session_ok && a=ok || a=MISSING
    internet_ok && i=ok || i=DOWN
    cat > "${STATUS}.tmp" <<EOT
{"checked_at": "$(date '+%F %T')", "gpu_slices": "${s}", "desktop_session": "${a}", "anydesk": "$(anydesk_state)", "internet": "${i}", "actions": "${ACTIONS}", "consecutive_bad_boots": $(cat "${BAD_BOOTS_FILE}" 2>/dev/null || echo 0)}
EOT
    chmod 644 "${STATUS}.tmp"; mv "${STATUS}.tmp" "${STATUS}"
}

restart_machine() {                       # $1 = reason
    local n; n=$(cat "${BAD_BOOTS_FILE}" 2>/dev/null || echo 0)
    if [ "${n}" -ge "${MAX_BAD_BOOTS}" ]; then
        log "NOT restarting: ${n} starts in a row already ended this way (${1}). Needs a person."
        ACTIONS="${ACTIONS}${ACTIONS:+; }gave up restarting after ${n} bad starts"
        write_status
        return 1
    fi
    echo $(( n + 1 )) > "${BAD_BOOTS_FILE}"
    act "restarting the machine: ${1} (bad start $(( n + 1 )) of ${MAX_BAD_BOOTS})"
    write_status
    sync
    systemctl reboot
    sleep 120
}

log "guard started; first check in ${SETTLE_SEC}s"
sleep "${SETTLE_SEC}"

# 1. GPU slices. Without them the X server crashes at start, so repair with the desktop stopped.
if ! slices_ok; then
    log "GPU slices are missing: $(nvidia-smi -L 2>&1 | tr '\n' ' ')"
    act "GPU slices missing: stopped the desktop, ran the slicing script again"
    systemctl stop gdm3 2>/dev/null
    sleep 3
    "${MIG_SCRIPT}" || true
    sleep 2
    if slices_ok; then
        act "GPU slices created; started the desktop and RapidAlert again"
        systemctl start gdm3
        systemctl restart rapidalert 2>/dev/null
        sleep 90
    else
        systemctl start gdm3
        restart_machine "GPU slices could not be created" || true
    fi
fi

# The second slice can exist and still answer nobody. It was tested, and repaired if needed, before
# anything used it (create-thor-mig.sh). By now the cameras and the model servers run, so here it
# is only reported: making it again can fault the backend, and a running server is not killed.
if slices_ok && [ -x "${SLICE_CHECK}" ]; then
    timeout -k 5 90 "${SLICE_CHECK}" >> "${LOG}" 2>&1
    if [ $? -eq 1 ]; then
        act "the second GPU slice does not answer, so the second model server hangs. To repair it: sudo ./scripts/recreate_gpu_slice.sh"
    fi
fi

# 2. Desktop session (AnyDesk and anything on screen depend on it).
for try in 1 2; do
    session_ok && break
    act "no desktop session for ${RUN_USER}: restarted the login manager (try ${try})"
    systemctl restart gdm3
    sleep 90
done
if ! session_ok; then
    restart_machine "no desktop session after two restarts of the login manager" || true
fi

# 3. AnyDesk. It needs internet; without internet nothing here can help it.
if session_ok && ! anydesk_ok; then
    sleep 60
    if ! anydesk_ok; then
        if internet_ok; then
            act "AnyDesk is '$(anydesk_state)' with internet up: restarted the login manager so the session starts it again"
            systemctl restart gdm3
            sleep 120
        else
            log "AnyDesk is not online and there is NO internet: left alone (a network problem, not a desktop one)"
        fi
    fi
fi

if slices_ok && session_ok; then
    echo 0 > "${BAD_BOOTS_FILE}"
    log "start is healthy: slices ok, desktop ok, AnyDesk '$(anydesk_state)', internet $(internet_ok && echo up || echo DOWN)${ACTIONS:+ | actions: ${ACTIONS}}"
else
    log "start is NOT healthy: slices $(slices_ok && echo ok || echo MISSING), desktop $(session_ok && echo ok || echo MISSING)"
fi
write_status

# Keep watching AnyDesk: 10 minutes offline with internet up -> restart the session, at most once an hour.
bad_min=0
last_fix=0
while true; do
    sleep 60
    if anydesk_ok; then
        bad_min=0
    elif internet_ok; then
        bad_min=$(( bad_min + 1 ))
        now=$(cut -d. -f1 /proc/uptime)
        if [ "${bad_min}" -ge 10 ] && [ $(( now - last_fix )) -ge 3600 ]; then
            act "AnyDesk offline for ${bad_min} min with internet up: restarted the login manager"
            systemctl restart gdm3
            last_fix=${now}
            bad_min=0
            sleep 120
        fi
    else
        bad_min=0
    fi
    write_status
done
