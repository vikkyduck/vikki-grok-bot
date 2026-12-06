#!/bin/bash
# Re-creates the python env after a box "Update" (installed packages are lost, files are kept).
# yandex_mail.py and yandex_calendar.py use stdlib + common.py (no extra pip packages).
# Calendar secret is env YANDEX_VU_CALENDAR_APP_PASSWORD (type «Календарь»), not the mail password.
# faster-whisper (voice transcription, tg_voice.py) is installed separately: if it fails, the rest still works.
set -e
cd "$(dirname "$0")"
[ -d pyenv ] || python3 -m venv pyenv
./pyenv/bin/pip -q install telethon qrcode pillow "python-socks[asyncio]"
./pyenv/bin/pip -q install faster-whisper || echo "WARNING: faster-whisper не установился, голосовые не будут расшифровываться (повтори ./setup.sh)"
mkdir -p state logs
mkdir -p -m 700 /home/box/.secrets
echo "ok"
