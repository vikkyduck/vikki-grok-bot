Shared tools for Vika's bot team. See SKILL_TEXT.md (usage). Layout:
 yandex_mail.py, yandex_calendar.py, tg.py, tg_bot.py, tg_bot_run.sh, common.py, health_check.sh, setup.sh
 state/ (drafts, locks)  logs/ (jsonl audit of drafts, sends, calendar writes)  pyenv/ (venv, recreate with setup.sh)

Secrets (NOT in this folder; never print them):
  YANDEX_VU_APP_PASSWORD          — app password type «Почта» (Mail IMAP/SMTP) for yandex_mail.py
  YANDEX_VU_CALENDAR_APP_PASSWORD — app password type «Календарь» (Calendar / CalDAV) for yandex_calendar.py
                                    Do not reuse the mail password: CalDAV returns 401.
  TG_API_ID, TG_API_HASH          — Telegram user API
  Telegram session: /home/box/.secrets/ (chmod 700)
Account: YANDEX_MAIL_USER (required, no default in this public copy). All bots should use these CLIs, not the browser.

Yandex Calendar (CalDAV https://caldav.yandex.ru, primary «Мои события», times Europe/Moscow):
  ./yandex_calendar.py health
  ./yandex_calendar.py list --from 2026-12-02 --to 2026-12-08
  ./yandex_calendar.py create --title "..." --start "2026-12-02 11:00" --end "2026-12-02 12:00" [--description "..."] [--location "..."] [--attendee EMAIL]
  ./yandex_calendar.py delete <uid> --yes

Persistent volume: /workspace and /home/box are the same ext4 disk; survive restarts. After "Update Bot's Computer" run ./setup.sh (packages are lost).
Scripts automatically use the box HTTP CONNECT egress proxy (127.0.0.1:8791). Direct IMAP/SMTP TLS fails because box DNS is fake-ip (198.18.0.1).

Telegram, чтение через бота @eva_reader_bot (tg_bot.py: чтение + отправка только двумя шагами с одобрением Вики):
  Secret: env TG_EVA_READER_BOT_TOKEN (никогда не печатать, не логировать, не писать в файлы)
  Collector: ./tg_bot_run.sh start|stop|status (supervisor с автоперезапуском, lock state/tg_collector.lock и state/tg_supervisor.lock защищают от двойного запуска, лог logs/tg_bot_collector.log без токена)
  Data: /workspace/shared-data/tg/tg.db (SQLite, права 700/600, личные переписки Вики)
  Читать: ./pyenv/bin/python tg_bot.py health | chats | read --chat X --since 2h [--limit N] | search "текст"
  Только новые сообщения с 02.12.2026, истории нет. Личные чаты только из Chat automation, группы только где бот добавлен.
  После перезагрузки бокса: cd /workspace/shared-tools && ./tg_bot_run.sh start (нужна env с токеном). pip-пакеты для tg_bot.py не нужны, только stdlib.
  tg.py (user-API Telethon) ждет TG_API_ID и TG_API_HASH с my.telegram.org.
  Новые команды 02.12.2026 (все только читают базу, getUpdates не вызывают):
    check --bot ИМЯ [--hours 9-19] [--peek] [--force]  новые сообщения в чатах бота с прошлой проверки, HIT/NONE, курсор в state/cursors/
    digest [--bot ИМЯ] [--since T] [--mark] [--peek]    договоренности, обещания, сроки, сообщения от Вики и ей, без пересказа
    triage [--since 65m]                                 чаты без хозяина, срочные слова, упоминание Вики
  Рабочие часы: check и triage пн-пт 9-19 МСК, digest пн-пт 7-22 МСК. Сб-вс всегда NONE (решение Вики 02.12). --force обходит окно, только ручной запуск Клео.
  Карта чатов: state/tg_allowlist.json (или env TG_BOT_ALLOWLIST). Образец карты без id: tg_chat_allowlist.example.json в этой папке. Рабочий файл с настоящими id держите в state/tg_allowlist.json и в git не кладите.
  Пометка ВИДИТ: в notes карты показывает, кто еще читает чат (заказчик и другие). Подробности для ботов в SKILL_TEXT.md.
  Отправка. Личные чаты: mode=business_private, сообщение уходит от имени Вики через business-подключение. Группы (id с минусом): mode=bot_group, обычный sendMessage без business_connection_id, в группе сообщение подписано ботом @eva_reader_bot, НЕ Викой (перед отправкой getChat + getChatMember: бот состоит в группе и может писать). Канал не поддерживается. правило - сообщения уходят только после явного да Вики на точный текст и чат, один раз; агент не может дать согласие за Вику.
    send-draft --chat <id|@username> --text-file <путь> --by <ИмяБота> : пишет state/tg_outbox/<draft_id>.json (status=pending, mode, sha256 и sha256_full по режиму+чату+тексту), НИЧЕГО не шлет, печатает draft_id, чат, точный текст и строку "ОТ ИМЕНИ ВИКИ" или "ОТ ИМЕНИ БОТА @eva_reader_bot". Его запускают боты.
    send-approved --draft <id> --approval "<цитата да Вики>" [--dry-run] : шлет sendMessage, только если status=pending и sha256 совпал; пишет message_id и sent_at, строку в logs/tg_sent.log (без токена); второй раз тот же черновик не уйдет. Его запускает ТОЛЬКО Клео после "да" Вики в чате Клео.
    bizconn : статус business-подключения (enabled, can_reply, права).
  Голосовые: tg_voice.py once (voice, video_note, audio) - getFile, локальная расшифровка faster-whisper medium (CPU, int8, ru, модель в /workspace/shared-data/whisper-models), текст в таблицу transcripts и в messages.text как "[голосовое 0:42] текст", аудио удаляется сразу. Шаг в tg_poll_loop.sh перед обходом (каждые 15 минут, в т.ч. вечером) и перед digest. Скорость: около 0.2 сек на секунду аудио (минута голосового - около 13 сек). Лог logs/voice.log без текстов. Чужие голосовые из личных чатов остаются в базе и в выводе так же, как обычный текст этих чатов.
