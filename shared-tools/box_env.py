#!/usr/bin/env python3
"""box_env.py - ключи для фоновых процессов бокса. Значения никогда не печатаются и не логируются.

Зачем. Сторож, сборщик и цикл обхода живут днями и получают ключи из env той сессии, которая их запустила.
Если Вика сменила ключ в настройках Grok, эти процессы о нем не знают, а после перезагрузки их поднять нечем.
Теперь tg_ensure.sh (первая строка каждой рутины) сохраняет ключи своей сессии в файл секретов,
а инструменты при каждом запуске читают этот файл.

Файл: /home/box/.secrets/tools.env (или env BOX_SECRETS_FILE), права 600, строки KEY=value, только ключи из KEYS.
Кто главнее:
  - в сессии агента главнее env (ее выдал Grok только что), файл только дополняет недостающее;
  - в фоновых процессах (env BOX_SECRETS_PREFER_FILE=1, его ставит tg_ensure.sh при запуске сторожа) главнее файл,
    потому что их собственный env устарел с момента запуска.

Команды:
  box_env.py save      env этой сессии -> файл (печатает только имена ключей)
  box_env.py status    где какой ключ есть: env, файл, совпадают ли (без значений)
  box_env.py has KEY   код выхода 0, если ключ есть в env или в файле
"""
import os, sys

KEYS = (
    "TG_EVA_READER_BOT_TOKEN", "TG_EVA_READER_BOT_ID", "TG_ALERT_CHAT_ID",
    "YANDEX_MAIL_USER", "YANDEX_VU_APP_PASSWORD", "YANDEX_VU_CALENDAR_APP_PASSWORD",
    "TG_API_ID", "TG_API_HASH", "KLABS_API_BASE", "KLABS_TOKEN",
)
DEFAULT_PATH = "/home/box/.secrets/tools.env"


def path():
    return os.environ.get("BOX_SECRETS_FILE") or DEFAULT_PATH


def prefer_file():
    return os.environ.get("BOX_SECRETS_PREFER_FILE") == "1"


def read_file(p=None):
    """KEY -> value из файла. Нет файла или нет прав - пустой словарь, без исключений."""
    out = {}
    try:
        with open(p or path(), encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\n")
                if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip()
                if k in KEYS and v:
                    out[k] = v
    except (OSError, UnicodeDecodeError):
        pass
    return out


def load():
    """Подставить ключи из файла в os.environ. Никогда не падает."""
    try:
        data = read_file()
        force = prefer_file()
        for k, v in data.items():
            if force or not os.environ.get(k):
                os.environ[k] = v
    except Exception:
        pass


def _write(data, p):
    folder = os.path.dirname(p)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("# ключи для фоновых процессов, пишет box_env.py save (tg_ensure.sh). Не печатать, в git не класть.\n")
        for k in KEYS:
            if k in data:
                f.write(f"{k}={data[k]}\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def save():
    """env -> файл. Пустые значения env не стирают файл. Возвращает (сохранено, изменено) - только имена."""
    if prefer_file():
        return None, None   # фоновый процесс: его env старее файла, перезаписывать нельзя
    p = path()
    old = read_file(p)
    new = dict(old)
    for k in KEYS:
        v = (os.environ.get(k) or "").strip()
        if v and "\n" not in v and "\r" not in v:
            new[k] = v
    changed = sorted(k for k in new if old.get(k) != new[k])
    if changed or not os.path.exists(p):
        _write(new, p)
    return sorted(new), changed


def has(key):
    return bool((os.environ.get(key) or "").strip() or read_file().get(key))


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "save":
        saved, changed = save()
        if saved is None:
            print("SKIP: фоновый процесс (BOX_SECRETS_PREFER_FILE=1), файл не трогаю")
            return 0
        print(f"OK: в файле {len(saved)} ключей" + (f", обновлены: {', '.join(changed)}" if changed else ", без изменений"))
        return 0
    if cmd == "has" and len(argv) > 2:
        return 0 if has(argv[2]) else 1
    if cmd == "status":
        data = read_file()
        print(f"файл: {path()} ({'есть' if os.path.exists(path()) else 'нет'})")
        for k in KEYS:
            e = (os.environ.get(k) or "").strip()
            f = data.get(k, "")
            same = "-" if not (e and f) else ("совпадает" if e == f else "РАЗНЫЕ")
            print(f"{k}: env={'да' if e else 'нет'} файл={'да' if f else 'нет'} {same}")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
