# Transaction Checker

A multi-store Telegram bot and Mini App dashboard that lets waiters/cashiers submit customer payment receipts (screenshots, QR photos, receipt links, forwarded SMS, or typed codes) and automatically checks them against Ethiopian banks and mobile wallets. Every payment is sorted into **Valid**, **Fraud**, or **Waiting**, with instant alerts, daily/monthly/yearly reconciliation, and CSV/PDF reports.

## How It Works

```mermaid
flowchart LR
    W["Waiter / Cashier"] -->|"Photo, QR, link, SMS, or code"| B["Telegram Bot (bot.py)"]
    B --> P["QR + Two-Pass OCR (parsing.py)"]
    P --> O{"Offline Fraud Checks"}
    O -->|"Wrong account / duplicate /<br/>tampered QR / fake link"| F["🚨 Fraud (rejected)"]
    O -->|"Clean"| V["Bank Verification (verify.py)"]
    V --> D["Direct Check (banks.py)<br/>CBE PDF · CBE v2 Browser · telebirr"]
    D -->|"Unsupported or unavailable"| C["cheki Fallback (cheki.py)<br/>12 Ethiopian Banks & Wallets"]
    D --> R{"Outcome"}
    C --> R
    R -->|"Confirmed + right receiver<br/>(AUTO_VERIFY=1)"| OK["✅ Valid (counted)"]
    R -->|"Not found / mismatch /<br/>wrong receiver"| F
    R -->|"Unreachable / missing info /<br/>old receipt"| WT["⏳ Waiting (re-checked)"]
    OK --> DB["SQLite (db.py)"]
    F --> DB
    WT --> DB
    DB --> OW["Business Owner<br/>Alerts, Reports & Mini App"]
```

### Three-Bucket Payment Sorting

Every submitted payment ends up in one of three lists (and owners can always override a decision manually in the dashboard):

- **✅ Valid (`verified`)** — Confirmed by the bank, sent to the store's saved receiving account, not used before, and no warning flags (when `AUTO_VERIFY=1`). **Counted in totals.**
- **🚨 Fraud (`rejected`)** — Proven invalid with a plain-English `fraud_reason` (wrong receiver, duplicate receipt/URL, tampered screenshot, fake QR link, not found at bank, or amount/status/reference mismatch). Sent immediately to the owner with the photo. **Not counted in totals.**
- **⏳ Waiting (`pending`)** — Neither confirmed nor proven fake yet (bank/cheki unreachable, missing code or amount, link-only bank without a link, old receipt, or `AUTO_VERIFY=0`). **Not counted yet.** Eligible waiting entries are automatically re-checked in the background every `RECHECK_MINUTES` (default: 30 min, up to `RECHECK_HOURS`).

Manual owner decisions (`Valid` / `Fraud`) are never overturned by background re-checks.

## Supported Ethiopian Banks & Wallets

| Bank / Wallet | Receipt & QR Reading | Direct Check (`banks.py`) | Via `cheki` (`cheki.py`) | Link Required? |
|---|:---:|:---:|:---:|:---:|
| **CBE** | ✅ | ✅ PDF (`apps.cbe.com.et:100`) & JS QR links (`mbreciept.cbe.com.et` / `mbreceipt.cbe.com.et` via Chromium) | ✅ `cbe` | No (13-digit CBE account or QR suffix needed for `FT…` codes) |
| **telebirr** | ✅ | ✅ HTML (`transactioninfo.ethiotelecom.et`) | ✅ `telebirr` | No (may require an Ethiopian IP) |
| **Bank of Abyssinia** | ✅ | — | ✅ `boa` | No (uses link or last 5 account digits) |
| **Dashen** | ✅ | — | ✅ `dashen` | No |
| **M-Pesa** | ✅ | — | ✅ `mpesa` | No (may require an Ethiopian IP) |
| **Awash** | ✅ | — | ✅ `awash` | Yes (QR or pasted receipt link) |
| **CBE Birr** | ✅ | — | ✅ `cbebirr` | Yes (QR or pasted receipt link) |
| **Siinqee** | ✅ | — | ✅ `siinqee` | Yes (QR or pasted receipt link) |
| **eBirr** | ✅ | — | ✅ `ebirr` | Yes (QR or pasted receipt link) |
| **Wegagen** | ✅ | — | ✅ `wegagen` | Yes (QR or pasted receipt link) |
| **Bunna** | ✅ | — | ✅ `bunna` | Yes (QR or pasted receipt link) |
| **ZamZam** | ✅ | — | ✅ `zamzam` | Yes (QR or pasted receipt link) |
| **Zemen, Coop, Hibret, Nib, Berhan, Amhara, Oromia, Ahadu** | ✅ QR host / keyword recognition | — | — | Owner checks via official link |
| **Other banks** | Code + amount extraction (plus `Enat` / `Global` keywords) | — | — | Owner verifies manually |

