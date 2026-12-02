#!/bin/bash
# Daily health check (read-only). Prints OK/FAIL lines; routine alerts Vika only on FAIL.
cd "$(dirname "$0")"; PY=./pyenv/bin/python; rc=0
$PY yandex_mail.py health 2>&1 | tail -1 || rc=1
$PY yandex_calendar.py health 2>&1 | tail -1 || rc=1
$PY tg.py status 2>&1 | head -2 || rc=1
exit $rc
