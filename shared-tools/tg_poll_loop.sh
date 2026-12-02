#!/bin/bash
# Обход чатов без ИИ: каждые 15 минут (границы :00 :15 :30 :45), только пн-пт с 9:00 до 20:00 МСК (последний цикл 19:45).
# Один цикл = tg_poll.py once: проверка Ники, Варвара, Сони, Зои, Веры и чатов без хозяина, один POST на webhook при новом.
# Секреты читает tg_poll.py из /workspace/shared-data/secrets, здесь их нет. Лог logs/poll_loop.log (счетчики, без текстов).
# Запуск: nohup setsid ./tg_poll_loop.sh >/dev/null 2>&1 &   Двойной запуск блокирует flock. Перезапускает tg_watchdog.sh.
cd "$(dirname "$0")" || exit 1
mkdir -p logs state
exec 9>state/tg_poll_loop.lock
flock -n 9 || { echo "poll loop already running"; exit 0; }
PY=./pyenv/bin/python; [ -x "$PY" ] || PY=python3
echo "$(date '+%F %T') poll loop start pid $$" >> logs/poll_loop.log
while true; do
  now=$(date +%s); next=$(( (now / 900 + 1) * 900 )); sleep $(( next - now ))
  # расшифровка голосовых (локально, бесплатно) перед обходом, каждый цикл, нужна и вечером для сводки 21:00. Нет новых голосовых - выход за долю секунды
  timeout 330 "$PY" tg_voice.py once --budget 240 >/dev/null 2>>logs/voice.log || echo "$(date '+%F %T') voice rc=$?" >> logs/poll_loop.log
  dow=$(TZ=Europe/Moscow date +%u); hh=$(TZ=Europe/Moscow date +%H); hh=$((10#$hh))
  if [ "$dow" -le 5 ] && [ "$hh" -ge 9 ] && [ "$hh" -lt 20 ]; then
    timeout 120 "$PY" tg_poll.py once >/dev/null 2>>logs/poll_loop.log || echo "$(date '+%F %T') poll rc=$?" >> logs/poll_loop.log
  fi
done
