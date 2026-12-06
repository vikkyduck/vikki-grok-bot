#!/bin/bash
# Ручная выкладка кода на бокс. Автообновления с GitHub больше нет (06.12.2026): код на боксе меняется только этим скриптом.
# Запускает агент по просьбе Вики, в сессии агента на боксе:
#   bash /workspace/src/vikki-grok-bot/shared-tools/tg_deploy.sh --fetch   скачать main, показать план и прогнать тесты, ничего не менять
#   bash /workspace/src/vikki-grok-bot/shared-tools/tg_deploy.sh --apply   выложить то, что показал план, и перезапустить процессы
#   bash /workspace/shared-tools/tg_deploy.sh --rollback                    вернуть файлы из последней копии и перезапустить
# Без ключей - только план. --allow-skip: выложить, даже если часть правок не легла (SKIP); без него --apply откажет.
# Что ставится: правки shared-tools/deploy/*.patch по порядку имен, которых еще нет в state/deploy_applied.txt.
# Правка накладывается на файл бокса (git apply), а не копированием файла целиком: местные отличия бокса
# (настоящие значения вместо заглушек публичной копии, правки ботов в других местах файла) остаются.
# Правка не легла - SKIP, файл не трогается. Новая версия сначала собирается во временной папке:
# проверка синтаксиса, test_reliability.py без ключей. Замена через mv: работающие скрипты дочитывают старую версию.
# Копия заменяемых файлов: backup/deploy-<время>/. Секреты не печатаются. Лог: logs/deploy.log
# Переменные для проверок: TG_DEPLOY_SRC (папка репозитория), TG_DEPLOY_DST (папка инструментов), TG_DEPLOY_NO_RESTART=1.
SECRET_VARS="TG_EVA_READER_BOT_TOKEN TG_EVA_READER_BOT_ID TG_ALERT_CHAT_ID YANDEX_MAIL_USER YANDEX_VU_APP_PASSWORD YANDEX_VU_CALENDAR_APP_PASSWORD TG_API_ID TG_API_HASH KLABS_API_BASE KLABS_TOKEN GDRIVE_ACCESS_TOKEN BOX_SECRETS_PREFER_FILE"
WORK=""
trap '[ -n "$WORK" ] && rm -rf "$WORK"' EXIT

main() {
  local mode=plan fetch=0 allow_skip=0 arg
  for arg in "$@"; do
    case "$arg" in
      --fetch) fetch=1 ;;
      --apply) mode=apply ;;
      --rollback) mode=rollback ;;
      --allow-skip) allow_skip=1 ;;
      -h|--help) awk 'NR > 1 && /^#/ { print; next } NR > 1 { exit }' "$0"; return 0 ;;
      *) echo "ERROR: unknown option $arg (--fetch, --apply, --rollback, --allow-skip)"; return 2 ;;
    esac
  done
  command -v git >/dev/null 2>&1 || { echo "ERROR: no git on this machine"; return 1; }
  local self_dir src dst
  self_dir=$(cd "$(dirname "$0")" && pwd)
  if [ -n "$TG_DEPLOY_SRC" ]; then src=$TG_DEPLOY_SRC
  elif [ -d "$self_dir/../.git" ] && [ -d "$self_dir/deploy" ]; then src=$(cd "$self_dir/.." && pwd)
  else src=/workspace/src/vikki-grok-bot; fi
  dst=${TG_DEPLOY_DST:-/workspace/shared-tools}
  [ -d "$dst" ] || { echo "ERROR: no $dst"; return 1; }
  mkdir -p "$dst/state" "$dst/logs" "$dst/backup"
  local PY="$dst/pyenv/bin/python"; [ -x "$PY" ] || PY=python3
  local T=""; command -v timeout >/dev/null 2>&1 && T="timeout"

  exec 9>"$dst/state/deploy.lock"
  flock -n 9 || { echo "ERROR: another deploy is running"; return 1; }

  if [ "$fetch" = 1 ]; then
    [ "$mode" = plan ] || { echo "ERROR: --fetch only shows the plan: first --fetch, read the plan, then --apply"; return 2; }
    if [ ! -d "$src/.git" ]; then
      ${T:+$T 180} git clone -q --depth 1 https://github.com/vikkyduck/vikki-grok-bot.git "$src" || { echo "ERROR: git clone failed"; return 1; }
    else
      ${T:+$T 120} git -C "$src" fetch -q --depth 1 origin main || { echo "ERROR: git fetch failed (network?)"; return 1; }
      git -C "$src" reset -q --hard origin/main || { echo "ERROR: git reset failed"; return 1; }
    fi
    exec 9>&-
    exec bash "$src/shared-tools/tg_deploy.sh"   # план показывает уже свежая версия скрипта
  fi

  if [ "$mode" = rollback ]; then rollback "$dst"; return $?; fi

  local pdir="$src/shared-tools/deploy" applied="$dst/state/deploy_applied.txt"
  local commit; commit=$(git -C "$src" log -1 --format='%h %ci %s' 2>/dev/null | cut -c1-120)
  echo "# исходник: $src (${commit:-нет git})"
  echo "# бокс:     $dst"
  local p name names=""
  for p in "$pdir"/*.patch; do
    [ -e "$p" ] || continue
    name=$(basename "$p")
    if grep -qxF "$name" "$applied" 2>/dev/null; then echo "# уже стоит: $name"; continue; fi
    names="$names $name"
  done
  if [ -z "$names" ]; then echo "NOTHING: все правки из $pdir уже стоят"; return 0; fi

  WORK=$(mktemp -d "${TMPDIR:-/tmp}/tg-deploy.XXXXXX") || return 1
  mkdir -p "$WORK/new" "$WORK/parts"
  local f
  for f in "$dst"/*; do [ -f "$f" ] && cp -p "$f" "$WORK/new/"; done

  # 1) накладываем правки на копию файлов бокса, по одному файлу
  local part target n_apply=0 n_skip=0 n_already=0 report="" changed="" err
  for name in $names; do
    mkdir -p "$WORK/parts/$name"
    awk -v dir="$WORK/parts/$name" '
      /^diff --git / { n++; f = sprintf("%s/%03d.patch", dir, n); t = substr($3, 3)
                       if (t ~ /^shared-tools\//) sub(/^shared-tools\//, "", t); else t = "OUTSIDE:" t
                       nf = sprintf("%s/%03d.name", dir, n); print t > nf; close(nf) }
      n { print > f }' "$pdir/$name"
    for part in "$WORK/parts/$name"/*.patch; do
      [ -e "$part" ] || continue
      target=$(cat "${part%.patch}.name")
      case "$target" in
        OUTSIDE:*|*/*|"")
          report="$report
