# Flask AI Hub

A Flask application with registered accounts, shared server-managed provider keys, and private user-managed API providers.

## Local development

```powershell
python -m venv .venv
& .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

Generate a master key for encrypting BYOK credentials:

```powershell
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Set the generated value as `CREDENTIAL_MASTER_KEY` and set `SECRET_KEY` in `.env`, then run:

```powershell
python app.py
```

Register at `http://127.0.0.1:5000/register`.

Local development persists accounts and application data in `instance/ai_hub.db` by default. `DATABASE_URL=sqlite:///ai_hub.db` is a file-backed SQLite database, not an in-memory database. For production, configure PostgreSQL as described below.

## Shared models for all accounts

Add your provider API keys to the deployment environment or local `.env`, never to source code:

| Environment variable | Service | Default base URL |
|---|---|---|
| `GROQ_API_KEY` | Groq | `https://api.groq.com/openai/v1` |
| `OPENROUTER_API_KEY` | OpenRouter | `https://openrouter.ai/api/v1` |
| `GEMINI_API_KEY` | Gemini OpenAI-compatible API | `https://generativelanguage.googleapis.com/v1beta/openai/` |
| `ANTHROPIC_API_KEY` | Anthropic | `https://api.anthropic.com/v1` |

Model lists are discovered from each configured provider. Set each matching `*_BILLING_STATUS` to `free`, `paid`, or `unknown`. The default is `unknown`; only models explicitly classified free (or OpenRouter entries reporting zero prompt and completion prices) are eligible for automatic free routing. "Free" means subject to the upstream provider's quotas and terms, not unlimited usage.

App-provided shared models classified `paid` or `unknown` are restricted to the account named by `APP_OWNER_EMAIL`. Set it to the exact owner login email in the deployment environment; if unset, those models are blocked for everyone. Other users are redirected to a placeholder page that does not collect payment. Users may still configure their own paid providers and use them with the existing billing confirmation.

`SHARED_DAILY_REQUEST_LIMIT` and `SHARED_GLOBAL_DAILY_REQUEST_LIMIT` cap successful shared-provider requests per account and across the site. Shared request, token, error, and estimated-cost usage is stored separately from users' private provider usage. Actual upstream free-tier quotas still apply and are shared among all site accounts.
The Chat page reports the account and site-wide remaining request caps over a rolling 24-hour window and displays provider-reported token usage. Upstream providers do not expose a common remaining-token quota, so the app cannot promise a remaining-token count.
`RATELIMIT_STORAGE_URI=memory://` is for local development; use a Redis-backed storage URI when running multiple production workers so request throttling is shared across instances.

When shared free quota/rate limits are reached, the router reports that and offers an explicitly selected personal provider if the user has configured one. It never silently switches to paid or unknown-priced models. User-owned paid or unknown-priced models require confirmation at use; app-provided shared paid or unknown-priced models are owner-only.

## Current Best and Council

The Chat workspace has a **Current Best** option. Choose its candidate models and use **Check selected models** to send a short real request to each candidate. Checks are scoped to the signed-in account in that browser, expire after seven days, and record response time and whether the model answered. Current Best tries recently successful candidates in speed order, then unchecked candidates, and lastly candidates with recent failed checks; it only moves on after an availability or rate-limit failure. User-owned paid or unknown-priced candidates require confirmation before each check or chat request; app-provided shared paid or unknown-priced models are hidden from accounts other than the owner. A check or completion may consume provider quota or incur charges.

The **Council** is an adaptive peer debate with no external judge. (1) Every participant answers independently, in parallel, ending with a `KEY:` line that summarises its own claims. (2) Each participant sees its own answer plus the peers' KEY summaries, names the most important gap and revises, ending with `KEY:` and `AGREE: yes/no`; this round is skipped when the independent answers already clearly agree. (3) The participant whose position is closest to everyone else's (the medoid) writes one synthesis. (4) The other participants reply `ENDORSE` or `OBJECT: reason`; this round is skipped when every peer agreed after review. Later rounds see model-written summaries instead of truncated transcripts, so prompts stay small and complete: a Council makes between N+1 and 3N requests for N participants (the old fixed design made 6N). Per-round output limits are 260/240/380/32 tokens. Participants are chosen from a searchable list of text-chat models with a per-model **Test** action; only models with a recent successful response can participate, successful checks are trusted for seven days, and a failed model is cooled down using the provider's `Retry-After` (default 60 seconds). If a participant fails, the Council pauses and keeps every completed turn; you can continue without it or replace it, and only missing turns are requested. Chat requests send recent turns within a fixed budget plus a condensed digest of older turns and only the newest image, so long conversations do not grow request size.

Council and Current Best requests use the regular chat API, so provider-specific usage/error accounting and shared request caps continue to apply. Current Best speed-check history is stored in browser local storage, not sent to the server.