> **Verification order:** The bot tries its direct bank check first (CBE PDF, CBE v2 browser link, or telebirr HTML). If that bank isn't supported directly or gives no clear answer (timeout, HTTP 403/429/5xx), it falls back to [cheki](https://cheki.et) (`CHEKI=1`). Only a clear `ok`, `mismatch`, or `not_found` answer is treated as final — network errors and rate limits keep the entry in **Waiting** so genuine receipts aren't falsely flagged as fraud.
>
> Transferred amounts are extracted **instead of** fee/VAT/balance/"Total Amount Debited" lines.

## Roles & Telegram Commands

The platform supports **multiple independent stores** with three roles. New users simply message `/start` to get their numeric Telegram ID.

### Waiter / Cashier (1 store)
- Send a **photo / screenshot** (or uncompressed image document) with the QR code visible, paste an official **receipt link**, forward a **bank SMS**, or type `CODE AMOUNT` (one payment per line).
- **Reply** to the bot's receipt message (or send a plain amount when prompted) to fill in a missing code or amount.
- `/today` — list today's entries and personal totals.
- `/undo` — soft-delete your last entry (only within 10 minutes, while still `pending`, and only if unflagged / not a duplicate).
- `/help` — usage guide.

### Business Owner (1 store)
Receives every waiter's receipt photo with the verification result, instant 🚨 fraud alerts, running daily totals, and an automatic end-of-day summary at `DAILY_REPORT_TIME`.

| Command | Description |
|---|---|
| `/report` | Open the Telegram Mini App dashboard |
| `/summary [today\|yesterday\|YYYY-MM-DD\|YYYY-MM\|YYYY]` | Text summary with Valid / Fraud / Waiting, fraud reason groups, per-waiter, per-bank, and top customer totals |
| `/pdf [period]` | Generate and send an A4 PDF financial reconciliation report (requires Playwright + Chromium) |
| `/export [period]` | Export transactions as a UTF-8 CSV (with BOM for Excel) |
| `/mybusiness` | View store info, waiter count, saved accounts, and configuration warnings |
| `/setcbe <13-digit account>` | Set Commercial Bank of Ethiopia account (validated: 13 digits starting with `1`) |
| `/settelebirr <phone>` | Set telebirr number (`09…`, `07…`, or `+251…`, normalized to `09…`/`07…`) |
| `/setnames <Name 1, Name 2>` | Set account holder name(s) exactly as printed on receipts |
| `/addwaiter <tg_id\|@user> [name]` | Register a waiter (alias: `/addcashier`) |
| `/waiters` | List active waiters (alias: `/cashiers`) |
| `/removewaiter <tg_id\|@user>` | Remove a waiter (alias: `/remove`; past entries are kept) |
| `/smslink [new]` | *(Only when `SMS_CONFIRM=1`)* Get or rotate the store's webhook URL for Android SMS forwarding |
| `/credits [date]` | *(Only when `SMS_CONFIRM=1`)* List bank SMS credits received with no matching waiter receipt |

*Other bank accounts (Abyssinia, Dashen, Awash, etc.) can be added from the dashboard's **Accounts** tab.*

### Platform Admin (`OWNER_IDS` in `.env`)
| Command | Description |
|---|---|
| `/addowner <tg_id\|@user> <Business Name>` | Create a store and assign its owner |
| `/owners` | List all active stores, owners, and waiter counts |
| `/removeowner <tg_id\|@user>` | Remove an owner and close their store (records are preserved) |
| `/report` | Open the dashboard with access to all stores |

> **Note on Bank SMS Confirmation:** Confirmation via forwarded owner bank SMS and the `/sms/{token}` webhook is **turned off by default** (`SMS_CONFIRM=0`). By default, receipts are verified solely from the waiter's submitted screenshot/link/code. Set `SMS_CONFIRM=1` to enable it.

## Telegram Mini App Dashboard

