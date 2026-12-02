# Telegram для ботов Вики: рабочие решения (исследование 02.12.2026, 02:30 МСК)
Проверка с бокса: my.telegram.org открывается без логина (302 на /auth, /auth 200, core.telegram.org 200). Исходящий IP бокса - Вена (AT), хостинг netcup, то есть дата-центр, не жилой и не российский.

Главный вывод: ключ api_id нужен только для user-API (Telethon/tg.py). Официальный и стабильный путь без него - бот Вики через BotFather плюс "Chat automation" (личные чаты) и добавление бота в группы. Параллельно за 5 минут пробуем ключ с телефона Вики и со второго аккаунта.

Факты и источники
- Один номер = один api_id, ключ создается на my.telegram.org через "API development tools": https://core.telegram.org/api/obtaining_api_id
- api_id не привязан к номеру, с ним можно логиниться любым аккаунтом: https://docs.telethon.dev/en/stable/basic/signing-in.html
- Неофициальные клиенты на user-API Telegram ставит под наблюдение, при бане по ошибке писать recover@telegram.org (живой человек, автописьма банят): тот же core.telegram.org/api/obtaining_api_id
- "ERROR" без причины Telegram не объясняет, универсального фикса нет: https://gettgapi.com/en/guides/my-telegram-org-error (меняй один фактор за раз, перед повтором проверь, не создано ли приложение уже в API development tools). "Too many tries" - не повторять, длительность не задокументирована: https://gettgapi.com/en/guides/telegram-api-too-many-tries
- Сообщения сообщества (не официально): сверка страны номера и IP, блок VPN и дата-центров, помогает мобильный интернет, пауза 10-30 мин: https://www.codegenes.net/blog/telegram-api-create-new-application-error/ , https://habr.com/ru/articles/1096210/ (в статье сайт из РФ не открывается без обходов, VPN дает ERROR)
- Bot API privacy mode: бот в группе видит все сообщения, если админ или privacy выключен (/setprivacy, потом re-add), личные чаты видит только те, где с ним говорят: https://core.telegram.org/bots/features#privacy-mode
- Business/Chat automation: бот получает business_message из личных чатов аккаунта, права can_read_messages/can_reply, реплика только в чатах с входящим за 24ч: https://core.telegram.org/bots/features#business-bots . Нужна ли Premium - по вторичным источникам с 07.05.2026 нет (https://mavibot.ai/posts/telegram-business-without-premium , https://adminhub.tools/blog/connect-bot-to-telegram-account/), по другим - да (https://watsio.com/en/blog/telegram-business-bots/). Проверить в приложении: Настройки - Профиль - Chat automation.
- n8n Telegram/Trigger: только bot token, user-аккаунт не читают: https://docs.n8n.io/integrations/builtin/credentials/telegram/
- Экспорт из Telegram Desktop (Settings - Export Telegram data, или Export chat history в чате), JSON/HTML, без api_id: https://telegram.org/blog/export-and-more
- TDLib, Pyrogram, Telethon, GramJS: все требуют свой api_id (из документации Telethon, TDLib не открывал отдельно - отметка "по общеизвестному, не проверено в этом прогоне").
