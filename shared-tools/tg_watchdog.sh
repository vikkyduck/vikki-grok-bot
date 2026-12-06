#!/bin/bash
# Бесплатный сторож, раз в 5 минут, без ИИ. Если сборщик не жив - перезапуск.
# Если не запущен цикл обхода tg_poll_loop.sh - запуск.
# В рабочие часы (пн-пт 9:00-20:00 МСК): если state/poll_loop.heartbeat старше 20 минут
# (цикл с голосом может идти до ~10 мин, порог 20 мин это учитывает) - считаем цикл зависшим,
# останавливаем группу процессов и поднимаем заново (без двойного запуска, flock).
# Лог в logs/watchdog.log. Двойной сторож блокирует flock на state/tg_watchdog.lock.
# 06.12.2026: кода с GitHub сторож больше не тянет (выкладка вручную, tg_deploy.sh).
# Блокировку сторожа (fd 8) дочерние процессы больше не наследуют: иначе после смерти сторожа ее держали
# сборщик и цикл обхода, и новый сторож молча не запускался. Тревоги говорят, что сделано на самом деле.
cd "$(dirname "$0")" || exit 1
mkdir -p logs state
PY=./pyenv/bin/python; [ -x "$PY" ] || PY=python3
exec 8>state/tg_watchdog.lock
flock -n 8 || { echo "watchdog already running"; exit 0; }

alert_owner() {
  "$PY" tg_bot.py alert-owner --reason "$1" --detail "$2" >> logs/watchdog.log 2>&1 8>&- || true
}

clear_alert() {
  "$PY" tg_bot.py alert-owner --reason "$1" --clear >/dev/null 2>&1 8>&- || true
}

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

collector_ok() {
  ./tg_bot_run.sh status 2>/dev/null 8>&- | grep -q '^OK'
}

start_poll_loop() {
  nohup setsid ./tg_poll_loop.sh >/dev/null 2>&1 < /dev/null 8>&- &
  sleep 2 8>&-
}

stop_poll_loop() {
  # аккуратно: один экземпляр цикла запускается через setsid, pid = лидер сессии/группы
  local pid i
  pid=$(pgrep -f '[t]g_poll_loop.sh' | head -n 1)
  [ -n "$pid" ] || return 0
  kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
  for i in 1 2 3 4 5 6 7 8 9 10; do
    flock -n state/tg_poll_loop.lock true 2>/dev/null && return 0
    sleep 1 8>&-
  done
  kill -KILL -- "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
  sleep 1 8>&-
}

col_fail=0
while true; do
  if collector_ok; then
    col_fail=0
    clear_alert collector-down
  elif flock -n state/tg_supervisor.lock true 2>/dev/null; then
    # супервизора нет: запускаем и через 30 секунд проверяем, помогло ли
    echo "$(date '+%F %T') collector: supervisor not running, start" >> logs/watchdog.log
    ./tg_bot_run.sh start >> logs/watchdog.log 2>&1 8>&-
    sleep 30 8>&-
    if collector_ok; then
      alert_owner "collector-down" "Сборщик чатов был остановлен, сторож запустил его заново, сейчас он работает."
    else
      alert_owner "collector-down" "Сборщик чатов не работает, перезапуск не помог. $(./tg_bot_run.sh status 2>&1 8>&- | head -n 2 | tr '\n' ' ' | cut -c1-300)"
    fi
  else
    # супервизор жив, а сборщик не опрашивает Telegram: перезапуск не поможет, нужна причина (409, 401, сеть).
    # Тревога со второй проверки подряд, чтобы не будить Вику из-за паузы между перезапусками.
    col_fail=$((col_fail + 1))
    echo "$(date '+%F %T') collector: supervisor alive, health FAIL x${col_fail}" >> logs/watchdog.log
    if [ "$col_fail" -ge 2 ]; then
      alert_owner "collector-down" "Сборщик чатов запущен, но не читает Telegram больше 5 минут. $(./tg_bot_run.sh status 2>&1 8>&- | head -n 2 | tr '\n' ' ' | cut -c1-300) Лог: logs/tg_bot_collector.log"
    fi
  fi
  if flock -n state/tg_poll_loop.lock true 2>/dev/null; then
    echo "$(date '+%F %T') restart poll loop (not running)" >> logs/watchdog.log
    start_poll_loop
    alert_owner "poll-loop-down" "Цикл обхода чатов не работал, сторож его поднял."
  elif work_hours; then
    age=$(heartbeat_age)
    if [ -z "$age" ] || [ "$age" -gt 1200 ]; then
      echo "$(date '+%F %T') restart poll loop (heartbeat stale age=${age:-none}s)" >> logs/watchdog.log
      stop_poll_loop
      if flock -n state/tg_poll_loop.lock true 2>/dev/null; then
        start_poll_loop
        alert_owner "poll-loop-stale" "Цикл обхода завис (нет пульса больше 20 минут). Сторож перезапустил его."
      else
        echo "$(date '+%F %T') restart poll loop FAILED: lock still held" >> logs/watchdog.log
      fi
    fi
  fi
  sleep 300 8>&-
done
