#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
#  RapidAlert remote-access keeper: keeps AnyDesk reachable.
#
#  Runs as the desktop user (a systemd user service, no root), for as
#  long as the desktop session is up.
#
#  Every CHECK_SEC it reads whether AnyDesk holds a connection to a
#  server outside this machine. When it has not for BAD_AFTER_SEC while
#  the internet is up (stuck, crashed, or never started), it stops
#  AnyDesk's processes and starts AnyDesk again in the desktop session.
#  Only AnyDesk is restarted: not the desktop, not RapidAlert, not the
#  machine. At most one restart in MIN_GAP_SEC.
#
#  Without internet it does nothing: AnyDesk reconnects by itself.
#  Without a desktop session this service is not running; that case
#  belongs to the boot guard (scripts/rapidalert-boot-guard.sh, root),
#  which restarts the login manager.
#
#  AnyDesk's state is read from the connection table, never with
#  'anydesk --get-status': every call of that command leaves file
#  handles open in AnyDesk's own service, which stopped working at
#  16,384 of them on 27 and 28 Nov 2026 while the command still
#  answered "online". The number of handles is written to the status
#  file so that a leak is seen long before it bites.
#
#  The file name has no "anydesk" in it on purpose: the black box counts
#  AnyDesk as alive when a command line contains that word.
#
#  Install / update:  scripts/rapidalert-remote-keeper.sh --install
#  Look:              scripts/rapidalert-remote-keeper.sh --status
#  Remove:            scripts/rapidalert-remote-keeper.sh --uninstall
#  Log:               ~/.local/state/rapidalert-remote-keeper.log
#  Status:            $XDG_RUNTIME_DIR/rapidalert-remote-keeper.status
# ═══════════════════════════════════════════════════════════════════
set -u

UNIT=rapidalert-remote-keeper.service
SELF=$(readlink -f "${BASH_SOURCE[0]}")
ME=$(id -u)
STATE_DIR=${XDG_STATE_HOME:-$HOME/.local/state}
LOG=${STATE_DIR}/rapidalert-remote-keeper.log
RUNTIME=${XDG_RUNTIME_DIR:-/run/user/${ME}}
STATUS=${RUNTIME}/rapidalert-remote-keeper.status
START=${KEEPER_START:-$HOME/.local/bin/anydesk-user-start}   # what the desktop's autostart entry runs
PROGRAM=/usr/bin/anydesk
CHECK_SEC=${KEEPER_CHECK_SEC:-20}
SETTLE_SEC=${KEEPER_SETTLE_SEC:-60}          # after a start of the session, AnyDesk needs about this long
BAD_AFTER_SEC=${KEEPER_BAD_AFTER_SEC:-120}   # not reachable this long, with the internet up, before a restart
MIN_GAP_SEC=${KEEPER_MIN_GAP_SEC:-600}
HANDLES_WARN=8000                            # AnyDesk's service stops working at 16,384 open handles

log()      { mkdir -p "${STATE_DIR}"; echo "$(date '+%F %T') $*" >> "${LOG}"; }
uptime_s() { cut -d. -f1 /proc/uptime; }

anydesk_state() {
    if ss -H -tnp state established 2>/dev/null |
       awk '/\("anydesk"/ && $4 !~ /^(127\.|\[::1\]|\[::ffff:127\.)/ {found=1} END {exit !found}'; then
        echo online
    elif pgrep -u "${ME}" -x anydesk >/dev/null 2>&1; then
        echo offline
    else
        echo "not running"
    fi
}

internet_ok() {
    local h
    for h in 1.1.1.1 8.8.8.8; do
        timeout 3 bash -c "exec 3<>/dev/tcp/${h}/53" 2>/dev/null && return 0
    done
    return 1
}

service_handles() {
    # Open file handles of AnyDesk's own service process (about 200 when healthy).
    local p
    for p in $(pgrep -u "${ME}" -x anydesk 2>/dev/null); do
        if tr '\0' ' ' < "/proc/${p}/cmdline" 2>/dev/null | grep -q -- '--local-service'; then
            ls "/proc/${p}/fd" 2>/dev/null | wc -l
            return
        fi
    done
    echo 0
}

session_display() {
    # The display of the running desktop session: from this service's environment, else from the desktop shell.
    local p
    if [ -z "${DISPLAY:-}" ]; then
        p=$(pgrep -u "${ME}" -x gnome-shell 2>/dev/null | head -1)
        if [ -n "${p}" ]; then
            DISPLAY=$(tr '\0' '\n' < "/proc/${p}/environ" 2>/dev/null | sed -n 's/^DISPLAY=//p' | head -1)
            XAUTHORITY=$(tr '\0' '\n' < "/proc/${p}/environ" 2>/dev/null | sed -n 's/^XAUTHORITY=//p' | head -1)
            export DISPLAY XAUTHORITY
        fi
    fi
    [ -n "${DISPLAY:-}" ]
}

