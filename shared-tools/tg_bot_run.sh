#!/bin/bash
# Supervisor for the tg_bot.py collector. Usage: ./tg_bot_run.sh start|stop|status|loop
# start = background (nohup, restarts after a crash). Double start is blocked by locks.
# Pause before a restart grows 5s, 10s, 20s ... up to 5 min, and drops back to 5s after 10 min of normal work:
# a revoked token or a dead proxy no longer means several restarts per second and a growing log.
# Token: env TG_EVA_READER_BOT_TOKEN or the box secrets file (box_env.py). Each restart reads it again.
cd "$(dirname "$0")" || exit 1
mkdir -p state logs
PY=./pyenv/bin/python; [ -x "$PY" ] || PY=python3
SELF=./$(basename "$0")
SUP_LOCK=state/tg_supervisor.lock
COL_LOCK=state/tg_collector.lock

have_token() { [ -n "$TG_EVA_READER_BOT_TOKEN" ] || "$PY" box_env.py has TG_EVA_READER_BOT_TOKEN >/dev/null 2>&1; }
locks_free() { flock -n "$SUP_LOCK" true 2>/dev/null && flock -n "$COL_LOCK" true 2>/dev/null; }

case "$1" in
  start)
    have_token || { echo "ERROR: no token: env TG_EVA_READER_BOT_TOKEN is empty and the secrets file has none (run tg_ensure.sh in an agent session)"; exit 1; }
    if ! flock -n "$SUP_LOCK" true 2>/dev/null; then echo "already running"; exit 0; fi
    nohup setsid "$SELF" loop >> logs/tg_bot_supervisor.log 2>&1 < /dev/null 8>&- 9>&- &
    sleep 3; "$PY" tg_bot.py health ;;
  loop)
    exec 9>"$SUP_LOCK"; flock -n 9 || { echo "supervisor already running"; exit 0; }
    echo "$(date '+%F %T') supervisor start pid $$"
    delay=5
    while true; do
      t0=$(date +%s)
      "$PY" tg_bot.py collect 9>&-; rc=$?
      ran=$(( $(date +%s) - t0 ))
      [ "$ran" -ge 600 ] && delay=5
      echo "$(date '+%F %T') collector exited rc=$rc after ${ran}s, restart in ${delay}s"
      sleep "$delay" 9>&-
      delay=$(( delay * 2 )); [ "$delay" -gt 300 ] && delay=300
    done ;;
  stop)
    pkill -f "tg_bot_run.sh loop"; pkill -f "tg_bot.py collect"
    for i in 1 2 3 4 5 6 7 8 9 10; do locks_free && { echo stopped; exit 0; }; sleep 1; done
    pkill -KILL -f "tg_bot_run.sh loop"; pkill -KILL -f "tg_bot.py collect"; sleep 1
    if locks_free; then echo stopped; else echo "WARNING: stopped, but a lock is still held (state/tg_supervisor.lock or state/tg_collector.lock)"; exit 1; fi ;;
  status) "$PY" tg_bot.py health ;;
  *) echo "usage: $0 start|stop|status"; exit 1 ;;
esac
