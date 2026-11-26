#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
#  RapidAlert cool-down guard (runs as root, installed by setup_always_on.sh)
#
#  The board switches itself OFF at 114 C and then stays off until someone
#  replugs it. This guard acts well before that:
#
#    hottest sensor >= TRIP_C (98) for 15 s
#        -> stop RapidAlert and its two model containers, so the board idles
#        -> mail: "stopped to cool down"
#    hottest sensor <= GOOD_C (75), and it stays there for 10 minutes
#        -> start RapidAlert again
#        -> mail: "restarted after cool-down"
#
#  It never powers off or restarts the MACHINE. It only stops and starts the
#  application. If the board does not cool to GOOD_C within 45 minutes but
#  is at or below 85 C, RapidAlert is started anyway (a hot afternoon must
#  not mean a silent site for hours); if it is still hotter than that with
#  everything stopped, it stays stopped and a mail goes out every 30 minutes:
#  then the fan or the enclosure needs a person.
#
#  Log:    /var/log/rapidalert-thermal-guard.log
#  Status: /run/rapidalert-thermal-guard.status
#
#  Test without touching anything:
#     DRY_RUN=1 THERMAL_TEMP_FILE=/path/to/file-with-a-number ./rapidalert-thermal-guard.sh
# ═══════════════════════════════════════════════════════════════════
set -u
TRIP_C=${TRIP_C:-98}                      # stop the application at or above this
TRIP_HOLD=${TRIP_HOLD:-3}                 # ... for this many readings in a row (5 s apart)
GOOD_C=${GOOD_C:-75}                      # "cooled down" means at or below this
WAIT_AFTER_GOOD_SEC=${WAIT_AFTER_GOOD_SEC:-600}     # and staying there this long before the restart
FORCE_AFTER_SEC=${FORCE_AFTER_SEC:-2700}  # after this long stopped, restart anyway if ...
FORCE_BELOW_C=${FORCE_BELOW_C:-85}        # ... at or below this
STILL_HOT_MAIL_SEC=${STILL_HOT_MAIL_SEC:-1800}
POLL_SEC=${POLL_SEC:-5}
DRY_RUN=${DRY_RUN:-0}
THERMAL_TEMP_FILE=${THERMAL_TEMP_FILE:-}  # tests: read the temperature (whole degrees) from this file

RUN_USER=clove
REPO=/home/clove/RapidAlert
SERVICE=rapidalert
CONTAINERS="rapidalert_vllm_0 rapidalert_vllm_1"
if [ "${DRY_RUN}" = "1" ]; then
    LOG=${LOG:-/dev/stdout}; STATUS=${STATUS:-/dev/null}
else
    LOG=/var/log/rapidalert-thermal-guard.log; STATUS=/run/rapidalert-thermal-guard.status
fi

log()  { echo "$(date '+%F %T') $*" >> "${LOG}"; }
now()  { cut -d. -f1 /proc/uptime; }
run()  { if [ "${DRY_RUN}" = "1" ]; then log "DRY RUN, would run: $*"; else "$@" >/dev/null 2>&1; fi; }

hottest() {
    if [ -n "${THERMAL_TEMP_FILE}" ]; then cat "${THERMAL_TEMP_FILE}" 2>/dev/null || echo 0; return; fi
    local max=0 t z
    for z in /sys/class/thermal/thermal_zone*/temp; do
        t=$(cat "$z" 2>/dev/null) || continue
        t=$(( t / 1000 ))
        [ "$t" -gt "$max" ] && max=$t
    done
    echo "$max"
}
fan_rpm() { cat /sys/class/hwmon/hwmon*/rpm 2>/dev/null | head -1; }

mail() {                                  # event, title, message, warning(0/1), action, detail...
    local event=$1 title=$2 message=$3 warning=$4 action=$5; shift 5
    local args=(--event "$event" --title "$title" --message "$message" --action "$action")
    [ "$warning" = "1" ] && args+=(--warning)
    local d; for d in "$@"; do args+=(--detail "$d"); done
    if [ "${DRY_RUN}" = "1" ]; then log "DRY RUN, would mail: ${title} | $*"; return; fi
    ( runuser -u "${RUN_USER}" -- python3 "${REPO}/scripts/send_status_mail.py" "${args[@]}" >> "${LOG}" 2>&1 & )
}

write_status() {                          # state, temperature
    [ "${STATUS}" = "/dev/null" ] && return
    echo "{\"checked_at\": \"$(date '+%F %T')\", \"state\": \"$1\", \"hottest_c\": $2, \"stop_at_c\": ${TRIP_C}, \"restart_at_c\": ${GOOD_C}, \"cooldowns_since_boot\": ${COOLDOWNS}}" > "${STATUS}.tmp" \
        && chmod 644 "${STATUS}.tmp" && mv "${STATUS}.tmp" "${STATUS}"
}

STATE=RUNNING
HOT_COUNT=0
COOLDOWNS=0
STOPPED_AT=0; GOOD_SINCE=0; PEAK=0; LAST_HOT_MAIL=0; WE_STOPPED_IT=0
log "cool-down guard started: stop RapidAlert at ${TRIP_C} C, restart ${WAIT_AFTER_GOOD_SEC}s after it is back at ${GOOD_C} C or below"