restart_anydesk() {
    local why=$1 i
    local -a cmd
    if ! session_display; then
        log "AnyDesk is ${why}, but there is no desktop session to start it in (the boot guard restarts the login manager)"
        return 1
    fi
    log "ACTION: AnyDesk has been ${why} for ${BAD_AFTER_SEC}s with the internet up: restarting AnyDesk only (handles open in its service: $(service_handles))"
    pkill -TERM -u "${ME}" -x anydesk 2>/dev/null
    for i in 1 2 3 4 5 6 7 8 9 10; do
        pgrep -u "${ME}" -x anydesk >/dev/null 2>&1 || break
        sleep 1
    done
    if pgrep -u "${ME}" -x anydesk >/dev/null 2>&1; then      # a stuck service does not answer the polite signal
        pkill -KILL -u "${ME}" -x anydesk 2>/dev/null
        sleep 1
    fi
    if [ -x "${START}" ]; then cmd=("${START}"); else cmd=("${PROGRAM}" --no-service); fi
    # In a unit of its own, so that stopping or updating this keeper never stops AnyDesk.
    systemd-run --user --scope --collect --quiet --unit "rapidalert-remote-access-$(date +%s)" -- "${cmd[@]}" >/dev/null 2>&1 &
    local started=$!
    sleep 5
    if ! kill -0 "${started}" 2>/dev/null && ! pgrep -u "${ME}" -x anydesk >/dev/null 2>&1; then
        log "starting it in its own unit did not work; starting it directly"
        setsid "${cmd[@]}" >/dev/null 2>&1 < /dev/null &
        sleep 5
    fi
    for i in 1 2 3 4 5 6; do                                   # the start script first waits for the display
        if pgrep -u "${ME}" -x anydesk >/dev/null 2>&1; then
            log "AnyDesk started again on display ${DISPLAY}"
            return 0
        fi
        sleep 5
    done
    log "AnyDesk did NOT start (display ${DISPLAY}); trying again in ${MIN_GAP_SEC}s"
    return 1
}

write_status() {
    cat > "${STATUS}.tmp" <<EOT
{"checked_at": "$(date '+%F %T')", "anydesk": "$1", "internet": "$2", "handles": $3, "restarts": ${RESTARTS}, "last_restart": "${LAST_RESTART_AT}"}
EOT
    mv "${STATUS}.tmp" "${STATUS}"
}

run() {
    local bad_since=0 last_restart=0 note="" said="" warned=0 now state net handles
    RESTARTS=0
    LAST_RESTART_AT=""
    log "keeper started: checks every ${CHECK_SEC}s; restarts AnyDesk after ${BAD_AFTER_SEC}s not reachable with the internet up, at most once in ${MIN_GAP_SEC}s"
    sleep "${SETTLE_SEC}"
    while true; do
        now=$(uptime_s)
        state=$(anydesk_state)
        net=up
        if [ "${state}" = "online" ]; then
            bad_since=0
            note="AnyDesk is online"
        elif ! internet_ok; then
            net=DOWN
            bad_since=0
            note="AnyDesk is ${state} and there is no internet: nothing to do until it returns"
        else
            [ "${bad_since}" -eq 0 ] && bad_since=${now}
            note="AnyDesk is ${state} with the internet up"
            if [ $(( now - bad_since )) -ge "${BAD_AFTER_SEC}" ] && { [ "${last_restart}" -eq 0 ] || [ $(( now - last_restart )) -ge "${MIN_GAP_SEC}" ]; }; then
                if restart_anydesk "${state}"; then
                    RESTARTS=$(( RESTARTS + 1 ))
                    LAST_RESTART_AT=$(date '+%F %T')
                fi
                last_restart=$(uptime_s)
                bad_since=0
            fi
        fi
        if [ "${note}" != "${said}" ]; then log "${note}"; said=${note}; fi
        handles=$(service_handles)
        if [ "${handles}" -ge "${HANDLES_WARN}" ] && [ "${warned}" -eq 0 ]; then
            log "WARNING: AnyDesk's service has ${handles} file handles open (it stops working at 16,384); something is leaking them"
            warned=1
        fi
        [ "${handles}" -lt "${HANDLES_WARN}" ] && warned=0
        write_status "${state}" "${net}" "${handles}"
        sleep "${CHECK_SEC}"
    done
}

install_unit() {
    local dir=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
    mkdir -p "${dir}" "${STATE_DIR}"
    cat > "${dir}/${UNIT}" <<EOT
[Unit]
Description=RapidAlert remote-access keeper (restarts AnyDesk when it cannot be reached)
After=graphical-session.target
PartOf=graphical-session.target

[Service]
Type=simple
ExecStart=${SELF} --run
Restart=always
RestartSec=20
KillMode=process

[Install]
WantedBy=graphical-session.target
EOT
    systemctl --user daemon-reload &&
        systemctl --user enable "${UNIT}" >/dev/null 2>&1 &&
        systemctl --user restart "${UNIT}" || { echo "Could not start ${UNIT} (is the desktop session of $(id -un) running?)"; return 1; }
    echo "Installed ${dir}/${UNIT}"
    show_status
}

uninstall_unit() {
    systemctl --user disable --now "${UNIT}" 2>/dev/null
    rm -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/${UNIT}" "${STATUS}"
    systemctl --user daemon-reload
    echo "Removed ${UNIT}. AnyDesk itself was not touched."
}

show_status() {
    echo "keeper service: $(systemctl --user is-active "${UNIT}" 2>/dev/null) / $(systemctl --user is-enabled "${UNIT}" 2>/dev/null)"
    echo "AnyDesk now:    $(anydesk_state) | handles open in its service: $(service_handles)"
    [ -r "${STATUS}" ] && echo "last check:     $(cat "${STATUS}")"
    if [ -r "${LOG}" ]; then echo "log, last lines:"; tail -n 8 "${LOG}" | sed 's/^/    /'; fi
}

case "${1:-}" in
    --run)       run ;;
    --install)   install_unit ;;
    --uninstall) uninstall_unit ;;
    --status)    show_status ;;
    *)           echo "Usage: $0 --install | --status | --uninstall   (the service itself runs it with --run)"; exit 2 ;;
esac
