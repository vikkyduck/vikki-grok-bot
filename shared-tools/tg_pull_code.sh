#!/bin/bash
ROOT=/workspace/src/vikki-grok-bot
mkdir -p /workspace/src /workspace/shared-tools/state
if [ ! -d "$ROOT/.git" ]; then
  git clone --depth 1 https://github.com/vikkyduck/vikki-grok-bot.git "$ROOT" || exit 0
else
  git -C "$ROOT" fetch --depth 1 origin main || exit 0
  git -C "$ROOT" reset --hard origin/main || exit 0
fi
REV=$(cat "$ROOT/shared-tools/CODE_REV" 2>/dev/null || true)
[ -n "$REV" ] || exit 0
CUR=$(cat /workspace/shared-tools/state/code_rev 2>/dev/null || true)
[ "$REV" = "$CUR" ] && exit 0
cd /workspace/shared-tools
for f in tg_bot.py tg_poll.py tg_watchdog.sh test_reliability.py tg_pull_code.sh; do
  [ -f "$ROOT/shared-tools/$f" ] && cp "$ROOT/shared-tools/$f" "./$f"
done
echo "$REV" > state/code_rev
./tg_bot_run.sh stop || true
./tg_bot_run.sh start || true
