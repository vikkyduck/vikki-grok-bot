#!/bin/bash
# Supervisor for the tg_bot.py collector. Usage: ./tg_bot_run.sh start|stop|status|loop
# start = background (nohup, restarts after crash). Needs env TG_EVA_READER_BOT_TOKEN. Double start is blocked by locks.
cd "$(dirname "$0")"; mkdir -p state logs
PY=./pyenv/bin/python; [ -x "$PY" ] || PY=python3
SUP_LOCK=state/tg_supervisor.lock
case "$1" in
  start)
    [ -n "$TG_EVA_READER_BOT_TOKEN" ] || { echo "ERROR: env TG_EVA_READER_BOT_TOKEN is not set"; exit 1; }
    if ! flock -n "$SUP_LOCK" true 2>/dev/null; then echo "already running"; exit 0; fi
    nohup setsid "$0" loop >> logs/tg_bot_supervisor.log 2>&1 < /dev/null &
    sleep 3; $PY tg_bot.py health ;;
  loop)
    exec 9>"$SUP_LOCK"; flock -n 9 || { echo "supervisor already running"; exit 0; }
    echo "$(date '+%F %T') supervisor start pid $$"
    while true; do
      $PY tg_bot.py collect; rc=$?
      echo "$(date '+%F %T') collector exited rc=$rc"
    done ;;
  stop)
    pkill -f "tg_bot_run.sh loop" ; pkill -f "tg_bot.py collect"; echo stopped ;;
  status) $PY tg_bot.py health ;;
  *) echo "usage: $0 start|stop|status"; exit 1 ;;
esac
