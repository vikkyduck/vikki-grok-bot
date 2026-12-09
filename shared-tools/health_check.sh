#!/bin/bash
# Daily health check (read-only). Prints one line per check; exit 1 if any check failed (routine alerts Vika on FAIL).
# 06.12.2026: the exit code used to come from tail/head, so the script always said 0. Telegram is checked through
# tg_bot.py (the reader that works), not tg.py (user API, not configured). pyenv and faster-whisper are checked too:
# after "Update Bot's Computer" they are gone until ./setup.sh.
cd "$(dirname "$0")" || exit 1
PY=./pyenv/bin/python; [ -x "$PY" ] || PY=python3
rc=0

check() {  # name lines command... : prints the command's last line (or first N lines for tg), the exit code is the command's own
  local name=$1 lines=$2 out code; shift 2
  out=$("$@" 2>&1); code=$?
  if [ "$lines" = last ]; then out=$(printf '%s\n' "$out" | grep -v '^[[:space:]]*$' | tail -n 1)
  else out=$(printf '%s\n' "$out" | head -n "$lines"); fi
  [ "$code" -eq 0 ] || { rc=1; out="FAIL (код $code): $out"; }
  printf '%s: %s\n' "$name" "$out"
}

if [ -x ./pyenv/bin/python ]; then echo "pyenv: OK"; else echo "pyenv: FAIL нет ./pyenv, запусти ./setup.sh"; rc=1; fi
if [ -e state/mail_watch.on ]; then
  check mail last "$PY" yandex_mail.py health
else
  # 09.12.2026: прокси Grok обрывает IMAP, проверка почты в цикле выключена (см. tg_mail_poll.py), письма приходят пересылкой.
  # Сбоем бокса это не считается. Вернуть проверку: создать файл state/mail_watch.on
  echo "mail: OFF (почта по IMAP выключена 09.12, письма приходят пересылкой на адрес ботов)"
fi
check calendar last "$PY" yandex_calendar.py health
check telegram 6 "$PY" tg_bot.py health
check voice last "$PY" -c "import faster_whisper; print('OK faster-whisper')"
exit $rc
