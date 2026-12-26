# `@def_queue_bot` v2 — IT-2406 Defense Queue Bot & Calendar

Minimalist English DM-first Telegram queue bot + live **GitHub Pages** schedule calendar backed by **Supabase**, designed to run safely on a secondary Android smartphone via **Termux**.

## Security Architecture (Smartphone + Public GitHub Pages)
1. **Zero Inbound Ports on the Phone**: The bot uses outbound TLS 1.2/1.3 long-polling (`api.telegram.org`) and outbound HTTPS REST calls (`*.supabase.co`, refused if not `https://`). No port is ever opened on your phone's Wi-Fi or mobile network.
2. **Secret Isolation & Redaction**:
   - `.env` (`BOT_TOKEN`, `SUPABASE_SERVICE_ROLE_KEY`) stays **only** on your phone (`chmod 600` enforced at startup) and is excluded by `.gitignore`.
   - A `SecretRedactFilter` scrubs both tokens from all Python logs and exception tracebacks (in case a mobile network drop logs a request URL).
   - **Recommended before production**: Run `/revoke` in `@BotFather` once to rotate the token shown in the initial setup screenshot, then paste the fresh token into `.env` on the phone.
3. **Zero-Trust Supabase RLS (Safe Public `anon` Key on GitHub Pages)**:
   - Row Level Security is enabled and `REVOKE ALL FROM anon, authenticated` is applied on **every base table** (`users`, `queues`, `queue_entries`, `day_unlocks`, `moderators`, `bot_settings`, `swap_requests`).
   - Browser DevTools users **cannot** read `day_unlocks.unlock_at`, Telegram `user_id`s, `@username`s, last names, or write/modify any row.
   - GitHub Pages calls only `rpc/get_public_calendar_state()` (`SECURITY DEFINER`), which evaluates `unlock_at <= now()` and strips names down to **first name only** inside Postgres before returning JSON, plus subscribes to `public_pulse` (a 1-row timestamp table with zero PII) for instant Realtime updates.
4. **Telegram Access & Abuse Controls**:
   - Verified IT-2406 membership via `getChatMember` (fail-closed) + `OWNER_USER_ID` lock (`839329360`) on `/bind` and moderator management.
   - `UNIQUE (queue_id, user_id)` prevents duplicate entries or repeated `Done` spam.
   - Cryptographic `secrets.randbelow` overnight unlock (`00:00–07:00` Almaty, 4 days forward, silent) + sliding-window per-user rate limits + strict CSP & `textContent`-only DOM rendering on GitHub Pages.

---

## 1. Supabase Setup (2 minutes)
1. Create a free project at `https://supabase.com`.
2. Open **SQL Editor → New Query**, paste the contents of [supabase/schema.sql](supabase/schema.sql), and click **Run**.
3. Go to **Project Settings → API** and copy:
   - **Project URL** (`https://xxxx.supabase.co`)
   - **`anon` `public` key** → paste into [docs/config.js](docs/config.js) (`SUPABASE_URL` and `SUPABASE_ANON_KEY`).
   - **`service_role` `secret` key** → paste **only** into `.env` on your smartphone (`SUPABASE_SERVICE_ROLE_KEY`). **Never** put `service_role` in `docs/config.js` or Git!

## 2. GitHub Pages Setup
1. Push this repository (without `.env`, protected by `.gitignore`) to GitHub.
2. In GitHub **Settings → Pages**, set **Source** to **Deploy from a branch**, select `main` and folder **`/docs`**.
3. Copy the published `https://<username>.github.io/<repo>/` URL into `CALENDAR_URL` in your phone's `.env`.

## 3. Running on Your Second Smartphone (Android Termux)
1. Install **Termux** (and **Termux:Boot** if you want auto-start on reboot) from **F-Droid** (not Play Store, which has an outdated build).
2. In Android Settings → Apps → Termux → **Battery**, set to **Unrestricted** (disable battery optimization).
3. Inside Termux:
   ```bash
   pkg update && pkg upgrade -y
   pkg install -y python git
   pip install --upgrade "python-telegram-bot>=21.6"
   ```
   *(Zero C/Rust compilers needed — `db.py` talks to Supabase via pure `httpx`.)*
4. Copy the bot files (`bot.py`, `db.py`, `schedule.py`, `run_termux.sh`) to `~/def_queue_bot/`, create `.env` from `.env.example`, and start:
   ```bash
   cd ~/def_queue_bot
   chmod +x run_termux.sh
   ./run_termux.sh
   ```
   *(Tip: run inside `tmux` (`pkg install tmux && tmux new -s bot ./run_termux.sh`) so it keeps running when you close the Termux window.)*

## 4. Binding to IT-2406 (`ОЧЕРЕДЬ НА ДЕФЕНС`)
1. Add `@def_queue_bot` to **IT-2406** (grant *Delete messages* admin permission if you want `/bind` and deleted test queues to auto-remove cleanly).
2. Open the **`ОЧЕРЕДЬ НА ДЕФЕНС`** topic and send `/bind` once from your account (`839329360`).
   - The bot deletes `/bind` immediately and confirms in your DM.
   - All group slash commands remain disabled; classmates simply open `@def_queue_bot` in DM to create/manage queues, and clean live cards with `[ ➕ Join ] [ 🤖 Open Bot ]` appear in `ОЧЕРЕДЬ НА ДЕФЕНС`.
