# OpenIncogni

OpenIncogni is a self-hosted, open-source web app for sending and tracking data-broker removal and opt-out requests — an alternative to paid services such as Incogni or DeleteMe that you run on your own hardware, with your own mailboxes and your own data.

It wraps the MIT-licensed [`f*ck_data_brokers`](https://github.com/gary23w/f-ck_data_brokers) engine (vendored under `openincogni/vendor/fuck_data_brokers/`) with:

- **Accounts and security** — registration, hashed passwords, server-side sessions, CSRF protection, login rate limiting and lockout, optional TOTP two-factor auth with recovery codes, an audit log and hardened response headers.
- **Multiple identities** — each person (or profile) gets an isolated engine folder, mailbox, request queue, schedules and statistics. Identity data is never shared, and every URL is checked against the signed-in user.
- **A full request workflow** — broker discovery from the bundled registry snapshot, deletion/opt-out letters, web-form sheets, follow-ups, reminders, complaints, reply triage and a "mark as sent by hand" path when you prefer your own mail client.
- **Schedules and retries** — per-identity cron-style schedules, a persistent job queue with backoff/retry, job history, run-now, cancel and deduplication.
- **Optional AI assistance** — off by default. Point it at any OpenAI-compatible endpoint to triage `unclear` replies, draft suggested answers and (if you explicitly enable it) auto-send follow-up answers. Every AI run is logged.
- **Statistics** — per-identity and aggregate dashboards with request states, letters over time, reply outcomes, overdue items, job health and completion rates.

The UI is server-rendered (Flask + Jinja2) with a self-contained stylesheet, a small progressive-enhancement script and inline SVG charts. There is no Node.js build chain and no CDN: everything is served from your own origin, which is also what the strict Content-Security-Policy (`style-src 'self'; script-src 'self'`) requires.

> **Not legal advice.** OpenIncogni helps you exercise privacy rights (GDPR, UK GDPR, CCPA/CPRA, Texas DPSA and others covered by the engine). It does not guarantee any particular outcome and is not a law firm. See [Legal and limitations](#legal-and-limitations).

---

## Quick start

Requirements: Python 3.11+ (developed on 3.14), `pip`, and a mailbox you can reach over SMTP and IMAP (an app password is usually required).

```bash
cd openIncogni
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt         # or: pip install -e ".[dev]" for tests

cp .env.example .env                    # optional; review the settings inside

python run.py                           # or: python -m openincogni
```

Open <http://127.0.0.1:5000>. The **first account you register becomes the administrator**; later accounts are regular users. To close registration after creating your account, set `OPENINCOGNI_ALLOW_REGISTRATION=false` in `.env` and restart.

Then:

1. Create an identity (**New identity**): label, colour, timezone and the person's profile (name, email, city, region, country, privacy-law region such as `texas`, `california`, `eu`, `uk`). The bundled broker snapshot (~2,000 brokers, no network call) is loaded into the identity's own folder.
2. Add that identity's mailbox under **Settings → Mailbox** (SMTP and IMAP). The mailbox address must match the identity's primary email.
3. Open the identity's **Brokers** page, filter, and write first letters or form sheets; or set a **Schedule** and let the daily routine prepare them. Scheduled sending still requires Automatic sending to be turned on (and new first letters still wait for the first-use warning on the Send page).
4. Review the **Send** queue (first send shows a warning about contacting brokers that may not hold your data yet), send, or mark items as sent yourself. Paste or sync replies on the **Replies** page and track everything under **Requests**.

### Production-ish deployment

```bash
pip install "gunicorn>=22"
export OPENINCOGNI_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
export OPENINCOGNI_DATA_DIR=/var/lib/openincogni
export OPENINCOGNI_ALLOW_REGISTRATION=false
gunicorn --workers 1 --threads 8 --bind 127.0.0.1:8000 wsgi:app
```

Put a TLS-terminating reverse proxy (Caddy, nginx, Traefik…) in front and set:

- `OPENINCOGNI_SECURE_COOKIES=true` so the session cookie carries `Secure` (and HSTS is sent on HTTPS requests).
- `OPENINCOGNI_TRUST_PROXY=true` **only** when the app is reachable exclusively through a proxy that overwrites `X-Forwarded-For` / `X-Forwarded-Proto`.
- `OPENINCOGNI_ALLOW_REGISTRATION=false`, optionally `OPENINCOGNI_DISABLE_WORKERS=true` if you run workers in a separate process.

Use **one** Gunicorn worker process (`--workers 1 --threads 8`): background workers and the identity locks live in-process, and the SQLite job queue plus the single scheduler thread assume a single app process. One worker with threads still serves requests concurrently, and each identity's engine work is serialised by its own lock.

### Docker

```bash
docker build -t openincogni .
docker run -p 5000:5000 -v openincogni_data:/data openincogni
```

The image runs Gunicorn (`--workers 1 --threads 8`) and stores its data in `/data`, so mount a volume there to persist the database, secret key and identity folders.

Or use Docker Compose:

```bash
docker compose up -d
```

Configuration is read from the environment; `python run.py` / `python -m openincogni` / `wsgi:app` also load a `.env` file from the project root (real environment variables win). See `.env.example` for every variable.

---

## What you get

| Area | Details |
| --- | --- |
| Dashboard | Aggregate and per-identity stats: states, weekly letters sent, reply buckets, overdue, completion and response rates, pending jobs and AI suggestions. |
| Identities | One isolated engine home per identity: `data/identities/<id>/state.json`, outbox pages, and a non-secret `mail.json`. Every route is scoped by `user_id`; cross-user access returns 404. The bundled registry (about 2,000 brokers plus platforms, telecom carriers, broker types and learned reply rules) is loaded offline into each identity. |
| Brokers | Searchable/filterable broker list from the bundled snapshot (people-search, marketing, risk, etc.), skip/restore, add a broker, fix contact details, write a letter, prepare a web-form sheet. A `refresh_registry` job can pull the live registry later. |
| Requests | Letters and forms, follow-ups, reminders and complaint drafts. Detail view with timeline, reply history, teach-a-rule and actions: mark sent, set aside, record broker reference, form actions (`noid`, `broken`, `details`, `retry`, `check`). |
| Send queue | Send through the identity's mailbox with rate limits, or mark-as-sent / set-aside per item. First-use warning is enforced. Optional AI draft for any queued email (first letter or follow-up). Canned email text is generated for letters, forms and follow-up answers; the AI can rewrite drafts (with safety checks). |
| Replies | Read replies from the mailbox (IMAP), paste a reply by hand, sync, and teach the engine new phrases (`teach`). Deterministic engine outcomes are always the source of truth. |
| Schedules | Cron-style schedules per identity with timezone, presets and custom expressions, options per job kind (`routine`, `prepare_letters`, `prepare_forms`, `chase`, `sync_inbox`, `send_queue`, `refresh_registry`), run-now, enable/disable, edit, delete. |
| Jobs | Persistent queue with statuses, attempts, errors, dedupe keys, exponential backoff, crash recovery, cancel/retry/run-now, and result details. |
| AI (optional) | OpenAI-compatible `/chat/completions` with configurable base URL, key, model, temperature, max tokens and custom instructions. Off by default, with a per-identity mode (`off`, `suggest`, `draft` or `auto`). Used to triage `unclear` replies and draft rewrites of queued emails; in `auto` mode confident, engine-validated results and valid drafts are applied automatically. Auto-send only applies to follow-up answers (never first letters) and requires an enabled AI config, `auto` mode and the identity's `auto_send` flag; every run is logged. Each user configures their own endpoint and API key in **Settings → AI**; the key is stored encrypted per user and is never shared. |
| Account | Display name, timezone, password change (revokes other sessions), TOTP 2FA with one-time recovery codes, active session list/revoke, JSON data export, account deletion with typed confirmation and password. Identity letter language is set per identity. |
| Admin | User list with admin/active toggles; your own audit trail is on the Account settings page. |

Each new identity gets a default `Daily routine` schedule (`0 9 * * *`) and a `Read replies` schedule (`0 */6 * * *`); edit or disable them as you like.

---

## Configuration reference

| Variable | Default | Purpose |
| --- | --- | --- |
| `OPENINCOGNI_DATA_DIR` | `./data` | SQLite DB, `secret.key`, and `identities/`. Created with `0700`. |
| `OPENINCOGNI_SECRET_KEY` | generated | Recommended 32+ random chars. Derives the encryption key for mailbox passwords, AI keys and TOTP secrets, signs the Flask session cookie and keys recovery-code hashes. If unset, a random key is generated once into `data/secret.key` (chmod 600). |
| `OPENINCOGNI_HOST` / `OPENINCOGNI_PORT` | `127.0.0.1` / `5000` | Bind address for `run.py` / `python -m openincogni`. |
| `OPENINCOGNI_ALLOW_REGISTRATION` | `true` | Set `false` after creating accounts. |
| `OPENINCOGNI_SECURE_COOKIES` | `false` | `Secure` cookies + HSTS on HTTPS. Enable behind TLS. |
| `OPENINCOGNI_TRUST_PROXY` | `false` | Honour `X-Forwarded-*` headers. Only behind a trusted proxy. |
| `OPENINCOGNI_DISABLE_WORKERS` | `false` | Do not start the in-process scheduler/job threads. |
| `OPENINCOGNI_WORKERS` | `2` | Job worker threads. |
| `OPENINCOGNI_SCHEDULER_INTERVAL` | `5` | Seconds between schedule ticks. |
| `OPENINCOGNI_JOB_POLL_INTERVAL` | `1` | Seconds between job queue polls when idle. |
| `OPENINCOGNI_JOB_MAX_BACKOFF` | `3600` | Upper bound (seconds) for retry backoff. |
| `OPENINCOGNI_SESSION_HOURS` | `24` | Server-side session lifetime ("remember me" extends the cookie to 14 days, still bounded by the server row). |
| `OPENINCOGNI_AI_TIMEOUT` | `45` | AI HTTP timeout in seconds. |
| `OPENINCOGNI_DEBUG` | `false` | Flask debug mode; never enable on a public server. |

---

## Data, backups and key management

```
data/
├── openincogni.db          # accounts, sessions, audit, jobs, schedules, encrypted secrets, reply logs
├── secret.key              # auto-generated only if OPENINCOGNI_SECRET_KEY is not set (chmod 600)
└── identities/
    └── <identity-id>/      # 0700
        ├── state.json      # engine state: profile, brokers, requests, ...
        ├── mail.json       # non-secret mailbox wiring (transport, host:port, user)
        ├── outbox/         # engine-generated HTML letters / form sheets
        └── ...
```

- **Back up `data/`** (and your `OPENINCOGNI_SECRET_KEY` if you set one yourself). Treat the whole directory as sensitive: identity state contains names, addresses, emails and your request history.
- Secrets at rest (mailbox passwords, AI API key, TOTP secrets, recovery codes) are encrypted with Fernet using a key derived from `OPENINCOGNI_SECRET_KEY` / `secret.key`. **Losing the key makes those secrets unreadable** — users must re-enter mailbox passwords, the AI key and re-enrol TOTP. Changing the key does not lose engine state or request history, only the encrypted secrets.
- Engine files are written with owner-only permissions where the OS supports it.
- The app has no telemetry and makes no outbound connections except: SMTP/IMAP to the mailbox you configure, the broker websites you ask it to check/submit (engine form checks), the registry refresh (only when you run that job), and the AI endpoint you configure (only when AI is enabled).

---

## Security model

- **Authentication:** passwords are hashed with scrypt via Werkzeug; minimum length and a common-password blocklist are enforced. Six failed logins within 15 minutes lock the account for 15 minutes (per-account and per-IP rate limits apply to login/registration/2FA). Sessions are random 256-bit tokens stored hashed in SQLite with expiry and revocation; the Flask cookie only holds the raw token and CSRF token. Login rotates the session id; password changes revoke other sessions.
- **2FA:** optional TOTP (RFC 6238, SHA-1, 6 digits, 30 s step, ±1 step skew). Enrolment requires confirming a code before it is enabled; eight one-time recovery codes are stored hashed and shown only once. Disabling 2FA requires the current password.
- **CSRF:** every state-changing request must carry a token tied to the session (form field `csrf_token` or `X-CSRF-Token`), checked before view code runs. Login/register forms are protected too. A missing/invalid token returns 400.
- **Authorization / no IDOR:** every identity route resolves the identity with `WHERE id = ? AND user_id = ?` and returns 404 for anyone else's id. Jobs, suggestions, schedules and AI runs are filtered by `user_id` in the query. Admin pages require `is_admin`.
- **Output & injection:** Jinja autoescaping is on; no user input is interpolated into SQL (parameters only); no `|safe` on user data. Broker keys and request references are validated against strict patterns; form-check URLs are restricted by the engine to broker-owned domains.
- **Headers / CSP:** `default-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'`, plus `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`, a minimal `Permissions-Policy`, `Cross-Origin-Opener-Policy: same-origin`, `Cache-Control: no-store` on dynamic pages, and HSTS on HTTPS. There are no inline styles or inline scripts in templates or static assets.
- **File handling:** uploads are not accepted; the only user-supplied content stored on disk is engine state and engine-rendered letters/forms inside a validated identity id. Request refs used in paths are regex-validated.
- **AI safety:** AI output is advisory. Drafts pass a cleaner that rejects identity documents, SSNs, offers of dates of birth/identity details, links and unresolved placeholders. AI classifications are only taught after the engine's rule validation and a re-read confirm the proposed kind. Auto-send is limited to follow-up answers, requires `auto` mode, per-identity `auto_send` (enabled with a password confirmation), a configured mailbox and remaining daily send limit; first letters are never auto-sent by the AI path and every automatic action is logged.
- **Audit log:** sign-ins, settings changes, identity changes, manual queue actions, reply triage, AI runs, job/schedule operations and admin changes are recorded with user, identity (when relevant), IP and time.

What OpenIncogni does **not** do: it is not hardened against a compromised host or a user with filesystem access to `data/`; there is no email verification/self-service password reset (run it for yourself, your household, or a small trusted group and use the admin page / recovery codes); there is no WAF or brute-force protection beyond the built-in limits; SQLite is single-host only. If you expose it to the internet, use HTTPS, close registration, keep dependencies patched and consider putting the login pages behind a VPN or an additional proxy-level auth layer.

---

## AI integration (optional)

1. Go to **Settings → AI**, enter an OpenAI-compatible base URL (for example `https://api.openai.com/v1`, a local llama.cpp/Ollama/LM Studio server, or OpenRouter), API key, model, temperature, max tokens and optional custom instructions.
2. **Test connection** calls `GET {base_url}/models` (falling back to a tiny chat completion if the endpoint does not implement `/models`). **Save** stores the key encrypted; it is never rendered back into the page.
3. With AI enabled:
   - Replies the deterministic engine classifies as `unclear` can be sent to the AI for a second opinion. Every classification becomes a suggestion; in `auto` mode a suggestion is applied immediately only when its confidence is at least 0.8, the kind is a known outcome, the phrase passes the engine's own "this is not a rule yet" check, and re-reading the reply yields the proposed kind. The engine still makes the final call.
   - You can ask for a suggested draft of any queued email (first letter or follow-up) from the Send page. In `draft` and `auto` modes, replies that need an answer are also drafted automatically and the validated draft replaces the queued text; in `suggest` mode you review it first. Validated drafts pass the safety filter and must keep the request reference in the subject.
   - Per-identity `ai_mode` controls how much is applied: `off` makes no AI calls for that identity, `suggest` only records suggestions, `draft` applies validated drafts but leaves classifications pending, and `auto` also applies confident validated classifications and drafts. With `auto` mode plus the identity's `auto_send` flag (a password confirmation is required to turn it on), validated follow-up answers are sent after the run. First letters are never auto-sent by this path, the daily send limit is respected, and every automatic action is logged.
4. Suggestion pages show the proposed kind, confidence, summary/rationale and draft; every model call is recorded in the AI run log under **Settings → AI** with its model, status, token counts, latency and error text.

Nothing is sent to an AI provider unless AI is enabled, the identity's AI mode is not `off`, and you trigger a triage/draft action or a job that does so. Prompts contain the reply text and the relevant request context (broker name, subject, reference) — do not enable AI if sending that to a third party is unacceptable to you.

---

## Schedules and jobs

- Job kinds: `routine` (refresh + prepare letters/forms/reminders + optional read of inbox + optional send when Automatic sending is on), `prepare_letters`, `prepare_forms`, `chase` (reminders and complaint notes), `sync_inbox`, `send_queue`, `refresh_registry`.
- `routine` options: `limit` (letters), `form_limit`, `refresh`, `read`, `send`. `prepare_letters` accepts `limit`, `match`, `everything`, `registered`, `kind`; `prepare_forms` accepts `limit`, `match`, `registered`, `kind`; `send_queue` accepts `limit`.
- Schedules use standard 5-field cron (`minute hour day-of-month month day-of-week`) evaluated in the schedule's timezone. Presets cover common cadences; any valid expression is accepted.
- A schedule does not queue a new firing while one of its previous jobs is still queued, running or waiting to retry.
- On failure, a job is retried with exponential backoff (`base * 2^(attempt-1)`, capped by `OPENINCOGNI_JOB_MAX_BACKOFF`) until `max_attempts` (per schedule) / the job's attempt limit is reached, then marked `failed`. Jobs interrupted by a restart are recovered to `retrying` (or `failed` if their attempt limit was already reached).
- Schedule retry settings are validated: attempts 1–10 (default 3) and backoff 30–86400 seconds (default 300).

---

## Development and tests

```bash
pip install -e ".[dev]"     # or: pip install -r requirements.txt
python3 -m unittest discover -s tests -v
```

The test suite uses Flask's test client with a temporary data directory, isolated `data/` per test, and fake AI/IMAP/SMTP servers where needed; no network access is required. The vendored engine's own tests can be run from `openincogni/vendor` (or the upstream repository) with `python3 -m unittest` as described in its README.

Project layout:

```
openincogni/
  web.py            app factory, filters, error pages, security headers
  auth.py           registration, login, 2FA, sessions, CSRF hooks
  security.py       hashing, SecretBox, TOTP, rate limiter, URL safety
  db.py             SQLite helpers
  schema.sql        tables
  services.py       identity + engine orchestration (all engine calls go through engine transactions)
  engine_ctx.py     per-identity engine home override, locking, reply capture
  jobs.py           job queue, schedules, worker/scheduler threads, job execution
  triage.py         AI reply triage, teaching, drafts
  ai.py             OpenAI-compatible client, prompt templates, draft cleaner
  mailbox.py        mailbox validation, provider defaults, mail.json writer
  stats.py          aggregates and weekly buckets
  cron.py           cron parsing + timezone helpers
  audit.py          audit log
  views/            main, automation, settings blueprints
  vendor/fuck_data_brokers/   vendored MIT engine
templates/          Jinja2 templates (server-rendered)
static/             style.css, app.js, favicon.svg
tests/              unittest suite
```

---

## Legal and limitations

- OpenIncogni is a tool, not a lawyer. Sending a request does not compel a broker to act, and a broker's claim of deletion is not proof. Deadlines, rights and complaint routes depend on your jurisdiction and change over time; verify anything important before relying on it.
- The bundled broker registry is a point-in-time snapshot; coverage varies by region and by who is collecting data. Custom brokers you add are your responsibility.
- Automated sending may violate a broker's terms or, if misused, anti-spam law. Send only your own legitimate privacy requests, respect rate limits, and use the manual workflow when in doubt.
- AI-generated text can be wrong or inappropriate. Review suggestions before sending; keep auto-send off unless you understand the risk.
- Never use this to send requests on behalf of someone else without their authorization.
- The software is provided "as is", without warranty of any kind. See the license.

---

## Attribution and license

The data-broker discovery, letter/form generation, reply classification and state management engine is **`f*ck_data_brokers`** by gary23w and contributors, licensed under the MIT License. A copy is vendored under `openincogni/vendor/fuck_data_brokers/` with its original `LICENSE` file intact. See that file for the full license text.

OpenIncogni itself is released under the MIT License — see `LICENSE`.