SKIP     $target ($name): не файл папки shared-tools"; n_skip=$((n_skip + 1)); continue ;;
      esac
      if err=$(cd "$WORK/new" && GIT_CEILING_DIRECTORIES="$WORK" git apply -p2 --check "$part" 2>&1); then
        (cd "$WORK/new" && GIT_CEILING_DIRECTORIES="$WORK" git apply -p2 "$part") || { echo "ERROR: git apply failed after a good check: $target"; return 1; }
        report="$report
APPLY    $target ($name)"; n_apply=$((n_apply + 1))
      elif (cd "$WORK/new" && GIT_CEILING_DIRECTORIES="$WORK" git apply -p2 -R --check "$part" >/dev/null 2>&1); then
        report="$report
ALREADY  $target ($name)"; n_already=$((n_already + 1))
      else
        report="$report
SKIP     $target ($name): правка не ложится на файл бокса, нужен ручной разбор: $(printf '%s' "$err" | head -n 2 | tr '\n' ' ' | cut -c1-160)"
        n_skip=$((n_skip + 1))
      fi
    done
  done
  for f in "$WORK/new"/*; do
    [ -f "$f" ] || continue
    name=$(basename "$f")
    cmp -s "$f" "$dst/$name" 2>/dev/null || changed="$changed $name"
  done
  for f in "$dst"/*; do
    [ -f "$f" ] && [ ! -e "$WORK/new/$(basename "$f")" ] && echo "NOTE: правка удаляет $(basename "$f"), на боксе файл оставлен"
  done
  echo "# правки:$names"
  printf '%s\n' "$report" | sed '/^$/d'
  echo "# итог: применить $n_apply, уже стоит $n_already, SKIP $n_skip. Изменятся файлы:${changed:- нет}"

  # 2) проверки новой версии целиком, без ключей
  local bad=0 v unset_args=""
  for name in $changed; do
    case "$name" in
      *.sh) bash -n "$WORK/new/$name" 2>"$WORK/err" || { echo "FAIL syntax $name: $(head -n 1 "$WORK/err")"; bad=1; } ;;
      *.py) "$PY" -c 'import sys; compile(open(sys.argv[1], encoding="utf-8").read(), sys.argv[1], "exec")' "$WORK/new/$name" 2>"$WORK/err" \
              || { echo "FAIL syntax $name: $(tail -n 1 "$WORK/err")"; bad=1; } ;;
    esac
  done
  for v in $SECRET_VARS; do unset_args="$unset_args -u $v"; done
  if [ -f "$WORK/new/test_reliability.py" ]; then
    mkdir -p "$WORK/nosecrets"
    # shellcheck disable=SC2086
    if (cd "$WORK/new" && env $unset_args BOX_SECRETS_FILE="$WORK/nosecrets/none.env" TG_GDRIVE_TOKEN_FILE="$WORK/nosecrets/none" \
          TG_ALERT_CHAT_FILE="$WORK/nosecrets/none" TG_SECRETS_DIR="$WORK/nosecrets" ${T:+$T 300} "$PY" test_reliability.py > "$WORK/test.out" 2>&1); then
      echo "tests: OK ($(grep -c '^OK' "$WORK/test.out") проверок)"
    else
      echo "tests: FAIL"; grep -E '^(FAIL|Traceback|  File|[A-Za-z]+Error)' "$WORK/test.out" | head -n 15; bad=1
    fi
  else
    echo "tests: нет test_reliability.py"
  fi
  if [ "$bad" != 0 ]; then
    echo "REFUSED: проверки не прошли, на боксе ничего не менялось"
    log_line "$dst" "$mode FAIL checks:$names"
    return 1
  fi
  if [ "$mode" = plan ]; then
    echo "PLAN OK. Выложить: bash $src/shared-tools/tg_deploy.sh --apply$([ "$n_skip" -gt 0 ] && echo ' --allow-skip')"
    return 0
  fi
  if [ "$n_skip" -gt 0 ] && [ "$allow_skip" = 0 ]; then
    echo "REFUSED: есть SKIP. Покажи список Вике. Выложить остальное: --apply --allow-skip"
    return 1
  fi
  if [ "$n_skip" -gt 0 ]; then
    { echo "# $(date '+%F %T') выложено без этих правок, нужен ручной разбор:"; printf '%s\n' "$report" | grep '^SKIP'; } >> "$dst/state/deploy_skipped.txt"
  fi
  if [ -z "$changed" ]; then
    printf '%s\n' $names >> "$applied"
    log_line "$dst" "apply: nothing to copy:$names"
    echo "NOTHING to copy: на боксе уже то же самое, правки отмечены как стоящие"
    return 0
  fi

  # 3) копия старых файлов, замена через mv, отметка, перезапуск
  local bk; bk="$dst/backup/deploy-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$bk" || return 1
  for name in $changed; do
    if [ -e "$dst/$name" ]; then cp -p "$dst/$name" "$bk/$name"; else echo "$name" >> "$bk/created.txt"; fi
  done
  printf '%s\n' $names > "$bk/patches.txt"
  for name in $changed; do
    cp -p "$WORK/new/$name" "$dst/.$name.deploy-tmp" && mv -f "$dst/.$name.deploy-tmp" "$dst/$name" \
      || { echo "ERROR: could not install $name. Откат: bash $dst/tg_deploy.sh --rollback"; return 1; }
  done
  printf '%s\n' $names >> "$applied"
  log_line "$dst" "apply ok:$names files:$changed skip=$n_skip backup=$(basename "$bk") src=${commit%% *}"
  echo "INSTALLED:$changed"
  echo "копия старых файлов: $bk (откат: bash $dst/tg_deploy.sh --rollback)"
  if [ "$TG_DEPLOY_NO_RESTART" = 1 ]; then echo "restart: пропущен (TG_DEPLOY_NO_RESTART=1)"; return 0; fi
  echo "restart: tg_ensure.sh --restart"
  bash "$dst/tg_ensure.sh" --restart 9>&-
}

log_line() { echo "$(date '+%F %T') $2" >> "$1/logs/deploy.log"; }

rollback() {
  local dst=$1 bk name f
  bk=$(ls -1d "$dst"/backup/deploy-* 2>/dev/null | grep -v '\.rolled-back$' | tail -n 1)
  [ -n "$bk" ] || { echo "NOTHING: нет копий в $dst/backup"; return 1; }
  echo "# откат из $bk"
  # остановить процессы, пока стоит новая версия: старый tg_ensure.sh останавливать не умеет
  if [ "$TG_DEPLOY_NO_RESTART" != 1 ] && grep -q -- '--stop' "$dst/tg_ensure.sh" 2>/dev/null; then
    bash "$dst/tg_ensure.sh" --stop 9>&- || echo "WARNING: остановились не все процессы"
  fi
  for f in "$bk"/*; do
    [ -f "$f" ] || continue
    name=$(basename "$f")
    case "$name" in patches.txt|created.txt|*.created-by-deploy) continue ;; esac
    cp -p "$f" "$dst/.$name.rb-tmp" && mv -f "$dst/.$name.rb-tmp" "$dst/$name" && echo "RESTORED $name"
  done
  if [ -f "$bk/created.txt" ]; then
    while read -r name; do
      [ -n "$name" ] && [ -e "$dst/$name" ] && mv -f "$dst/$name" "$bk/$name.created-by-deploy" && echo "MOVED new file $name -> $(basename "$bk")/"
    done < "$bk/created.txt"
  fi
  if [ -f "$bk/patches.txt" ] && [ -f "$dst/state/deploy_applied.txt" ]; then
    grep -vxF -f "$bk/patches.txt" "$dst/state/deploy_applied.txt" > "$dst/state/deploy_applied.txt.tmp"
    mv -f "$dst/state/deploy_applied.txt.tmp" "$dst/state/deploy_applied.txt"
  fi
  mv "$bk" "$bk.rolled-back"
  log_line "$dst" "rollback from $(basename "$bk")"
  if [ "$TG_DEPLOY_NO_RESTART" = 1 ]; then echo "restart: пропущен (TG_DEPLOY_NO_RESTART=1)"; return 0; fi
  if grep -q -- '--restart' "$dst/tg_ensure.sh" 2>/dev/null; then bash "$dst/tg_ensure.sh" --restart 9>&-
  else bash "$dst/tg_ensure.sh" 9>&-; fi
}

main "$@"; exit $?