Providers report remaining quota with every reply (`x-ratelimit-*`, `anthropic-ratelimit-*`, `X-RateLimit-*`) and explain refusals in the error body; the router keeps the latest per-model snapshot (in Redis when available) and shows it under **Provider quota** (`GET /api/limits`). Before a request it waits out a known limit that resets within `RATE_LIMIT_MAX_WAIT_SECONDS` (default 20), refuses early (without spending a request) when the wait is longer, and after a short 429 waits and retries once. Current Best and Council skip resting models, and the Council retries a participant whose limit clears within about a minute instead of pausing. "Thinking" models (Gemini 2.5, gpt-oss) get a low reasoning effort for short replies, and an empty reply caused by the budget being spent on reasoning is retried once with more room. Provider errors now carry the provider's own reason (secrets and organization ids removed). Provider requests use a 10 s connect timeout (`CUSTOM_PROVIDER_HTTP_TIMEOUT`) and a separate read timeout (`PROVIDER_READ_TIMEOUT`, default 120 s), because a non-streamed completion sends nothing until it is finished.

Chat replies stream token by token (`POST /api/chat/stream`, newline-delimited JSON); if a provider drops mid-reply the partial text is kept. Conversations are saved in the browser's IndexedDB per account: use **History** to reopen one and **New chat** to start fresh. Nothing is uploaded, so clearing site data or switching devices starts empty. The model picker lists every available model grouped by provider, and Current Best defaults to fast free Groq/Gemini models when nothing is chosen.

## Image and video generation

The Chat page includes image and video modes. Generated images are added to the conversation at a readable size and the app returns to Chat when generation completes; click an image to open its full-size version. In-page chat history is sent to whichever text model is selected, so it remains available when switching models. Image attachments are translated to the selected OpenAI-compatible, Anthropic, or Gemini protocol; the model must support image input to inspect the image itself. Conversation history currently lasts for the open page and is not saved to the server. Videos remain available in the media view. Supported media adapters and official model references:

