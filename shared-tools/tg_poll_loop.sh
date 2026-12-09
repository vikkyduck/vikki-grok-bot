#!/bin/bash
# Обход чатов без ИИ: каждые 15 минут (границы :00 :15 :30 :45), только пн-пт с 9:00 до 20:00 МСК (последний цикл 19:45).
# Один цикл = tg_poll.py once: проверка Ники, Варвара, Сони, Зои, Веры и чатов без хозяина, один POST на webhook при новом.
# Почта <PERSON>: после обхода чатов в том же цикле tg_mail_poll.py once (state/cursors/mail-watch.json).
# Комментарии Rushes: после почты в том же цикле tg_rushes_poll.py once (ссылки state/rushes_links.json, курсор state/cursors/rushes.json). Ошибка Rushes не мешает чатам и почте.
# Секреты читает tg_poll.py из /workspace/shared-data/secrets, здесь их нет. Лог logs/poll_loop.log (счетчики, без текстов).
# Встречи КАМ: kam_meetings.py once в 20:00-22:59 МСК пн-пт (раз в день, state/kam_meetings_state.json).
# Запуск: nohup setsid ./tg_poll_loop.sh >/dev/null 2>&1 &   Двойной запуск блокирует flock. Перезапускает tg_watchdog.sh.
cd "$(dirname "$0")" || exit 1
mkdir -p logs state
exec 9>state/tg_poll_loop.lock
flock -n 9 || { echo "poll loop already running"; exit 0; }
PY=./pyenv/bin/python; [ -x "$PY" ] || PY=python3
# 09.12.2026: в строке 'шаг || echo "$(date ...) шаг rc=$?"' bash сначала выполняет $(date ...), и $? становится кодом date, то есть 0.
# Поэтому при любом сбое в логе стояло "rc=0", и tg_loop_guard.py не видел коды 3 и 124. Обертка отдает дальше код упавшего шага.
date() { local rc=$?; command date "$@"; return "$rc"; }
echo "$(date '+%F %T') poll loop start pid $$" >> logs/poll_loop.log
date +%s > state/poll_loop.heartbeat   # сразу при старте, чтобы сторож не принял только что поднятый цикл за зависший
while true; do
  # ВМ бокса замораживается снапшотом, когда нет активности (02.12.2026: дыра 15:02-17:09). Длинный sleep тогда просыпается с опозданием на все время заморозки.
  # Поэтому ждем границу по настенным часам короткими шагами по 15 сек: после разморозки цикл стартует в течение ~15 сек, курсоры подберут все пропущенное.
  now=$(date +%s); next=$(( (now / 900 + 1) * 900 ))
  while [ "$(date +%s)" -lt "$next" ]; do sleep 15 9>&-; done
  late=$(( $(date +%s) - next ))
  [ "$late" -gt 120 ] && echo "$(date '+%F %T') WAKE-LATE: цикл ${late} сек позже границы (ВМ была заморожена), выполняю сразу, сообщения подберутся курсорами" >> logs/poll_loop.log
  date +%s > state/poll_loop.heartbeat   # метка жизни цикла (health: свежесть файла, в рабочие часы не старше 20 мин)
  # расшифровка голосовых (локально, бесплатно) перед обходом, каждый цикл, нужна и вечером для сводки 21:00. Нет новых голосовых - выход за долю секунды
  timeout 330 "$PY" tg_voice.py once --budget 240 --max-audio 600 >/dev/null 2>>logs/voice.log || echo "$(date '+%F %T') voice rc=$?" >> logs/poll_loop.log
  dow=$(TZ=Europe/Moscow date +%u); hh=$(TZ=Europe/Moscow date +%H); hh=$((10#$hh))
  if [ "$dow" -le 5 ] && [ "$hh" -ge 9 ] && [ "$hh" -lt 20 ]; then
    timeout 120 "$PY" tg_poll.py once >/dev/null 2>>logs/poll_loop.log || echo "$(date '+%F %T') poll rc=$?" >> logs/poll_loop.log
    # почта <PERSON> (<EMAIL>): бесплатная проверка без ИИ, новое письмо = POST на webhook Ники, нет нового - тишина. Ошибка почты не мешает обходу чатов
    timeout 120 "$PY" tg_mail_poll.py once >/dev/null 2>>logs/poll_loop.log || echo "$(date '+%F %T') mail rc=$?" >> logs/poll_loop.log
    # комментарии Rushes по публичным share-ссылкам (без логина, без ИИ): новое = POST на webhook Ники, нет нового - тишина. Ошибка Rushes не мешает чатам и почте
    timeout 120 "$PY" tg_rushes_poll.py once >/dev/null 2>>logs/poll_loop.log || echo "$(date '+%F %T') rushes rc=$?" >> logs/poll_loop.log
  fi
  # встречи КАМ на завтра (в пятницу - на понедельник): бесплатный скрипт без ИИ, один раз в день с 20:00 МСК, догоняющий каждые 15 минут до 23:00, если бокс проснулся позже.
  # Повторы за одну дату гасит state/kam_meetings_state.json (SKIP за долю секунды). Нет КАМ-встреч - тишина. Ошибка не мешает остальному.
  if [ "$dow" -le 5 ] && [ "$hh" -ge 20 ] && [ "$hh" -lt 23 ]; then
    timeout 120 "$PY" kam_meetings.py once >/dev/null 2>>logs/poll_loop.log || echo "$(date '+%F %T') kam_meetings rc=$?" >> logs/poll_loop.log
  fi
  # 09.12.2026: шаг падает 3 цикла подряд - тревога Вике через бота (tg_loop_guard.py, причина loop-<шаг>), шаг снова прошел - тревога снята.
  # Раньше сбой оставался строкой "rc=" в этом логе: проверка почты падала больше суток, и никто не знал.
  # В --ran шаги, которые были в этом цикле. Окна те же, что в двух if выше: поменяешь окно там - поправь и здесь.
  ran=voice
  if [ "$dow" -le 5 ] && [ "$hh" -ge 9 ] && [ "$hh" -lt 20 ]; then ran="$ran poll mail rushes"; fi
  if [ "$dow" -le 5 ] && [ "$hh" -ge 20 ] && [ "$hh" -lt 23 ]; then ran="$ran kam_meetings"; fi
  timeout 60 "$PY" tg_loop_guard.py --ran "$ran" >/dev/null 2>>logs/poll_loop.log || echo "$(date '+%F %T') guard rc=$?" >> logs/poll_loop.log
done
