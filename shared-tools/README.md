Shared tools for Vika's bot team. See SKILL_TEXT.md (usage). Layout:
 yandex_mail.py, yandex_calendar.py, tg.py, tg_bot.py, tg_bot_run.sh, tg_poll.py, tg_mail_poll.py, tg_rushes_poll.py, common.py, health_check.sh, setup.sh,
 tg_voice.py, tg_watchdog.sh, tg_ensure.sh (автоподъем), tg_deploy.sh (ручная выкладка кода), box_env.py (файл секретов для фоновых процессов)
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
  Secret: env TG_EVA_READER_BOT_TOKEN или файл секретов бокса /home/box/.secrets/tools.env (права 600, его пишет tg_ensure.sh через box_env.py из env сессии агента). Никогда не печатать, не логировать, не класть в git.
  Фоновые процессы (сборщик, обход, сторож) читают ключи из этого файла при каждом запуске: новый ключ из настроек Grok доходит до них после любой рутины, без перезагрузки.
  Collector: ./tg_bot_run.sh start|stop|status (supervisor с автоперезапуском, пауза между перезапусками 5 с, 10 с ... до 5 мин; lock state/tg_collector.lock и state/tg_supervisor.lock защищают от двойного запуска, лог logs/tg_bot_collector.log без токена)
  Сборщик сам пишет Вике (alert-owner, не чаще раза в 6 часов на причину): токен не принят (401), бота опрашивает кто-то еще больше 10 минут (409), бот отключен от Telegram Business.
  Data: /workspace/shared-data/tg/tg.db (SQLite, права 700/600, личные переписки Вики)
  Читать: ./pyenv/bin/python tg_bot.py health | chats | read --chat X --since 2h [--limit N] | search "текст"
  Только новые сообщения с 02.12.2026, истории нет. Личные чаты только из Chat automation, группы только где бот добавлен.
  После перезагрузки бокса и первой строкой каждой рутины: bash /workspace/shared-tools/tg_ensure.sh (поднимает сборщик, цикл обхода и сторожа, если их нет; --restart перезапускает все три). pip-пакеты для tg_bot.py не нужны, только stdlib.
  Код на бокс выкладывается только вручную, push в GitHub сам ничего не меняет (с 06.12.2026): bash /workspace/src/vikki-grok-bot/shared-tools/tg_deploy.sh --fetch, затем --apply. Откат: bash tg_deploy.sh --rollback.
  tg.py (user-API Telethon) ждет TG_API_ID и TG_API_HASH с my.telegram.org.
  Новые команды 02.12.2026 (все только читают базу, getUpdates не вызывают):
    check --bot ИМЯ [--hours 9-19] [--peek] [--force]  новые сообщения в чатах бота с прошлой проверки, HIT/NONE, курсор в state/cursors/
    digest [--bot ИМЯ] [--since T] [--mark] [--peek]    договоренности, обещания, сроки, сообщения от Вики и ей, без пересказа
    triage [--since 65m]                                 чаты без хозяина, срочные слова, упоминание Вики
  Рабочие часы: check и triage пн-пт 9-19 МСК, digest пн-пт 7-22 МСК. Сб-вс всегда NONE (решение Вики 02.12). --force обходит окно, только ручной запуск Клео.
  Карта чатов: state/tg_allowlist.json (или env TG_BOT_ALLOWLIST). Образец карты без id: tg_chat_allowlist.example.json в этой папке. Рабочий файл с настоящими id держите в state/tg_allowlist.json и в git не кладите.
  Пометка ВИДИТ: в notes карты показывает, кто еще читает чат (заказчик и другие). Подробности для ботов в SKILL_TEXT.md.
  Отправка. Личные чаты: mode=business_private, сообщение уходит от имени Вики через business-подключение. Группы (id с минусом): с 02.12 14:25 по решению Вики сообщения в группы уходят ОТ ЕЕ АККАУНТА через Telegram Web в общем браузере (web.telegram.org, залогинен как Виктория Уткина). По чатам КАМ отправляет Ника, по проекту БВ_ТСТ - Варвар (решения Вики 02.12 и 03.12): черновик через send-draft, после дословного да Вики текст вставляется в нужную группу в Telegram Web, время фиксируется. Клео сообщения по этим проектам не отправляет. Чаты КАМ и почту <PERSON> мониторит Ника, Клео их не разбирает. send-approved для групп (mode=bot_group, от имени @eva_reader_bot) больше не используется, только если Вика отдельно попросит отправить от бота. Канал не поддерживается. правило - сообщения уходят только после явного да Вики на точный текст и чат, один раз; агент не может дать согласие за Вику.
    send-draft --chat <id|@username> --text-file <путь> --by <ИмяБота> : пишет state/tg_outbox/<draft_id>.json (status=pending, mode, sha256 и sha256_full по режиму+чату+тексту), НИЧЕГО не шлет, печатает draft_id, чат, точный текст и строку "ОТ ИМЕНИ ВИКИ" или "ОТ ИМЕНИ БОТА @eva_reader_bot". Его запускают боты.
    send-approved --draft <id> --approval "<цитата да Вики>" [--dry-run] : шлет sendMessage, только если status=pending и sha256 совпал; пишет message_id и sent_at, строку в logs/tg_sent.log (без токена); второй раз тот же черновик не уйдет. Его запускает ТОЛЬКО Клео после "да" Вики в чате Клео.
    bizconn : статус business-подключения (enabled, can_reply, права).
  Голосовые: tg_voice.py once (voice, video_note, audio) - getFile, локальная расшифровка faster-whisper medium (CPU, int8, ru, модель в /workspace/shared-data/whisper-models), текст в таблицу transcripts и в messages.text как "[голосовое 0:42] текст", аудио удаляется сразу. Шаг в tg_poll_loop.sh перед обходом (каждые 15 минут, в т.ч. вечером) и перед digest. Скорость: около 0.2 сек на секунду аудио (минута голосового - около 13 сек). Лог logs/voice.log без текстов. Чужие голосовые из личных чатов остаются в базе и в выводе так же, как обычный текст этих чатов.

