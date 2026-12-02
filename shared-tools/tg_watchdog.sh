#!/bin/bash
# Бесплатный сторож, раз в 5 минут, без ИИ. Если сборщик не жив - перезапуск.
# Если не запущен цикл обхода tg_poll_loop.sh - запуск.
# В рабочие часы (пн-пт 9:00-20:00 МСК): если state/poll_loop.heartbeat старше 20 минут
# (цикл с голосом может идти до ~10 мин, порог 20 мин это учитывает) - считаем цикл зависшим,
# останавливаем группу процессов и поднимаем заново (без двойного запуска, flock).
# Лог в logs/watchdog.log. Двойной сторож блокирует flock на state/tg_watchdog.lock.
cd "$(dirname "$0")" || exit 1
mkdir -p logs state
exec 8>state/tg_watchdog.lock
flock -n 8 || { echo "watchdog already running"; exit 0; }

work_hours() {
  local dow hh
  dow=$(TZ=Europe/Moscow date +%u)
  hh=$(TZ=Europe/Moscow date +%H)
  hh=$((10#$hh))
  [ "$dow" -le 5 ] && [ "$hh" -ge 9 ] && [ "$hh" -lt 20 ]
}

heartbeat_age() {
  # секунды с последней метки, или пусто если файла нет/он битый
  local hb
  [ -f state/poll_loop.heartbeat ] || { echo ""; return; }
  hb=$(tr -cd '0-9' < state/poll_loop.heartbeat)
  [ -n "$hb" ] || { echo ""; return; }
  echo $(( $(date +%s) - hb ))
}

start_poll_loop() {
  nohup setsid ./tg_poll_loop.sh >/dev/null 2>&1 < /dev/null &
  sleep 2
}

stop_poll_loop() {
  # аккуратно: один экземпляр цикла запускается через setsid, pid = лидер сессии/группы
  local pid i
  pid=$(pgrep -f '[t]g_poll_loop.sh' | head -n 1)
  [ -n "$pid" ] || return 0
  kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
  for i in 1 2 3 4 5 6 7 8 9 10; do
    flock -n state/tg_poll_loop.lock true 2>/dev/null && return 0
    sleep 1
  done
  kill -KILL -- "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
  sleep 1
}

while true; do
  if ! ./tg_bot_run.sh status 2>/dev/null | grep -q '^OK'; then
    echo "$(date '+%F %T') restart collector" >> logs/watchdog.log
    ./tg_bot_run.sh start >> logs/watchdog.log 2>&1
  fi
  if flock -n state/tg_poll_loop.lock true 2>/dev/null; then
    echo "$(date '+%F %T') restart poll loop (not running)" >> logs/watchdog.log
    start_poll_loop
  elif work_hours; then
    age=$(heartbeat_age)
    if [ -z "$age" ] || [ "$age" -gt 1200 ]; then
      echo "$(date '+%F %T') restart poll loop (heartbeat stale age=${age:-none}s)" >> logs/watchdog.log
      stop_poll_loop
      if flock -n state/tg_poll_loop.lock true 2>/dev/null; then
        start_poll_loop
      else
        echo "$(date '+%F %T') restart poll loop FAILED: lock still held" >> logs/watchdog.log
      fi
    fi
  fi
  sleep 300
done
