#!/bin/bash
# Идемпотентный автоподъем (новый файл 02.12.2026, Варвар). Cron/systemd/supervisor на коробке нет: после перезагрузки или замены коробки сами процессы не поднимутся.
# Этот скрипт безопасно вызывать откуда угодно и сколько угодно раз (начало любой сессии бота, любая routine, ручной запуск):
# если сторож tg_watchdog.sh жив - ничего не делает. Если нет - запускает его, а сторож за ~секунды поднимет сборщик и цикл обхода (оба под flock, дублей не будет).
# Нужна env TG_EVA_READER_BOT_TOKEN (в сессиях агентов она есть). Токен не печатается. Лог: logs/ensure.log
cd "$(dirname "$0")" || exit 1
mkdir -p logs state
if pgrep -f '[t]g_watchdog.sh' >/dev/null 2>&1; then echo "watchdog alive"; exit 0; fi
exec 8>state/tg_ensure.lock; flock -n 8 || { echo "ensure already running"; exit 0; }
pgrep -f '[t]g_watchdog.sh' >/dev/null 2>&1 && { echo "watchdog alive"; exit 0; }
[ -n "$TG_EVA_READER_BOT_TOKEN" ] || { echo "$(date '+%F %T') ensure: NO TOKEN env, cannot start" >> logs/ensure.log; echo "ERROR: env TG_EVA_READER_BOT_TOKEN is not set"; exit 1; }
echo "$(date '+%F %T') ensure: watchdog not running, starting" >> logs/ensure.log
nohup setsid ./tg_watchdog.sh >/dev/null 2>&1 8>&- < /dev/null &
sleep 3; echo "watchdog started"