while true; do
    T=$(hottest)
    NOW=$(now)
    if [ "${STATE}" = "RUNNING" ]; then
        if [ "${T}" -ge "${TRIP_C}" ]; then HOT_COUNT=$(( HOT_COUNT + 1 )); else HOT_COUNT=0; fi
        if [ "${HOT_COUNT}" -ge "${TRIP_HOLD}" ]; then
            COOLDOWNS=$(( COOLDOWNS + 1 )); STOPPED_AT=${NOW}; GOOD_SINCE=0; PEAK=${T}; LAST_HOT_MAIL=${NOW}
            if [ "${DRY_RUN}" = "1" ] || systemctl is-active --quiet "${SERVICE}"; then WE_STOPPED_IT=1; else WE_STOPPED_IT=0; fi
            log "HOT: ${T} C for $(( TRIP_HOLD * POLL_SEC )) s -> stopping RapidAlert and the model containers (cool-down ${COOLDOWNS} since boot)"
            run systemctl stop "${SERVICE}"
            # shellcheck disable=SC2086
            run docker stop -t 20 ${CONTAINERS}
            mail THERMAL_STOP "RapidAlert stopped to cool down: ${T}°C" \
                "The Thor reached ${T}°C (it switches itself off at 114°C). RapidAlert and its model containers have been stopped so the board can cool. Cameras are NOT being analysed until it restarts. It restarts by itself 10 minutes after the temperature is back at ${GOOD_C}°C or below." \
                1 "Nothing to do now. If this keeps happening, check the fan, the air intake and where the box sits (closed cabinet, sun, dust)." \
                "Hottest sensor=${T}°C" "Stops at=${TRIP_C}°C" "Restarts=10 min after ${GOOD_C}°C or below" "Fan=$(fan_rpm) rpm" "Cool-downs since the machine started=${COOLDOWNS}"
            STATE=COOLING; HOT_COUNT=0
        fi
    else
        [ "${T}" -gt "${PEAK}" ] && PEAK=${T}
        STOPPED_FOR=$(( NOW - STOPPED_AT ))
        RESUME=""
        if [ "${T}" -le "${GOOD_C}" ]; then
            [ "${GOOD_SINCE}" -eq 0 ] && { GOOD_SINCE=${NOW}; log "cooled to ${T} C; restarting in ${WAIT_AFTER_GOOD_SEC}s if it stays at or below ${GOOD_C} C"; }
            [ $(( NOW - GOOD_SINCE )) -ge "${WAIT_AFTER_GOOD_SEC}" ] && RESUME="cooled to ${T}°C and stayed there for $(( WAIT_AFTER_GOOD_SEC / 60 )) minutes"
        else
            [ "${GOOD_SINCE}" -ne 0 ] && log "back above ${GOOD_C} C (${T} C): waiting again"
            GOOD_SINCE=0
        fi
        if [ -z "${RESUME}" ] && [ "${STOPPED_FOR}" -ge "${FORCE_AFTER_SEC}" ] && [ "${T}" -le "${FORCE_BELOW_C}" ]; then
            RESUME="did not get down to ${GOOD_C}°C in $(( FORCE_AFTER_SEC / 60 )) minutes but is at ${T}°C, below the ${FORCE_BELOW_C}°C limit for starting anyway"
        fi
        if [ -n "${RESUME}" ]; then
            log "RESTART after $(( STOPPED_FOR / 60 )) min stopped (peak ${PEAK} C, now ${T} C): ${RESUME}"
            if [ "${WE_STOPPED_IT}" = "1" ]; then run systemctl start "${SERVICE}"; else log "RapidAlert was not running when the cool-down began: not starting it"; fi
            mail THERMAL_RESTART "RapidAlert restarted after cooling down" \
                "RapidAlert has been started again: the board ${RESUME}. The model containers take about 8 minutes to load before cameras are analysed again." \
                0 "Nothing to do." \
                "Stopped for=$(( STOPPED_FOR / 60 )) min" "Hottest during the stop=${PEAK}°C" "Temperature now=${T}°C" "Fan=$(fan_rpm) rpm" "Cool-downs since the machine started=${COOLDOWNS}"
            STATE=RUNNING; HOT_COUNT=0
        elif [ $(( NOW - LAST_HOT_MAIL )) -ge "${STILL_HOT_MAIL_SEC}" ] && [ "${T}" -gt "${GOOD_C}" ]; then
            LAST_HOT_MAIL=${NOW}
            log "still ${T} C after $(( STOPPED_FOR / 60 )) min with RapidAlert stopped"
            mail THERMAL_STILL_HOT "Thor is still hot with RapidAlert stopped: ${T}°C" \
                "RapidAlert has been stopped for $(( STOPPED_FOR / 60 )) minutes and the board is still at ${T}°C. With nothing running it should be far cooler, so the cooling itself needs attention." \
                1 "Someone should check the fan is spinning, the air intake is clear and the box is not in a closed cabinet or in the sun." \
                "Stopped for=$(( STOPPED_FOR / 60 )) min" "Hottest during the stop=${PEAK}°C" "Temperature now=${T}°C" "Fan=$(fan_rpm) rpm"
        fi
    fi
    write_status "${STATE}" "${T}"
    sleep "${POLL_SEC}"
done
