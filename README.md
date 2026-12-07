# Telegram Media Downloader Bot

A hybrid Telegram bot built with `aiogram 3`, `yt-dlp`, `gallery-dl`, and `deno` for downloading media from:
- **TikTok** (videos, short links `vm.tiktok.com` / `vt.tiktok.com`, `/photo/` slideshows + background audio);
- **Instagram** (Reels, `/p/` posts, multi-item carousels);
- **YouTube Shorts** (`/shorts/<id>`, powered by the `deno` JavaScript runtime).

The bot runs inside a hardened, read-only Docker container as an unprivileged user (`1000:1000`), processes all downloads in RAM (`tmpfs`), validates domains strictly against SSRF and argument injection, and supports hot-reloading `access.json`.

## Architecture & Security

- **Dual-extractor fallback:** `yt-dlp` handles videos and YouTube Shorts with metadata, while `gallery-dl` handles Instagram `/p/` carousels and TikTok `/photo/` slideshows. Short links like `vm.tiktok.com` automatically fall back between extractors, and TikTok slideshows also deliver the background audio track.
- **Telegram limit handling:** Oversized videos (>49 MB) are re-encoded with `ffmpeg`; `.webp`/`.avif`/`.heic` and oversized images (>9.5 MB or `width + height > 9800`) are normalized to JPEG via `Pillow`/`ffmpeg`; carousels over 10 items are balanced cleanly (e.g., `11 -> 9 + 2`) to satisfy `sendMediaGroup`'s 2–10 item rule.
- **Hardened runtime:** `read_only: true`, `no-new-privileges:true`, `cap_drop: [ALL]`, non-root `1000:1000`, `/tmp` mounted as `tmpfs` (`noexec,nosuid`), isolated read-only cookies directory, and strict hostname matching with `--` before URLs.
- **Hot-reloaded access control:** `AccessManager` watches `access.json` `mtime_ns` (falling back safely to the last valid state if malformed) and performs atomic `fsync` + `os.replace` writes for admin commands.

## Automatic Extractor Updates (CI/CD + Watchtower)

Because TikTok, Instagram, and YouTube frequently change their APIs and anti-bot checks:
1. **GitHub Actions** ([docker.yml](.github/workflows/docker.yml)) runs unit tests and rebuilds `ghcr.io/yeronymus/downloader:latest` daily at `03:00 UTC` (with `--no-cache` and `--pull`, pulling fresh `yt-dlp`, `gallery-dl`, `deno`, and `aiogram` releases), as well as on every push to `main` or manual dispatch.
2. **Watchtower** (`tg-media-bot-watchtower`, using `nickfedor/watchtower:latest` for full Docker Engine 29+ API compatibility) runs in an isolated scope (`WATCHTOWER_LABEL_ENABLE=true`, `WATCHTOWER_SCOPE=downloader`), polling GHCR every 30 minutes and recreating `tg-media-bot` automatically without touching any other containers on the host.

> **First-time GHCR note:** New GitHub Container Registry packages default to Private. If Watchtower logs `unauthorized` or `denied`, open `https://github.com/users/yeronymus/packages/container/downloader/settings` and set the package visibility to **Public**.

## Quick Start on a Server

1. **Configure BotFather:**
   - Run `/setprivacy` -> select your bot -> `Disable` (required so the bot can read links in group chats).

2. **Clone and create runtime files:**
   ```bash
   git clone https://github.com/yeronymus/downloader.git /home/yeronym/downloader
   cd /home/yeronym/downloader
   cp .env.example .env
   mkdir -p data cookies
   cp data/access.json.example data/access.json
   chmod 600 .env data/access.json
   ```
   - Set `BOT_TOKEN` in `.env`.
   - Add your Telegram user ID to `admins` in `data/access.json`.
   - Ensure `data/` is owned by UID/GID `1000:1000`:
     ```bash
     sudo chown -R 1000:1000 data
     ```

3. **Optional cookies (for login-gated Instagram/TikTok posts):**
   - Export cookies in Netscape format to:
     - `cookies/instagram.txt`
     - `cookies/tiktok.txt`
   - `./cookies` is mounted read-only (`/app/cookies:ro`).

4. **Start the stack:**
   ```bash
   docker compose up -d
   ```
   (If the GHCR image hasn't been published yet, run `docker compose up -d --build`.)

## Group Onboarding & Access Control

- **Admin-only group protection:** If a non-admin adds the bot to an unapproved group, the bot automatically leaves via `leave_chat` and sends an alert to all admins in DM.
- **Zero-noise DM approval:** When an admin adds the bot to a group, the bot sends an approval card directly to that admin's DM with **✅ Allow group** / **🚪 Leave group** buttons (plus the `/allow_chat <chat_id>` command), so no setup commands ever need to be typed inside friends' group chats.
- **Automatic cleanup & migration:** Removing the bot from a group revokes that group's `chat_id`, and upgrading a group to a supergroup automatically migrates its `chat_id`.

## Admin Commands

- `/chat_id` — show your `user_id` and current `chat_id`.
- `/allow_user [<id>]` — allow a user in DM (by ID or by replying to their message / forwarded message; admins only).
- `/revoke_user [<id>]` — remove a user from the allowlist (admins only).
- `/allow_chat [<id>]` — allow a group by ID from DM (or the current group; admins only).
- `/revoke_chat [<id>]` — remove a group by ID from DM (or the current group; admins only).
- `/list_access` — print current `admins`, `users`, and `chats` lists (admins only).
