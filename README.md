# Email Automation

A self-hosted cold-outreach engine. It pulls prospects from Google Sheets, renders
personalised first-touch emails from reusable templates (optionally rewritten by an
LLM), and sends them through your own SMTP mailbox with human pacing
(randomised delays, working hours, hourly/daily caps, sender warm-up).

On top of that, two safety layers run continuously:

- **Reply and bounce tracking** over IMAP, so a campaign stops the moment a real
  person answers or an address bounces.
- **A global pitch ledger** that guarantees an email address receives a first
  touch from exactly one campaign across the whole workspace.

The app is a FastAPI backend serving a vanilla-JS dashboard, backed by PostgreSQL
(Neon) in production and plain JSON/CSV files for local development.

---

## Table of contents

1. [Overview](#overview)
2. [Architecture and stack](#architecture-and-stack)
3. [Core features](#core-features)
   - [Campaign console](#campaign-console)
   - [Phase 1 — Follow-up sequences](#phase-1--follow-up-sequences)
   - [Phase 2 — Reply and bounce tracking](#phase-2--reply-and-bounce-tracking)
   - [Phase 3 — Cross-campaign deduplication](#phase-3--cross-campaign-deduplication)
   - [Supporting features](#supporting-features)
4. [Setup and installation](#setup-and-installation)
5. [Running the app](#running-the-app)
6. [Testing and linting](#testing-and-linting)
7. [Deployment](#deployment)
8. [API reference](#api-reference)
9. [Operations runbook](#operations-runbook)
10. [Known limitations](#known-limitations)

---

## Overview

### What it does

| Capability | Detail |
|---|---|
| Prospect ingestion | Google Sheets (public CSV link or service account), CSV upload, or manual entry. Five mapped columns; phone columns ignored. |
| Personalisation | `{{First Name}}`, `{{Position}}`, `{{Company Name}}`, `{{signature}}`, and related placeholders, with optional AI rewriting per campaign. |
| Safe pacing | Per-campaign hourly/daily caps, randomised inter-send delay (default 4–12 min), working-hours window, weekday-only option, per-sender daily caps and a 12-day warm-up curve. |
| Durability | Every campaign is a single JSON document in PostgreSQL with atomic row locking; the local file backend exists for development only. |
| Sequences | Up to five threaded follow-up steps, each with its own template and delay. |
| Feedback loop | IMAP polling for human replies, auto-replies, and NDR bounces, with per-sender health reporting. |
| Deduplication | One address is pitched once, by one campaign, ever — then marked `deduped` everywhere else. |
| Compliance | One-click unsubscribe (`List-Unsubscribe` + `List-Unsubscribe-Post`), signed links, and a suppression list enforced at every send path. |

### What it is not

It is not a bulk mailer. There is no OAuth, no inbound mailbox UI, no CRM, and no
automatic DNS configuration. See [Known limitations](#known-limitations).

---

## Architecture and stack

```
┌──────────────────────────┐        ┌───────────────────────────────┐
│  Vanilla JS frontend     │  HTTP  │  FastAPI backend               │
│  /  (dashboard)          │───────▶│  backend/app.py (routes)       │
│  /campaigns (console)    │        │  backend/outreach.py (engine)  │
└──────────────────────────┘        │  backend/reply_tracker.py      │
                                    │  backend/pitch_ledger.py       │
                                    └───────┬───────────────┬────────┘
                                            │               │
                              ┌─────────────▼───┐   ┌───────▼──────────┐
                              │ PostgreSQL/Neon │   │ SMTP + IMAP       │
                              │ or local files  │   │ (your mailbox)    │
                              └─────────────────┘   └──────────────────┘
```

| Layer | Choice |
|---|---|
| Backend | FastAPI + Uvicorn, Python 3.11+ |
| Frontend | Vanilla JavaScript, HTML, CSS — no build step |
| Database | PostgreSQL 14+ via `psycopg` 3 (Neon compatible); JSON/CSV files locally |
| Email out | SMTP over SSL (465) or STARTTLS (587): Zoho, Gmail, or custom |
| Email in | IMAP over SSL (993) or STARTTLS (143), per sender |
| LLM (optional) | Groq (default) or Anthropic |
| Hosting | Vercel Python function + Vercel Cron, or any long-lived container/VPS |

### Repository layout

```text
email-automation/
├── backend/
│   ├── app.py               # FastAPI app, auth, all HTTP routes
│   ├── outreach.py          # Senders, brands, templates, campaigns, queue, report
│   ├── reply_tracker.py     # IMAP polling, reply/auto-reply/bounce classification
│   ├── pitch_ledger.py      # Global pitched-address ledger (Phase 3)
│   ├── database.py          # PostgreSQL schema + queries (incl. pitched_emails)
│   ├── config.py            # Environment parsing and defaults
│   ├── sender.py            # SMTP delivery and Message-ID/threading headers
│   ├── sheets.py            # Google Sheets parsing, header mapping, gid handling
│   ├── llm.py               # Pitch generation and spam scoring
│   ├── companies.py         # Pitching-company profiles
│   ├── deliverability.py    # SPF/DKIM/DMARC DNS checks
│   ├── credential_crypto.py # Fernet encryption for stored sender secrets
│   ├── suppressions.py      # Unsubscribe suppression list
│   ├── unsubscribe.py       # Signed unsubscribe links
│   ├── verifier.py          # Address format, domain, MX checks
│   ├── migrate_to_neon.py   # One-time local → Postgres migration
│   └── main.py              # Standalone batch CLI sender
├── frontend/                # Dashboard, login, campaign console (HTML/JS/CSS)
├── tests/                   # pytest suite (156 tests)
├── api/index.py             # Vercel serverless entrypoint
├── main.py                  # `uvicorn main:app` ASGI shim
├── vercel.json              # Routing + cron configuration
├── requirements.txt         # Runtime dependencies
├── requirements-dev.txt     # pytest, httpx, ruff
├── .env.example             # Safe environment template
└── .local-data/             # Local state (git-ignored, never commit)
```

---

## Core features

### Campaign console

`/campaigns` is the operational surface. It manages four kinds of objects:

- **Senders** — SMTP/IMAP accounts. Each has its own credentials, From name,
  hourly/daily cap, timezone, warm-up state, and per-domain DNS setup (DKIM
  selector, SPF include, DMARC policy). **Test** validates the SMTP login or sends
  a real test email; **Test IMAP** validates mailbox access; **DNS** reports
  SPF/DKIM/DMARC plus the exact records to publish.
- **Brands** — domain, description, and signature block.
- **Templates** — subject and body with placeholders, plus an optional AI prompt
  used only when the campaign enables AI personalisation.
- **Campaigns** — fully isolated: own sheet, column mapping, template, brand,
  sender, timezone, caps, delay window, schedule, and follow-up sequence.

Recipient states are terminal or in-flight: `queued`, `scheduled`, `sending`,
`sent`, `stale`, `failed`, `bounced`, `replied`, `deduped`, `suppressed`.

---

### Phase 1 — Follow-up sequences

A campaign can attach **up to five follow-up steps**, each fired 1–60 days after
the previous message.

- Each step uses its own template.
- Follow-ups are threaded with `In-Reply-To` and `References` headers, so they
  land in the original conversation rather than as new cold emails.
- They consume exactly the same campaign and sender hourly/daily budget as initial
  sends — there is no separate allowance.
- A bounce, failure, suppression, unsubscribe, or detected human reply stops the
  sequence immediately; a bounce on any step cancels the remaining steps.
- Randomised delays and the working-hours window apply to follow-ups too.

---

### Phase 2 — Reply and bounce tracking

Each sender can poll its own mailbox. Enable **Poll this mailbox for replies** in
the sender editor and save. IMAP host/port/security are optional and default per
provider:

| Provider | IMAP host | Port | Security |
|---|---|---|---|
| `zoho` | `imap.zoho.com` | 993 | SSL |
| `gmail` | `imap.gmail.com` | 993 | SSL |
| custom | user-supplied | user-supplied | SSL, or STARTTLS on 143 |

The IMAP login falls back to the sender's SMTP username and reuses the same stored
app password — secrets are never duplicated in state.

**Classification.** Detection runs once per poll interval, in the background only:

- **Human reply** — matched by `In-Reply-To`/`References` threading, or by sender
  address plus a `Re:` subject after `sent_at`. The recipient becomes `replied`,
  the message id, snippet, and kind are stored, a `Replied:` event is written, and
  all pending follow-ups are cancelled.
- **Auto-reply** — `Auto-Submitted: auto-replied|auto-generated`, an auto-reply
  subject prefix (`automatic reply`, `auto-reply`, `out of office`, `ooo:`), or
  `Precedence: auto_reply`. Recorded as `reply_kind = "auto_reply"` with its
  snippet, but **status does not change and follow-ups continue**. An
  out-of-office bounce-back is not a real answer.
- **Bounce (NDR)** — a `multipart/report` with `report-type=delivery-status`, or a
  `postmaster@` sender. The failed recipient is extracted along with the
  diagnostic string, marked `bounced`, and its follow-ups stop.

**Idempotency and health.** Processed `Message-ID`s are retained per sender (last
1000) so overlapping UID ranges are no-ops; `last_imap_uid` bounds the next
search. Per-sender health (`last_imap_checked_at`, `last_imap_error`,
`last_imap_error_kind`, `last_imap_uid`) is exposed by `GET /api/senders` and
rendered in the console. One sender failing never stops the poll or the queue —
the error is recorded verbatim and the loop continues.

**Scheduling.** A long-lived process starts a poller thread every
`IMAP_POLL_INTERVAL_SECONDS` (default 600) and skips it when `VERCEL` is set.
Serverless deployments call `POST /api/replies/tick` from a cron instead, with the
same `CRON_SECRET` authentication and the same `DATABASE_URL` requirement as the
queue tick. Both call `imap_poll_once()`. A per-sender in-process lock prevents
double fetching inside one process; across processes the lock is local, so run the
poller from a single point.

**Serverless (Vercel Hobby).** There is no resident watcher and Hobby cron only
runs daily, so `.github/workflows/reply-check.yml` calls `POST /api/replies/check`
every 5 minutes (GitHub's scheduler can delay runs under load). It needs the repo
secret `CRON_SECRET` (same value as on Vercel) and optionally the repo variable
`APP_URL` (defaults to the production URL baked into the workflow). Replies are also
checked whenever the queue runs (every queue run polls due mailboxes before
claiming sends) and whenever the console wakes the server on page load, so a reply
stops follow-ups before the next send goes out even if the workflow is disabled.

**Reply inbox.** A sender can send replies to a different connected account: in the
sender editor, under reply tracking, choose **Where should replies go?**. Pick an
account that already has reply tracking on. The `Reply-To` header then uses that
account's address, and replies found in its mailbox stop this sender's follow-ups.
The setting lives on the sender (not the campaign) because the mailbox credentials
and watchers are per account and every campaign using the sender inherits it.

> ### Zoho Free plan limitation
>
> **Zoho's Free plan does not include IMAP.** The server rejects the login with a
> plan-restriction error such as `feature not available for your account` (the
> exact wording varies; a freshly created mailbox may instead answer
> `You are yet to enable IMAP for your account`). The app records the provider's
> text verbatim, shows it in red on the sender card, and **keeps sending through
> SMTP** — the queue is unaffected.
>
> Upgrade paths to read replies on Zoho:
>
> - **Zoho Mail Lite** (or higher) — adds IMAP/POP access and is the cheapest fix.
> - **Zoho Mail with Titan** — Titan mailboxes include IMAP on their own plans.
> - Or point the sender at a provider whose plan includes IMAP (Google Workspace,
>   Fastmail, a VPS mail server) while keeping Zoho for delivery.
>
> Free-plan accounts can still run the full send pipeline; only reply detection is
> unavailable. The console shows this hint automatically when a Zoho sender reports
> an `auth` error.

---

### Phase 3 — Cross-campaign deduplication

Campaigns are isolated in every other respect, but an **address is pitched once
across the workspace**.

`backend/pitch_ledger.py` maintains a global ledger of every address that received
an initial email. Before a campaign sends a first touch, it claims the address:

1. `followup_step == 0` and recipient status `queued`/`scheduled` → consult ledger.
2. Claim won → send the message, then confirm the ledger entry.
3. Claim lost → mark the recipient `deduped` and never send. No cap is consumed.

Follow-ups (`followup_step > 0`) **never consult the ledger** — the winning
campaign owns the whole sequence. `deduped` is terminal and counted separately: it
is not sent, not failed, and not bounced.

**Identity is the email string only**, normalised with `strip().lower()`. Gmail
dot-tricks and `+` sub-addressing are deliberately **not** unified, and there is no
person-level or domain-level dedup, so two spellings of one mailbox can be pitched
twice by design. A **bounced or replied** address stays in the ledger and still
counts as pitched; replies and bounces update the entry's status so the tooltip can
report it.

**Atomicity:**

- **PostgreSQL** — a `pitched_emails` table (`email TEXT PRIMARY KEY`), claimed via
  `INSERT ... ON CONFLICT (email) DO NOTHING RETURNING ...`. Exactly one caller can
  insert the key; the loser reads the committed row and marks itself deduped.
- **Local file mode** — the same check-and-write happens inside the existing
  `_STATE_LOCK` mutation under `state["pitched_emails"]`.

A claim is written *before* the message leaves, so the dedupe decision and the send
can never disagree. A definitive initial-send failure releases the reservation so a
later campaign may still pitch the address; an ambiguous result keeps the claim and
the recipient ends up `stale`/`failed` rather than double-sent. There is **no force
resend** override. Same-campaign duplicate addresses are still rejected at import
time by the normal import dedupe.

In the console, a deduped recipient shows a grey **Deduplicated** chip whose
tooltip reads *Already pitched in &lt;campaign&gt; on &lt;date&gt;*, there is a
**Deduplicated** filter chip, and the campaign report has a separate **Deduplicated**
tile.

---

### Supporting features

**Sender warm-up.** New senders start a 12-day warm-up clock and follow the curve
`5, 8, 12, 18, 25, 35, 50, 70, 100, 150, 200, 300` messages/day. The effective cap
is the lower of the sender's own `daily_limit` and the curve value for the day. A
sender with `daily_limit = 0` is still held to the curve while warming, then
becomes unlimited. Senders created before warm-up existed are treated as already
warmed. Tick **Skip warm-up** (or send `warmup_disabled`) to disable the ramp.
`/api/health` exposes `warmup_active` and `effective_daily_cap`; `/api/preflight`
explains where the cap came from.

**Google Sheets ingestion.** Paste a sheet URL; the app maps only **First Name**,
**Position / Job Title**, **Company Name**, **Personal Email**, and **Business
Email**, and ignores phone columns. Two read modes:

1. **Public link** — "Anyone with the link can view". No Google credentials needed.
2. **Service account** — set `GOOGLE_SERVICE_ACCOUNT_FILE` (path) or
   `GOOGLE_SERVICE_ACCOUNT_JSON` (inline), then share the sheet with the service
   account's `client_email` as Viewer.

**Preview sheet** shows headers and the auto-detected mapping before saving.
**Sync** imports new rows, skips duplicates and invalid addresses, and drops
suppressed addresses.

**Deliverability.** Outgoing mail is standards-compliant multipart
(`text/plain` + `text/html`) with `Date`, a `Message-ID` on the sender's domain,
and `Reply-To`. Every message carries `List-Unsubscribe` and
`List-Unsubscribe-Post: List-Unsubscribe=One-Click` plus a visible footer link to a
signed `/unsubscribe` URL. Set `APP_BASE_URL` so those links work from production
mail. The dashboard's **DNS** check validates SPF, DKIM, and DMARC for the active
sending domain; it is advisory, never a hard block.

**Suppression.** Unsubscribed and manually suppressed addresses are stored in
Postgres or `.local-data/suppressions.csv` and rejected by the dashboard, the pitch
endpoint, the queue, and the batch sender.

**Content safety.** The LLM scores subject *and* body for spam risk; a score of 7+
requires an explicit `confirm_high_spam` override. The UI colour-codes green ≤ 3,
amber 4–6, red ≥ 7.

**Reporting.** Per campaign: Sent, Queued, Bounced, Inboxed, Spam Alert,
Deduplicated, plus bounce/spam rates, a recipient table with manual status
correction, recent events, and a 14-day send series. Provider feedback can be
posted to `POST /api/outreach/webhook`.

**Queue durability without Redis/Celery.** Campaign state is one JSON document in
Postgres (`app_meta`) with an atomic row lock, or `.local-data/outreach.json`
locally. The file backend is development-only: outside development the app refuses
to start the worker and refuses a queue tick without `DATABASE_URL`. A claim marks
a recipient `sending` under the lock, so parallel campaigns, worker threads, and
serverless ticks cannot double-send. Unconfirmed claims become `stale` after 45
minutes (not failed, never retried) and only `failed` with reason `unconfirmed`
after 3 hours.

---

## Setup and installation

### Prerequisites

- Python **3.11+** (3.12 recommended)
- Node.js only for the `node --check` syntax check (no frontend build step)
- A PostgreSQL 14+ database for anything beyond local play (Neon free tier works)
- An SMTP mailbox with an app password

### 1. Clone and create a virtual environment

```bash
git clone https://github.com/awabmosama-sketch/Email-Automation-Tool.git
cd Email-Automation-Tool
python -m venv venv
```

Activate it:

```bash
# Git Bash / macOS / Linux
source venv/Scripts/activate    # Windows Git Bash
source venv/bin/activate        # macOS / Linux
```

```powershell
# PowerShell
.\venv\Scripts\Activate.ps1
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
pip install -r requirements-dev.txt   # tests + ruff
```

### 3. Configure the environment

```bash
cp .env.example .env
```

`.env` is git-ignored. Never commit it. The variables that matter:

#### Required for sending

| Variable | Purpose |
|---|---|
| `SMTP_PROVIDER` | `zoho` (default), `gmail`, or `custom` |
| `SMTP_USER` | Full mailbox address; also becomes the `From` address |
| `SMTP_PASSWORD` | App password / SMTP password |
| `SENDER_NAME` | Display name on outgoing mail |

Provider defaults:

| Provider | Host | Port | Security |
|---|---|---|---|
| `zoho` | `smtp.zoho.com` | 465 | SSL |
| `gmail` | `smtp.gmail.com` | 465 | SSL |
| `custom` | `SMTP_HOST` | `SMTP_PORT` | `SMTP_SECURITY` |

Regional Zoho accounts must set `SMTP_HOST` to `smtp.zoho.in`, `smtp.zoho.eu`,
`smtp.zoho.com.au`, or `smtp.zoho.jp`. Port 587 + `SMTP_SECURITY=starttls` is also
supported. With 2-step verification enabled, use a Zoho **App Password**
(Accounts → Security → App Passwords).

#### Persistence

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string (`postgresql://…?sslmode=require`). Unset → local files under `.local-data/`. Required in production. |
| `DATA_DIR` | Optional data-directory override (defaults to `.local-data/`, `/tmp/email-automation-data` on Vercel). |

Tables (including `pitched_emails`) are created automatically on the first database
request. To migrate existing local contacts and company profiles after setting
`DATABASE_URL`:

```bash
python -m backend.migrate_to_neon
```

#### Security and auth

| Variable | Purpose |
|---|---|
| `APP_EMAIL` / `APP_PASSWORD` | Enables sign-in only when **both** are set. Unset = auth disabled (local dev only). |
| `SESSION_SECRET` | Signs session cookies (7-day lifetime). Set it so sessions survive restarts. |
| `SENDER_CREDENTIAL_KEY` | Fernet key encrypting stored sender passwords. Falls back to `SESSION_SECRET`. Generate with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. |
| `SENDER_CREDENTIAL_KEY_LEGACY` | Only for rotating a previously used custom `SESSION_SECRET` (see runbook). |
| `CRON_SECRET` | Shared secret for `/api/queue/tick`, `/api/replies/tick`, `/api/replies/check`, `/api/replies/gmail-watch/renew`, and `/api/outreach/webhook`. Also set it as the GitHub repo secret `CRON_SECRET` for the reply-check workflow. |
| `QUEUE_TICK_SECRET` | Optional override of `CRON_SECRET`. |
| `AUTH_DISABLED` | Local development only: turns sign-in off even when `APP_EMAIL`/`APP_PASSWORD` are set. |

#### Queue and scheduling

| Variable | Default | Purpose |
|---|---|---|
| `QUEUE_WORKER_ENABLED` | `true` | In-process worker; set `false` on Vercel. |
| `QUEUE_TICK_SECONDS` | `30` | Worker tick interval. |
| `QUEUE_MAX_PER_TICK` | `10` | Recipients claimed per tick. |
| `IMAP_POLL_INTERVAL_SECONDS` | `600` | Reply poll interval for the worker. |
| `DEFAULT_HOURLY_LIMIT` | `8` | New campaign default. |
| `DEFAULT_DAILY_LIMIT` | `40` | New campaign default. |
| `DEFAULT_MIN_DELAY_MINUTES` / `DEFAULT_MAX_DELAY_MINUTES` | `4` / `12` | Randomised delay window. |
| `DEFAULT_WINDOW_START` / `DEFAULT_WINDOW_END` | `9` / `18` | Working hours. |
| `CAMPAIGN_TIMEZONE` | `UTC` | Default campaign timezone. |
| `DAILY_LIMIT` | `15` | Legacy cap for the batch CLI and composer. |

#### Optional

| Variable | Purpose |
|---|---|
| `LLM_PROVIDER` | `groq` (default) or `anthropic` |
| `GROQ_API_KEY` / `GROQ_MODEL` | Groq credentials |
| `ANTHROPIC_API_KEY` / `ANTHROPIC_MODEL` | Anthropic credentials |
| `APP_BASE_URL` | Public URL used to build unsubscribe links |
| `DKIM_SELECTOR` | Default DKIM selector for DNS checks |
| `GOOGLE_SERVICE_ACCOUNT_FILE` / `GOOGLE_SERVICE_ACCOUNT_JSON` | Private-sheet access |

---

## Running the app

The web app and API:

```bash
venv/Scripts/python.exe -u -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```

```bash
# macOS / Linux
venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```

Open:

- <http://127.0.0.1:8000> — dashboard
- <http://127.0.0.1:8000/campaigns> — campaign console
- <http://127.0.0.1:8000/docs> — OpenAPI documentation

To keep a log file (error-response references such as `Reference: cfcdcf06` map to
tracebacks in it):

```bash
venv/Scripts/python.exe -u -m uvicorn main:app --host 127.0.0.1 --port 8000 \
  --log-level info > .local-data/uvicorn.log 2>&1
```

The standalone batch sender (legacy, uses `DAILY_LIMIT`, not the campaign queue):

```bash
python -m backend.main
```

---

## Testing and linting

```bash
ruff check backend --select F      # undefined names, unused imports, f-string bugs
node --check frontend/campaigns.js # frontend syntax
python -m compileall -q backend    # byte-compile every module
pytest tests -q                    # full suite
```

The suite is fully offline: SMTP, IMAP, Google Sheets, and `DATABASE_URL` are all
stubbed or monkeypatched, and each test runs against a temporary file-backed state.
156 tests currently pass. Coverage by file:

| Test file | Area |
|---|---|
| `test_followups.py` | Scheduling, threading, suppression, caps, stop reasons |
| `test_reply_tracking.py` | Reply/auto-reply/bounce classification and ledger hooks |
| `test_dedup.py` | Cross-campaign ledger claims, dedupe status, tooltip metadata |
| `test_credentials_and_queue.py` | Encryption, claim atomicity, stale handling |
| `test_import.py`, `test_sheets_sheet.py`, `test_gid_handling.py` | Sheets ingestion and tab ids |
| `test_preflight.py`, `test_alignment.py`, `test_sending_limits.py` | Readiness, domain alignment, caps |
| `test_warmup.py`, `test_sender_dns.py` | Warm-up curve, SPF/DKIM/DMARC checks |
| `test_templates.py`, `test_ai_personalization.py`, `test_content_risk.py` | Rendering, personalisation, spam scoring |
| `test_contact_detail.py`, `test_friendly_errors.py` | Contact API, error envelope |

---

## Deployment

### Vercel + Neon

1. Create a Neon Postgres database and copy the pooled connection string.
2. Import the repository into Vercel. `api/index.py` and `vercel.json` are already
   wired up.
3. Add environment variables (Project → Settings → Environment Variables):
   `DATABASE_URL`, `SESSION_SECRET`, `SENDER_CREDENTIAL_KEY`, `CRON_SECRET`,
   `APP_EMAIL`, `APP_PASSWORD`, `APP_BASE_URL`, `SMTP_PROVIDER`, `SMTP_USER`,
   `SMTP_PASSWORD`, `SENDER_NAME`, `LLM_PROVIDER` plus the matching API key, and
   `QUEUE_WORKER_ENABLED=false`. Add `SMTP_HOST` only for a regional Zoho host or a
   custom provider.
4. Redeploy after any environment change.
5. Deploy with default build settings.

### Cron ticks

Serverless processes do not keep the worker thread alive, so sending and polling
must be driven by cron:

| Endpoint | Method | Auth | Purpose |
|---|---|---|---|
| `/api/queue/tick` | `GET` or `POST` | `Authorization: Bearer $CRON_SECRET`, `X-Queue-Secret`, or `?secret=` | Claim and send due recipients |
| `/api/replies/tick` | `GET` or `POST` | same | Poll IMAP for replies and bounces |
| `/api/replies/check` | `POST` | same (also a signed-in session) | One reply pass for every reply-tracking sender; called by the GitHub Actions workflow |

Vercel sends `Authorization: Bearer <CRON_SECRET>` automatically. The repo's
`vercel.json` currently contains a single daily queue cron
(`0 9 * * *`); reply checks run from GitHub Actions (see above). On a plan that
allows it, you can run the queue continuously by adding entries such as:

```json
{
  "crons": [
    { "path": "/api/queue/tick", "schedule": "*/5 * * * *" },
    { "path": "/api/replies/tick", "schedule": "*/15 * * * *" }
  ]
}
```

Hobby plans limit cron frequency; check your plan before tightening the schedule.
On a long-lived host instead, set `QUEUE_WORKER_ENABLED=true` and let the worker
handle both queue ticks and IMAP polling.

### Wake-up catch-up (serverless)

Vercel spins a function down when no request arrives, so a send that fell due
while the instance was asleep waits for the next cron invocation. On the free
plan the shipped queue cron is daily, and scheduled crons can be delayed, so an
overdue email could sit for a long time.

`POST /api/queue/wake` closes that gap: the dashboard calls it on page load,
so simply opening the console processes overdue recipients. The endpoint:

- does nothing when **Settings → Serverless deployment → Enable wake-up
  catch-up** is off;
- records `last_catchup_tick` and dispatches at most one queue run per 60
  seconds, so repeated reloads cannot claim the same rows;
- processes the queue in a background task and returns immediately.

The catch-up path relies on the normal queue math: any recipient
whose `scheduled_at` is in the past is claimed as soon as the queue runs. Inside
the campaign's sending window it sends immediately; outside the window it is
rescheduled for the next window start (for a 09:00–18:00 campaign, a run at 8 PM
moves the send to tomorrow 09:00) instead of going out early.

The Settings card shows the last catch-up time and a **Force catch-up now**
button for a manual run. Cron ticks still work and remain the right choice for
continuous sending; the wake-up system just makes the UI a reliable trigger.

### Other hosts

Any container or VPS works: install `requirements.txt`, set the environment, run
`uvicorn main:app --host 0.0.0.0 --port $PORT`, and keep `DATABASE_URL` set so
multiple processes cannot double-send.

---

## API reference

All routes are under `/` unless noted. Auth is a signed session cookie when
`APP_EMAIL`/`APP_PASSWORD` are set.

| Group | Endpoints |
|---|---|
| Auth | `GET /api/auth/me`, `POST /api/auth/login`, `POST /api/auth/logout` |
| Health | `GET /api/health`, `GET /api/preflight`, `GET /api/deliverability` |
| Contacts | `GET/POST /api/contacts`, `GET/PUT/DELETE /api/contacts/{email}`, `POST /api/contacts/import` |
| Documents | `GET/POST /api/documents`, `DELETE /api/documents/{id}` |
| Companies | `GET/POST /companies`, `DELETE /companies/{name}` (and `/api/companies` aliases) |
| Sending | `POST /api/send`, `POST /api/verify`, `POST /api/preview` |
| Pitching | `POST /pitch/generate`, `POST /pitch/send` (and `/api/pitch/*` aliases) |
| Senders | `GET/POST /api/senders`, `GET/PUT/DELETE /api/senders/{id}`, `POST …/test`, `POST …/imap-test`, `GET …/deliverability` |
| Brands | `GET/POST /api/brands`, `PUT/DELETE /api/brands/{id}` |
| Templates | `GET/POST /api/templates`, `PUT/DELETE /api/templates/{id}` |
| Campaigns | `GET/POST /api/campaigns`, `GET/PUT/DELETE /api/campaigns/{id}`, `POST …/start`, `…/pause`, `…/requeue`, `…/sync`, `GET …/recipients`, `POST …/recipients/{rid}/status` |
| Sheets | `POST /api/sheets/preview` |
| Queue | `GET/POST /api/queue/tick`, `POST /api/queue/wake` |
| Settings | `GET/PUT /api/settings/serverless`, `PUT /api/outreach/limits` |
| Replies | `GET/POST /api/replies/tick`, `POST /api/replies/check`, `GET /api/replies/status`, `POST /api/replies/gmail-watch/renew` |
| Feedback | `POST /api/outreach/webhook` |

Webhook body:
`{ "email": "...", "status": "inboxed|spam_alert|bounced", "campaign_id": "..." }`
with the shared secret header.

---

## Operations runbook

### Stale and failed sends

A `failed` row may mean "sent but unconfirmed": it was claimed, no result arrived
within the 45-minute first window, and the 3-hour second window expired. Treat such
rows as uncertain before retrying. The requeue action only retries `failed` and
`bounced` rows and never touches `stale` rows, which may already be in the inbox.

### Rotating sender credentials

Sender passwords are encrypted with a key derived from `SENDER_CREDENTIAL_KEY`
(falling back to `SESSION_SECRET`). Two failure modes need opposite responses.

**Case A — you set a custom `SESSION_SECRET` and rotated it.** Ciphertext is still
private:

1. Set `SENDER_CREDENTIAL_KEY_LEGACY` to the previous custom secret and deploy.
   Only if this deployment also wrote rows before `SESSION_SECRET` existed should
   you comma-append the old built-in fallback, taken from your own deployment
   history — never from this README.
2. Re-save or **Test** each sender named in the startup warning. Each read decrypts
   with the legacy key and re-encrypts under the current key.
3. When the warning reports zero ids, unset `SENDER_CREDENTIAL_KEY_LEGACY`.
4. A sender that cannot be decrypted raises `CredentialDecryptError` naming its id
   and sends nothing. Re-enter its password.

**Case B — you never set `SESSION_SECRET`.** Every password written in that period
used a key that is public in this repository's history. Treat those passwords as
compromised:

1. Do **not** set `SENDER_CREDENTIAL_KEY_LEGACY`; unset it if present.
2. Rotate each sender's app password at the provider.
3. Save the new password on each sender — saving re-encrypts under the current key.
4. Do this before the next send.

If unsure, treat it as Case B. Rotating a password is always safe.

### Suppression list

Delete the row from the `suppressions` table in PostgreSQL, or the line from
`.local-data/suppressions.csv`.

### DNS checklist for a new sending domain

1. Send from a domain-based address, ideally a dedicated warmed subdomain.
2. SPF: `include:zoho.com` (or your regional variant) / `include:_spf.google.com`.
   The in-app SPF field renders `include:` entries only; add `ip4:`/`ip6:` terms
   manually at your DNS provider.
3. Enable DKIM signing in Zoho Mail Admin or Google Workspace and publish the
   record it provides.
4. DMARC: start with `p=none` while checking reports, then tighten.
5. Keep the `From` domain aligned with SPF/DKIM, send only to opted-in recipients,
   remove bounces, and ramp volume gradually.
6. Verify with Gmail's **Show original** or a mail-tester service.

SMTP credentials authenticate delivery; they cannot override a receiver's spam
policy or missing DNS authentication.

---

## Known limitations

- **Unverified with real mail.** The dev environment has no working mail
  credentials, so two paths are covered only by mocked tests: the per-recipient
  reply-inbox snapshot written on a live send, and real Gmail watch behavior for
  the `SPAM` label (watch registration and spam-filed replies). Confirm both once
  real SMTP and Gmail credentials are available.
- **No OAuth.** Authentication is SMTP/IMAP with app passwords only. Microsoft 365
  disabled basic SMTP auth for Exchange Online, so Outlook/M365 senders are not
  offered; existing rows stay editable but cannot authenticate. Google Workspace
  admins can also disable app passwords, in which case a Gmail sender needs the
  admin to allow an app-specific password.
- **IMAP requires provider support.** Zoho Free has no IMAP (see the upgrade paths
  above); some hosts disable it by default and require a manual toggle.
- **DNS records must be configured manually.** The app reports what to publish; it
  never writes DNS.
- **Dedup is email-string only.** No Gmail dot/plus folding, no person- or
  domain-level matching.
- **Single-process locks.** The per-sender IMAP lock and the in-process worker are
  local to a process. Run the worker, or one cron, from a single place.
- **File mode is development-only.** Outside development the app refuses to start
  the worker or accept a queue tick without `DATABASE_URL`.
- **One Vercel cron entry by default.** `vercel.json` ships a daily queue cron;
  reply checks run every 5 minutes from GitHub Actions (`reply-check.yml`), which
  needs the `CRON_SECRET` repo secret. Tighten the queue cron to match your plan.
- **Outlook/M365 and legacy Gmail variables.** `GMAIL_USER` / `GMAIL_APP_PASSWORD`
  work only when `SMTP_PROVIDER=gmail`.

---

## Push checklist

Before pushing:

```bash
python -m compileall -q backend
node --check frontend/app.js
node --check frontend/campaigns.js
ruff check backend --select F
pytest tests -q
```

Keep `.env`, `venv/`, `.local-data/`, and caches out of version control. Never
commit API keys or SMTP/app passwords.