Served by `web.py` + `webapp/index.html`, styled with Telegram theme variables (with light/dark browser fallbacks), and authenticated on every `/api/*` request with Telegram's HMAC-SHA256-signed `initData`.

- **Admin view:** Platform KPIs (open stores, waiters, total verified amount), **Stores** list with edit / close / reopen controls, **Add owner** form, and store switcher in **Sales**.
- **Owner view:**
  - **Sales:** Day / Month / Year selector, hero Valid total with Fraud & Waiting quick-jump tiles, attention banners (fraud, problems, duplicates, missing info, account warnings), per-waiter breakdown, bank & top-customer breakdowns, daily **bank statement reconciliation** (shows missing/extra money), CSV & PDF downloads, "Mark clean ones valid", search, filter chips, full receipt photo viewer, manual Valid / Fraud (with preset or custom reason) / Back to waiting / Not a duplicate / Edit code & amount / Re-check with bank actions.
  - **Waiters:** Add or remove waiters by Telegram ID.
  - **Accounts:** Validated form for CBE, telebirr, other bank accounts (6–20 digits, comma-separated), and account holder names with inline error and warning messages.
- **Waiter view:** Personal payments and Valid/Waiting/Fraud counts only (no store-wide breakdowns).

## Receipt Parsing & Fraud Checks

