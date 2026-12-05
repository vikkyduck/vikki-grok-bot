#!/bin/bash
# Pulls code from the public repo, then publishes local memory to a private repo.
# The private repo is what gets copied into the Google Sheet. Memory never goes into the public repo.
ROOT=/workspace/src/vikki-grok-bot
mkdir -p /workspace/src /workspace/shared-tools/state

publish_memory() {
  command -v gh >/dev/null 2>&1 || return 0
  gh auth status >/dev/null 2>&1 || return 0
  mem=/workspace/shared-tools/state/memory.jsonl
  [ -s "$mem" ] || { echo NONE > /workspace/shared-tools/state/memory-publish.status; return 0; }
  if ! gh repo view bot-memory >/dev/null 2>&1; then
    gh repo create bot-memory --private --description "private bot memory" --disable-wiki >/dev/null 2>&1 || return 0
  fi
  pub=/tmp/grok-memory.pub
  cat > "$pub" << 'EOF'
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIM7oxNdFLhb3VVMU8TSdOStpm0Tj7FoFcPxKabVkMkc5 grok-memory
EOF
  gh repo deploy-key list --repo bot-memory 2>/dev/null | grep -q grok-memory || gh repo deploy-key add "$pub" --repo bot-memory --title grok-memory >/dev/null 2>&1 || true
  rm -f "$pub"
  dir=/workspace/src/bot-memory
  if [ ! -d "$dir/.git" ]; then
    rm -rf "$dir"
    gh repo clone bot-memory "$dir" >/dev/null 2>&1 || return 0
  else
    git -C "$dir" pull --ff-only >/dev/null 2>&1 || true
  fi
  cp "$mem" "$dir/memory.jsonl"
  date -u +%Y-%m-%dT%H:%M:%SZ > "$dir/updated"
  git -C "$dir" add memory.jsonl updated
  git -C "$dir" diff --cached --quiet && { echo OK > /workspace/shared-tools/state/memory-publish.status; return 0; }
  git -C "$dir" -c user.name='box' -c user.email='box@users.noreply.github.com' commit -m "memory" >/dev/null 2>&1 || return 0
  git -C "$dir" push >/dev/null 2>&1 || return 0
  echo OK > /workspace/shared-tools/state/memory-publish.status
}

if [ ! -d "$ROOT/.git" ]; then
  git clone --depth 1 https://github.com/vikkyduck/vikki-grok-bot.git "$ROOT" || exit 0
else
  git -C "$ROOT" fetch --depth 1 origin main || exit 0
  git -C "$ROOT" reset --hard origin/main || exit 0
fi
REV=$(cat "$ROOT/shared-tools/CODE_REV" 2>/dev/null || true)
[ -n "$REV" ] || exit 0
CUR=$(cat /workspace/shared-tools/state/code_rev 2>/dev/null || true)
if [ "$REV" = "$CUR" ]; then
  publish_memory || true
  exit 0
fi
cd /workspace/shared-tools
for f in tg_bot.py tg_poll.py tg_watchdog.sh test_reliability.py tg_pull_code.sh; do
  [ -f "$ROOT/shared-tools/$f" ] && cp "$ROOT/shared-tools/$f" "./$f"
done
echo "$REV" > state/code_rev
./tg_bot_run.sh stop || true
./tg_bot_run.sh start || true
publish_memory || true
