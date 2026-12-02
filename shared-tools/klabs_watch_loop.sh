#!/bin/bash
# КЛАБС-сторож Сони без ИИ: каждые 10 минут klabs_watch.py (эфир через час, agentUpdates раз в час). Окно 8:00-22:59 МСК, все дни.
# Запуск: nohup setsid ./klabs_watch_loop.sh >/dev/null 2>&1 &   Двойной запуск блокирует flock. Лог logs/klabs_watch.log
cd "$(dirname "$0")" || exit 1
mkdir -p logs state
exec 9>state/klabs_watch_loop.lock
flock -n 9 || exit 0
echo "$(date '+%F %T') klabs loop start pid $$" >> logs/klabs_watch.log
while true; do
  hh=$(TZ=Europe/Moscow date +%H); hh=$((10#$hh))
  if [ "$hh" -ge 8 ] && [ "$hh" -lt 23 ]; then timeout 200 python3 klabs_watch.py; fi
  now=$(date +%s); sleep $(( (now / 600 + 1) * 600 - now ))
done