| Provider | Model | Shared environment keys | Model documentation |
|---|---|---|---|
| Cloudflare Workers AI | `@cf/black-forest-labs/flux-1-schnell` | `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID` | [FLUX.1 Schnell](https://developers.cloudflare.com/workers-ai/models/flux-1-schnell/) |
| Google Gemini | `gemini-2.5-flash-image` | `GEMINI_API_KEY` | [Gemini image generation](https://ai.google.dev/gemini-api/docs/image-generation) |
| Google Gemini | `gemini-omni-1.2-flash` | `GEMINI_API_KEY` | [Gemini video generation](https://ai.google.dev/gemini-api/docs/video) |
| BigModel / Zhipu AI | `cogvideox-flash` | `BIGMODEL_API_KEY` | [CogVideoX-Flash](https://docs.bigmodel.cn/cn/guide/models/free/cogvideox-flash) |

Set shared keys in the server environment or local `.env`, not in frontend code. Shared media requests consume the same rolling request limits as shared chat. The application defaults Gemini image/video billing to `paid`, Cloudflare billing to `unknown`, and CogVideoX-Flash to `free` based on its provider listing. Set the corresponding media `*_BILLING_STATUS` values only when the provider account's actual terms support them.

Users may add multiple private media keys on **My Providers**. Keys and Cloudflare account IDs are encrypted with `CREDENTIAL_MASTER_KEY`; the full value is not returned after saving. Each private media key has a user-selected billing classification. `free` is a user assertion, not an automated provider check. Paid or unknown models require confirmation every generation. Personal media usage is tracked separately from shared usage; media APIs generally do not report standardized token or cost totals.

“Agnes” is not a verified API provider name; this implementation uses the documented Gemini model IDs above. BytePlus Seedance is not enabled because its endpoint contract has not been verified. Unsupported providers are not silently treated as OpenAI-compatible. Media model benchmarking is not currently included.

## Private user providers

An account can also open **My Providers** and add its own OpenAI-compatible, Anthropic-compatible, or Gemini-compatible endpoint. Credentials are encrypted at rest using `CREDENTIAL_MASTER_KEY` and provider database queries are scoped to that account. API keys are never returned by the provider API.

## Account verification and recovery

Email verification is optional. Set `REQUIRE_EMAIL_VERIFICATION=true` to require it for new accounts; that requires working email delivery. Verification and password-reset links can use SMTP with STARTTLS or Resend's HTTPS API:

- `PUBLIC_BASE_URL` — the app's public origin; use the HTTPS deployment URL in production
- `MAIL_SERVER`, `MAIL_PORT`, `MAIL_USE_TLS` — SMTP server settings (STARTTLS on port 587 by default)
- `MAIL_USERNAME`, `MAIL_PASSWORD` — SMTP credentials; use an app password when your mail provider requires one
- `MAIL_DEFAULT_SENDER` — verified sender address (defaults to `MAIL_USERNAME`)
- `RESEND_API_KEY` — optional Resend API key. When set, email is sent over HTTPS, which works on hosts that block SMTP ports.
- `PASSWORD_RESET_TOKEN_TTL_MINUTES` — link lifetime (30 minutes by default)
- `EMAIL_VERIFICATION_TOKEN_TTL_MINUTES` — verification link lifetime (24 hours by default)

When verification is enabled, verification and reset tokens are stored as hashes, expire, and can only be used once. Email verification links require a user-confirmed POST, so link scanners do not activate accounts just by opening the URL. Password changes invalidate existing login sessions. Registration, login, reset, and resend endpoints have rate limits. Legacy accounts are treated as verified when the verification column is added.

## Deployment (Render + Neon)

The root `render.yaml` configures a free Render Docker web service in Singapore. It also creates a free Render Key Value (Redis) instance in the same region and wires its internal URL into `RATELIMIT_STORAGE_URI` automatically. During Blueprint setup supply the Neon PostgreSQL connection string as `DATABASE_URL` (keep the SQLAlchemy-compatible form Neon provides) and a URL-safe Fernet key as `CREDENTIAL_MASTER_KEY` (`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`); store that key in a password manager, because saved provider credentials cannot be decrypted without it. Email verification is off for this free deployment, so users can register and log in without an email provider; password reset is unavailable until one is configured. The app initializes its schema on startup, suitable for this single-instance hobby deployment.

Provider keys are **not** read from your local `.env` in production (it is gitignored and never deployed). Add them in the Render dashboard under Environment, each with its billing label, or no shared models appear: `GROQ_API_KEY` + `GROQ_BILLING_STATUS=free`, `GEMINI_API_KEY` + `GEMINI_BILLING_STATUS=free`, and optionally `OPENROUTER_API_KEY`, `CLOUDFLARE_API_TOKEN` + `CLOUDFLARE_ACCOUNT_ID`, `BIGMODEL_API_KEY` + `BIGMODEL_BILLING_STATUS=free`. Models labelled `unknown` or `paid` are hidden from everyone except `APP_OWNER_EMAIL`.

Free hosting has availability and quota limits. Render sleeps the web service after 15 minutes without inbound traffic; the next request can take about a minute to start. Neon Free includes 1 GB storage and 100 compute hours per month, then scales to zero after inactivity. Render Key Value Free includes 25 MB with no persistence, which is enough for rate-limit counters and the shared model-list cache (`SHARED_MODEL_CATALOG_TTL`, default 30 minutes), so a restart or second instance does not re-query every provider. Gunicorn runs one worker with `GUNICORN_THREADS` (default 16) threads, since requests mostly wait on providers and each streamed reply holds a thread. Free databases do not include managed backups, so export important data regularly. These services are suitable for a hobby deployment, not a production availability guarantee. Use the Render-provided `onrender.com` URL; a custom domain requires owning a domain. Since email verification is off, users can register with an address they do not control; this configuration does not grant verified-email owner privileges.

### Automatic database backups

`.github/workflows/backup-neon.yml` creates an encrypted PostgreSQL backup every Sunday at 03:00 Dhaka time, and can also be started manually from GitHub Actions. It stores the custom-format database dump and the matching `CREDENTIAL_MASTER_KEY` together in an AES-256 encrypted GitHub Actions artifact. Artifacts are retained for 90 days; download older backups to encrypted storage if you need to keep them longer. Excel is not used as the backup format because it cannot restore the database schema or encrypted provider credentials.

Before the first run, add these GitHub Actions repository secrets under **Settings → Secrets and variables → Actions**:

- `NEON_DATABASE_URL` — the Neon PostgreSQL connection string, including its SSL options
- `CREDENTIAL_MASTER_KEY` — the same key configured on Render; a database-only restore cannot decrypt saved provider credentials without it
- `BACKUP_ENCRYPTION_PASSPHRASE` — a strong unique passphrase; keep a copy in a password manager separate from GitHub

Download an artifact and decrypt it with GPG using `BACKUP_ENCRYPTION_PASSPHRASE`; then extract `backup.tar.gz` to get `database.dump` and `credential-master-key.txt`. Restore the dump into a separate Neon database first with `pg_restore --no-owner --no-privileges --dbname="$DATABASE_URL" database.dump`, then point the app at that database and restore the matching master key in Render. Do not restore over the live database unless you intend to replace its contents. GitHub may delay scheduled runs, and disables scheduled workflows in public repositories after 60 days without repository activity; check the Actions page periodically and re-enable the workflow if needed.

## Supported custom protocols

- OpenAI-compatible
- Anthropic-compatible
- Google Gemini-compatible

Arbitrary custom HTTP/REST endpoints are not automatically treated as compatible; `providers/adapters.py` is the extension point for a separately implemented protocol or explicit mappings.
