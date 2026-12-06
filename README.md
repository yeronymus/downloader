# Telegram Media Downloader Bot

Гибридный Telegram-бот на `aiogram 3` + `yt-dlp` + `gallery-dl` для скачивания:
- **TikTok** (видео, короткие ссылки `vm.tiktok.com` / `vt.tiktok.com`, фото-слайд-шоу `/photo/` + фоновое аудио);
- **Instagram** (Reels, посты `/p/`, карусели);
- **YouTube Shorts** (`/shorts/...`, при помощи JS-рантайма `deno`).

Бот работает в read-only Docker-контейнере от непривилегированного пользователя (`1000:1000`) с временным хранилищем `tmpfs` в RAM и горячей перезагрузкой `access.json`.

## Автоматическое обновление экстракторов (CI/CD + Watchtower)

Так как TikTok, Instagram и YouTube регулярно меняют API и защиту:
1. **GitHub Actions** ([docker.yml](.github/workflows/docker.yml)) каждый день в `03:00 UTC` (а также при пуше в `main` или ручном запуске) прогоняет тесты и пересобирает образ `ghcr.io/yeronymus/downloader:latest` с `--no-cache` и свежими версиями `yt-dlp`, `gallery-dl`, `deno` и `aiogram`.
2. **Watchtower** (`tg-media-bot-watchtower` на базе поддерживаемого форка `nickfedor/watchtower`, совместимого с Docker Engine 29+) изолирован в scope `downloader` (`WATCHTOWER_LABEL_ENABLE=true`, `WATCHTOWER_SCOPE=downloader`), каждые 30 минут проверяет GHCR и автоматически обновляет `tg-media-bot`, не затрагивая остальные контейнеры на сервере.

> **Важно для первого запуска:** если пакет `downloader` в GitHub Container Registry создан как приватный, Watchtower получит `unauthorized`/`denied` при проверке образа. Откройте настройки пакета (`https://github.com/users/yeronymus/packages/container/downloader/settings`) и переключите Visibility на **Public**.

## Быстрый старт на сервере

1. **Настройка бота в `@BotFather`:**
   - Выполните `/setprivacy` -> выберите бота -> `Disable` (чтобы бот видел ссылки в групповых чатах).

2. **Клонирование и подготовка конфигов:**
   ```bash
   git clone https://github.com/yeronymus/downloader.git /home/yeronym/downloader
   cd /home/yeronym/downloader
   cp .env.example .env
   mkdir -p data cookies
   cp data/access.json.example data/access.json
   chmod 600 .env data/access.json
   ```
   - Впишите `BOT_TOKEN` в `.env`.
   - Укажите свой Telegram user ID в `admins` внутри `data/access.json`.
   - Убедитесь, что владелец `data` — пользователь контейнера (`1000:1000`):
     ```bash
     sudo chown -R 1000:1000 data
     ```

3. **Опциональные cookies (для закрытых постов/каруселей):**
   - Экспортируйте cookies в Netscape-формате:
     - `cookies/instagram.txt` — для Instagram;
     - `cookies/tiktok.txt` — для TikTok.
   - Директория `./cookies` монтируется в контейнер в режиме `ro` (только чтение).

4. **Запуск:**
   ```bash
   docker compose up -d
   ```
   (Если образ ещё не собран в GHCR, выполните `docker compose up -d --build`.)

## Команды управления доступом

- `/chat_id` — узнать свой `user_id` и `chat_id` текущего чата.
- `/allow_user [<id>]` — разрешить пользователя (по ID или ответом на его/пересланное сообщение; только для `admins`).
- `/revoke_user [<id>]` — удалить пользователя из списка (только для `admins`).
- `/allow_chat [<id>]` — разрешить текущий чат или чат по ID (только для `admins`).
- `/revoke_chat [<id>]` — удалить чат из списка (только для `admins`).
- `/list_access` — показать текущие списки `admins`, `users`, `chats` (только для `admins`).

Изменения в `data/access.json` (через команды бота или ручное редактирование на сервере) применяются без перезапуска контейнера.