Обход без ИИ, tg_poll_loop.sh (каждые 15 минут, пн-пт 9:00-20:00 МСК, последний цикл 19:45):
  Один цикл: голосовые, затем tg_poll.py (чаты), tg_mail_poll.py (письма <PERSON>), tg_rushes_poll.py (комментарии Rushes).
  Новое в чатах, письмах <PERSON> или комментариях Rushes = POST на webhook. Нет нового - тишина. Ошибка почты или Rushes не мешает остальным шагам.
  Лог logs/poll_loop.log (счетчики, без текстов и секретов). Курсоры в state/cursors/, сдвигаются только после ответа 2xx.
  Rushes: публичные share-ссылки из state/rushes_links.json, без логина и без rushes.env. Курсор state/cursors/rushes.json (id комментариев).
  Добавить видео: одна строка в массив rushes_links.json, например {"title": "Название ролика", "url": "https://rushes.su/s/ТОКЕН"}.
  Первая проверка новой ссылки только запоминает уже существующие комментарии и не будит. Ручной прогон: ./pyenv/bin/python tg_rushes_poll.py once [--dry-run] [--force].
  Почта по IMAP выключена 09.12.2026: с 08.12 прокси Grok обрывает IMAP. tg_mail_poll.py пишет в лог "mail: OFF" и выходит, health_check.sh показывает "mail: OFF".
  Письма приходят пересылкой из Яндекса на адрес ботов в Grok и сами запускают рутину Ники. Включить IMAP снова: файл state/mail_watch.on.
  Тревога: шаг цикла упал 3 цикла подряд - tg_loop_guard.py пишет Вике через бота (alert-owner, причина loop-<шаг>), шаг прошел - тревога снята.
  Счетчики и место в логе: state/loop_guard.json. Ручная проверка без записи: ./pyenv/bin/python tg_loop_guard.py --ran "voice poll mail rushes" --dry-run.

КАМ-встречи (сквозной трек Ники, 02.12.2026, без ИИ):
  kam_meetings.py once [--date YYYY-MM-DD] [--dry-run] [--force] [--mark-sent]   встречи Вики на завтра (пт -> пн) из Яндекс Календаря через yandex_calendar.py (пароль из env, не печатается)
  kam_meetings.py scan --from D --to D   проверка фильтра: что отобрано и что нет
  Фильтр и люди проекта: state/kam_meetings_config.json (title_patterns, exclude_title_patterns, people: имя + title/emails/cn паттерны). Описание встречи для отбора не используется, события на весь день пропускаются.
  Есть КАМ-встречи - один POST на webhook Ники (source=kam_meetings) с текстом 'КАМ-встречи на <дата>' + по каждой время МСК, название, участники, ссылка, почему отобрана + 'сигнал kam_meetings: ...'. Нет встреч - тишина.
  Повторы: state/kam_meetings_state.json {sent: {дата: ...}}, дата пишется только после ответа 2xx (или NONE).
  Запуск: tg_poll_loop.sh, пн-пт с 20:00 до 22:59 МСК каждый цикл (15 мин): первый успешный запуск за дату шлет, остальные SKIP. Если бокс проснулся позже 23:00, за этот день сигнала не будет.
  Лог: logs/poll_loop.log (строки kam_meetings: ...).
