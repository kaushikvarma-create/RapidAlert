# Sourced by run.sh, stop.sh and scripts/recreate_gpu_slice.sh as their first action.
#
# Those scripts kill processes by pattern, free port 7000 and stop the rapidalert unit. Run from a
# second checkout (a work tree, a copy) they would stop the LIVE system. So they continue only when
# this checkout is the one the installed unit runs from, or when no such unit exists.
#
# Expects RAPIDALERT_TREE (the checkout's top folder) to be set by the caller.

_ra_guard() {
  local unit_dir tree
  unit_dir="$(systemctl show -p WorkingDirectory --value rapidalert 2>/dev/null || true)"
  [[ -z "$unit_dir" ]] && return 0                       # no unit installed: nothing to protect
  tree="$(realpath -e "$RAPIDALERT_TREE" 2>/dev/null || echo "$RAPIDALERT_TREE")"
  unit_dir="$(realpath -e "$unit_dir" 2>/dev/null || echo "$unit_dir")"
  [[ "$tree" == "$unit_dir" ]] && return 0
  echo "Refused: this checkout ($tree) is not the one the rapidalert service runs from ($unit_dir)." >&2
  echo "This script stops processes and the service; running it here would stop the live system." >&2
  return 1
}
_ra_guard || exit 1
unset -f _ra_guard
