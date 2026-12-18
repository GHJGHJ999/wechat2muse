#!/usr/bin/env bash
# Warm wait: after sending a reply, the worker stays alive for a short
# idle window instead of exiting, so a follow-up message from the user
# is handled by the already-warm worker (context loaded) instead of
# paying a full cold start per message.
#
# Protocol: this script owns the marker file $STATE_DIR/ilink-warm.json
# ({since, activity, heartbeat, until}). While the marker's heartbeat
# is fresh, the hook script does NOT wake a second worker for newly
# landed batches — this waiter sees the pending file within a fraction
# of a second and the worker claims it. If the worker dies, the
# heartbeat goes stale and the hook resumes normal waking on its own
# (self-healing).
#
# Run it once after each reply. It blocks, refreshing the heartbeat,
# and prints exactly one line:
#   NEW_MESSAGES  a batch is waiting in the pending queue — claim it
#                 and handle it WITHOUT re-reading context files
#   IDLE_TIMEOUT  nobody spoke for ILINK_WARM_IDLE seconds — exit
#   TOTAL_CAP     this warm session hit ILINK_WARM_TOTAL seconds
#                 since it started — exit (next message wakes fresh)
#
# Two clocks, on purpose (1.5): the queue is looked at every
# ILINK_WARM_POLL seconds (default 0.25 — a follow-up is noticed in a
# quarter of a second, it used to take up to 5), but the marker is only
# rewritten every ILINK_WARM_HEARTBEAT seconds (default 5; the hook
# treats a marker as dead after 45). A look at the queue is one
# `test -s` — no process is forked for it except the sleep — so the
# fast cadence costs next to nothing; the jq that parses the queue runs
# only when the file is non-empty.
#
# Env: ILINK_HOOK_STATE_DIR (legacy alias ILINK_HOOK_STATE),
#      ILINK_WARM_IDLE (default 180), ILINK_WARM_TOTAL (default 1800),
#      ILINK_WARM_POLL (default 0.25; decimals allowed, whole seconds
#      where `sleep` has no fractions), ILINK_WARM_HEARTBEAT (default 5,
#      clamped to 1..15).
set -uo pipefail
# M-04 (same as ilink-watch.sh): the warm marker is written via a
# tmp file + mv, so the umask decides its mode — 077 keeps it 0600.
umask 077

STATE_DIR=${ILINK_HOOK_STATE_DIR:-${ILINK_HOOK_STATE:-$HOME/hooks/state}}
WARM=$STATE_DIR/ilink-warm.json
PENDING=$STATE_DIR/ilink-pending.json
IDLE=${ILINK_WARM_IDLE:-180}
TOTAL=${ILINK_WARM_TOTAL:-1800}

DEFAULT_POLL=0.25
POLL=${ILINK_WARM_POLL:-$DEFAULT_POLL}
# A plain decimal number that is not zero; anything else (empty, text,
# "0", "1.2.3", a negative) falls back to the default instead of
# spinning without a pause or failing the loop.
case "$POLL" in
  ''|*[!0-9.]*|.|*.*.*) POLL=$DEFAULT_POLL ;;
esac
case "$POLL" in
  *[1-9]*) ;;
  *) POLL=$DEFAULT_POLL ;;
esac
# `sleep` without fractions (old BSD / busybox): whole seconds, at least 1.
if ! sleep 0.001 2>/dev/null; then
  POLL=${POLL%%.*}
  case "$POLL" in ''|0) POLL=1 ;; esac
fi

HEARTBEAT=${ILINK_WARM_HEARTBEAT:-5}
case "$HEARTBEAT" in ''|*[!0-9]*) HEARTBEAT=5 ;; esac
[ "$HEARTBEAT" -lt 1 ] && HEARTBEAT=1
[ "$HEARTBEAT" -gt 15 ] && HEARTBEAT=15

# The clock without a fork: bash has strftime built in (4.2+); older
# shells (macOS 3.2) fall back to date(1). The loop runs this every tick.
if printf -v NOW '%(%s)T' -1 2>/dev/null; then
  tick_now() { printf -v NOW '%(%s)T' -1; }
else
  tick_now() { NOW=$(date +%s); }
fi

now_s=$(date +%s)
# Continue `since` from an existing marker so the total cap spans the
# whole warm session across successive waits; a marker left by a dead
# session has its cap in the past and ends this call immediately.
since=$now_s
if [ -f "$WARM" ]; then
  prev=$(jq -r '.since // empty' "$WARM" 2>/dev/null || true)
  [ -n "$prev" ] && since=$prev
fi
activity=$now_s
cap=$((since + TOTAL))
deadline=$((activity + IDLE))
[ "$deadline" -gt "$cap" ] && deadline=$cap

write_marker() {
  local tmp="$WARM.tmp.$$"
  jq -n --argjson s "$since" --argjson a "$activity" \
        --argjson h "$(date +%s)" --argjson u "$cap" \
        '{since: $s, activity: $a, heartbeat: $h, until: $u}' \
        > "$tmp" 2>/dev/null && mv "$tmp" "$WARM" 2>/dev/null || true
}
write_marker

last_beat=$now_s
# A non-empty pending file that holds no messages (a stray "{}") is
# re-parsed about once a second, not every tick.
recheck_after=0
while :; do
  tick_now
  n=$NOW
  if [ -s "$PENDING" ] && [ "$n" -ge "$recheck_after" ]; then
    cnt=$(jq '[.msgs[]?] | length' "$PENDING" 2>/dev/null || echo 0)
    if [ "${cnt:-0}" -gt 0 ] 2>/dev/null; then
      # Keep the marker: its heartbeat going stale is what re-arms the
      # hook if this worker dies before claiming the batch.
      echo NEW_MESSAGES
      exit 0
    fi
    recheck_after=$((n + 1))
  fi
  if [ "$n" -ge "$deadline" ]; then
    rm -f "$WARM"
    if [ "$n" -ge "$cap" ]; then echo TOTAL_CAP; else echo IDLE_TIMEOUT; fi
    exit 0
  fi
  if [ $((n - last_beat)) -ge "$HEARTBEAT" ]; then
    write_marker
    last_beat=$n
  fi
  sleep "$POLL"
done
