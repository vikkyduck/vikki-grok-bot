#!/bin/bash
# Бесплатный сторож, раз в 5 минут, без ИИ. Если сборщик не жив - перезапуск. Если не запущен цикл обхода tg_poll_loop.sh - запуск. Лог в logs/watchdog.log
cd "$(dirname "$0")"
while true; do
  if ! ./tg_bot_run.sh status 2>/dev/null | grep -q '^OK'; then
    echo "$(date '+%F %T') restart collector" >> logs/watchdog.log
    ./tg_bot_run.sh start >> logs/watchdog.log 2>&1
  fi
  if flock -n state/tg_poll_loop.lock true 2>/dev/null; then
    echo "$(date '+%F %T') restart poll loop" >> logs/watchdog.log
    nohup setsid ./tg_poll_loop.sh >/dev/null 2>&1 < /dev/null &
    sleep 2
  fi
  sleep 300
done