1. **QR decoding (`parsing.py`):** Uses OpenCV (`QRCodeDetector`, with 2× cubic upscaling for small QRs). Supports official bank URLs, EMVCo merchant/payment QRs, JSON payloads, generic URL query/path params, and raw text.
2. **Two-pass OCR (`parsing.py`):** When Tesseract is installed, runs grayscale pass 1 (`--psm 3`, auto-inverting dark-mode screenshots and capping image size at 2000 px), and only runs pass 2 (upscaling + CLAHE contrast + Gaussian blur + Otsu binarization + deskew, `--psm 6`) if pass 1 missed the reference or amount.
3. **Reference validation & look-alike repair (`banks.py`):** Enforces bank reference formats (`FT` + 5 digits + 5 alphanumerics for CBE/Abyssinia, 10-char telebirr codes with month/day date correction, Dashen, etc.), repairs OCR look-alikes (`O/0`, `I/1`, `S/5`, `B/8`, `Z/2`, `G/6`) **only** in fixed letter/digit positions, and rejects phone numbers, account numbers, dates, timestamps, currency strings, and TIN/VAT/branch contexts.
4. **Offline & online fraud checks (`verify.py`):**
   - **Wrong receiver** — receiver account suffix or full name doesn't match the store's saved accounts/names (single first-name OCR slips ≥ 0.8 similarity aren't falsely flagged).
   - **Duplicate receipt** — earlier non-rejected, non-deleted payment shares the same `tx_ref` or official `receipt_url` (checked across stores too; the earlier entry stays intact and the later copy is marked fraud).
   - **Tamper alert** — OCR transaction code on the screenshot differs from the QR code (beyond OCR look-alike characters).
   - **Suspicious QR link** — QR points to a URL whose hostname is not in `banks.HOSTS`. (Non-bank URLs in plain text/SMS are ignored to avoid false positives from adverts.)
   - **Bank mismatch / not found** — bank reports non-success status, different reference, different amount (> 0.009 tolerance), wrong receiver, or no such transaction. *(When the bank was only guessed from the code's shape, a `cheki` 422 becomes Waiting instead of Fraud.)*
   - **Old / future receipt warning** — receipts older than `MAX_RECEIPT_AGE_HOURS` (default 24 h) or > 15 min in the future are flagged for owner review rather than rejected outright.

## Quick Start (Local)

### Prerequisites
- **Python 3.10+** (Docker image uses Python 3.12)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- Your Telegram user ID from [@userinfobot](https://t.me/userinfobot)
- **Optional (recommended) for reading screenshots without QR codes:** [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki) (`winget install UB-Mannheim.TesseractOCR` on Windows, `apt install tesseract-ocr` on Debian/Ubuntu) + `pytesseract` (already in `requirements.txt`).
- **Chromium via Playwright:** automatically downloaded by `start.bat` and `Dockerfile`; needed for CBE v2 QR links (`mbreciept.cbe.com.et`) and `/pdf` reports.

### Option A: Windows (`start.bat`)
1. Copy `.env.example` to `.env` and set at minimum `BOT_TOKEN` and `OWNER_IDS`.
2. Double-click `start.bat` (or run `.\start.bat`). It creates `.venv`, installs `requirements.txt`, downloads Playwright Chromium, downloads `cloudflared.exe` for the automatic HTTPS dashboard tunnel, and launches `python main.py`.

### Option B: Manual Setup
```powershell
python -m venv .venv
.\.venv\Scripts\activate      # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
copy .env.example .env        # macOS/Linux: cp .env.example .env
# Edit .env with your BOT_TOKEN and OWNER_IDS
python main.py
```

If `WEBAPP_URL` is left empty, `tunnel.py` automatically downloads and starts a `cloudflared` quick tunnel (`https://*.trycloudflare.com`, URL changes on every restart) and refreshes owner chat menu buttons on startup.

Open the bot in Telegram, press **Start** as admin, then add your first business owner with `/addowner <telegram_id> <Store Name>`.

### Testing Receipts Without Telegram

`test_receipt.py` runs parsing, receiver checks, and the online bank check locally (no real `.env` required):

```powershell
python test_receipt.py path\to\screenshot.png
python test_receipt.py path\to\screenshot.png "optional caption"
python test_receipt.py --text "FT263113HT19 100"
python test_receipt.py --no-bank path\to\screenshot.png
```

To inspect how a JavaScript-rendered CBE receipt link (`mbreciept.cbe.com.et`) loads its data, use:

```powershell
python probe_cbe_link.py https://mbreciept.cbe.com.et/v2-xxxxxxxx
```

## Configuration (`.env`)

See [`.env.example`](.env.example) for a template. Defaults below reflect [`config.py`](config.py).

| Variable | Default | Description |
|---|---|---|
| `BOT_TOKEN` | *(required)* | Bot token from `@BotFather` |
| `OWNER_IDS` | *(required)* | Comma-separated numeric Telegram IDs of platform admins |
| `TELEGRAM_PROXY` | `""` | Optional proxy URL (`socks5://…` or `http://…`); falls back to `HTTPS_PROXY` |
| `BANK_CHECK` | `1` | Enable online bank checks (`1` = on, `0` = off) |
| `AUTO_VERIFY` | `1` | Auto-mark clean bank-confirmed receipts as Valid (`1` = on, `0` = off) |
| `BANK_TIMEOUT` | `20` | HTTP and browser timeout (seconds) for direct bank checks |
| `MAX_RECEIPT_AGE_HOURS` | `24` | Flag receipts older than this many hours |
| `CHEKI` | `1` | Enable `cheki` fallback verification (`1` = on, `0` = off) |
| `CHEKI_URL` | `https://cheki.et` | Base URL for `cheki` (point to a self-hosted instance to verify inside Ethiopia) |
| `CHEKI_TIMEOUT` | `65` | Timeout (seconds) for `cheki` requests |
| `RECHECK_MINUTES` | `30` | Interval between automatic re-checks of Waiting payments (`0` = off) |
| `RECHECK_HOURS` | `24` | How far back to re-check Waiting payments |
| `RECHECK_LIMIT` | `15` | Max Waiting payments checked per round |
| `SMS_CONFIRM` | `0` | Enable owner bank SMS confirmation (`/smslink`, `/credits`, `POST /sms/{token}`) |
| `WEBAPP_URL` | `""` | Public HTTPS URL for the Mini App (auto-uses `RENDER_EXTERNAL_URL`, else `cloudflared` tunnel) |
| `WEB_HOST` | `0.0.0.0` | Local bind host for `aiohttp` server |
| `WEB_PORT` | `8080` | Local bind port (falls back to `PORT` on Render) |
| `BROWSER_PAGES` | `3` (`1` on Render) | Max concurrent Playwright Chromium pages (memory control) |
| `BACKUP_CHAT_ID` | `""` | Private Telegram channel ID (`-100…`) for compressed SQLite backup/restore |
| `BACKUP_EVERY_SECONDS` | `120` | Backup interval when the database has changed |
| `KEEP_AWAKE_SECONDS` | `600` | Self-ping interval when running on Render (`0` = off) |
| `TIMEZONE` | `UTC` (`Africa/Addis_Ababa` in `.env.example`) | IANA timezone for days, reports, and display timestamps |
| `DAY_START_HOUR` | `0` | Business day cutoff hour (e.g., `4` counts sales before 04:00 under the previous day) |
| `DAILY_REPORT_TIME` | `23:00` | Local time (`HH:MM`) for nightly owner summaries |
| `CURRENCY` | `ETB` | Default currency symbol/code |
| `DATA_DIR` | `./data` | Directory for `payments.db`, `photos/`, and `debug/` |
| `MY_ACCOUNTS`, `MY_NAMES`, `JOIN_CODE` | `""` | Legacy defaults used by `test_receipt.py` and upgrading pre-multi-store databases (each store manages its own accounts in SQLite) |

## Deployment

> **Run only one instance per bot token.** Running locally and in the cloud at the same time causes Telegram polling conflicts.

- **Render (Free Tier, Docker):** Uses [`Dockerfile`](Dockerfile) (Python 3.12 + Tesseract + Chromium), `BACKUP_CHAT_ID` to persist SQLite inside a private Telegram channel, `photo_file_id` to re-download receipt photos from Telegram if the ephemeral disk resets, and a keep-awake pinger. Full step-by-step guide: **[`DEPLOY_RENDER.md`](DEPLOY_RENDER.md)**.
- **Oracle Cloud / Ubuntu VPS (systemd + cron):** Automated PowerShell uploader ([`deploy/deploy.ps1`](deploy/deploy.ps1)) and server installer ([`deploy/server_setup.sh`](deploy/server_setup.sh)) with `cloudflared`, `systemd` auto-restart, and daily 03:00 SQLite backups (14-day retention). Full guide: **[`deploy/README.md`](deploy/README.md)**.
- **Docker:**
  ```bash
  docker build -t transaction-checker .
  docker run --env-file .env -p 8080:8080 -v "$(pwd)/data:/app/data" transaction-checker
  ```

## HTTP API (`web.py`)

All `/api/*` endpoints require a valid Telegram Mini App `initData` (passed via `X-Telegram-Init-Data` header or `auth` query parameter, verified with HMAC-SHA256 and max age 24 h).

| Method & Path | Access | Purpose |
|---|---|---|
| `GET /` | Public | Serves `webapp/index.html` |
| `POST /sms/{token}` | Secret token (`SMS_CONFIRM=1`) | Receives forwarded bank SMS (JSON, form-encoded, multipart, or plain text; rate-limited to 30/min/store) |
| `GET /api/me` | Authenticated | Current user, role, and accessible stores |
| `GET /api/platform/stats` | Admin | Platform-wide store, waiter, and verified volume stats |
| `GET /api/businesses` · `POST /api/businesses` | Admin (GET: also Owner) | List stores / create store & assign owner |
| `PUT /api/business/{id}` · `DELETE /api/business/{id}` | Admin | Rename, reassign owner, reopen, or deactivate store |
| `PUT /api/business/{id}/settings` | Owner / Admin | Save & validate CBE, telebirr, other accounts, and names |
| `GET/POST /api/business/{id}/waiters` · `DELETE /api/business/{id}/waiters/{wid}` | Owner / Admin | List, add, or remove waiters |
| `GET /api/report-data` | Waiter / Owner / Admin | Summary, serialized payments, and recent periods (`day`/`month`/`year`; waiters see only their own entries) |
| `GET /api/days` · `GET /api/day/{day}` | Waiter / Owner / Admin | Recent days / single-day summary & payments |
| `POST /api/day/{day}/verify-all` | Owner / Admin | Mark clean, unflagged pending entries as Valid |
| `PUT /api/day/{day}/bank` | Owner / Admin | Save bank statement total and compute difference |
| `POST /api/day/{day}/export` | Owner / Admin | Send day's CSV to the requester's Telegram chat |
| `GET /api/pdf` | Owner / Admin | Download A4 PDF report for `period_type` & `period_value` |
| `PATCH /api/payments/{pid}` | Owner / Admin | Update status (with optional `reason`), amount, `tx_ref`, or clear duplicate |
| `POST /api/payments/{pid}/check` | Owner / Admin | Trigger an immediate bank verification check |
| `GET /api/photo/{pid}` | Owner / Admin / Submitting waiter | Serve receipt photo (auto re-fetches from Telegram via `photo_file_id` if missing on disk) |

## Data Storage & Backups

- **Database:** `data/payments.db` (SQLite in WAL mode). Tables: `businesses`, `business_owners`, `business_waiters`, `users`, `payments`, `days`, `business_requests` (reserved/unused schema table), and `bank_credits`. Schema migrations run automatically on startup in `db.init()`.
- **Photos:** `data/photos/<YYYY-MM-DD>/<uuid>.jpg`. Each record also stores Telegram's `photo_file_id` so photos can be recovered if local files are lost.
- **Debug snapshots:** `data/debug/*.txt` stores up to the 200 newest rendered pages from `receipt_browser.py` (contains receipt details — handle accordingly and do not commit).
- **Audit trail:** `/undo` and store closure use soft deletes (`deleted_at` / `active=0`) so records and photo evidence are preserved.
- **Backups:** Back up `data/` on local installs; use `BACKUP_CHAT_ID` on ephemeral hosts (Render) or the built-in daily cron backup in `/opt/transaction-checker/backups/` on Ubuntu VPS installs.

## Project Structure

| Path | Purpose |
|---|---|
| `main.py` | Entry point: initializes bot, restores cloud backup, starts web server, `cloudflared` tunnel, periodic backup, keep-awake, and re-check loops |
| `config.py` | Environment variable loading, validation, timezone/business-day helpers, and money formatting |
| `bot.py` | Telegram command handlers, photo/text ingestion, owner alerts, running totals, nightly reports, and background re-checks |
| `parsing.py` | OpenCV QR decoding, EMVCo/JSON/URL QR parsing, two-pass Tesseract OCR, reference candidate scoring, and caption merging |
| `banks.py` | Bank hosts/keywords, receipt & SMS regex parsers, reference templates & OCR look-alike repair, receiver matching, direct CBE/telebirr/browser verification |
| `cheki.py` | Fallback receipt verification through `cheki` (`/api/verify`) covering 12 Ethiopian banks & wallets |
| `receipt_browser.py` | Playwright/Chromium headless loader for JavaScript-rendered receipt pages (e.g., `mbreciept.cbe.com.et`) |
| `verify.py` | Orchestrates offline fraud rules, bank/SMS checks, and sorting into Valid / Fraud / Waiting with plain-English `fraud_reason` |
| `store_accounts.py` | Validation, normalization, and warnings for CBE accounts, telebirr numbers, other bank accounts, and account holder names |
| `db.py` | Thread-safe SQLite storage, schema migrations, multi-store queries, summaries, soft deletes, and `bank_credits` |
| `web.py` | `aiohttp` REST API, Telegram `initData` HMAC auth, role/store access control, photo re-download, and optional `/sms/{token}` webhook |
| `webapp/index.html` | Single-page Telegram Mini App dashboard (Admin, Owner, and Waiter interfaces) |
| `reports.py` | Formatted HTML Telegram summaries, fraud reason grouping, and UTF-8 CSV export |
| `pdf_report.py` | Publication-grade HTML-to-PDF A4 report generator (via Playwright) |
| `cloud_backup.py` | Gzip-compressed SQLite backup and restore using a pinned message in a private Telegram channel |
| `tunnel.py` | Auto-downloads and runs `cloudflared` quick HTTPS tunnel when `WEBAPP_URL` is unset |
| `test_receipt.py` | CLI tool to test receipt image/text parsing and bank checks without Telegram |
| `probe_cbe_link.py` | Diagnostic helper to inspect how a `mbreciept.cbe.com.et` link loads its data |
| `start.bat` | One-click Windows bootstrapper and launcher |
| `Dockerfile` / `.dockerignore` | Container image with Python 3.12, Tesseract OCR, and Playwright Chromium |
| `DEPLOY_RENDER.md` | Free-tier Render deployment guide |
| `deploy/` | Oracle Cloud / Ubuntu VPS deployment scripts (`deploy.ps1`, `server_setup.sh`, `README.md`) |

## Limitations & Notes

- **Unofficial bank endpoints:** Direct checks scrape public bank receipt pages (`apps.cbe.com.et`, `transactioninfo.ethiotelecom.et`, `mbreciept.cbe.com.et`). If a bank changes its layout or blocks your IP (e.g., `HTTP 403` from outside Ethiopia), affected receipts stay in **Waiting** until checked via `cheki` or manually verified by the owner.
- **Self-hosting `cheki`:** The default `https://cheki.et` is a free public service with rate limits and may also be blocked from reaching Ethiopia-only endpoints (telebirr, M-Pesa). Point `CHEKI_URL` to your own instance running inside Ethiopia for best coverage.
- **Single-instance polling:** `main.py` uses Telegram long polling; never run two copies with the same `BOT_TOKEN` simultaneously.
