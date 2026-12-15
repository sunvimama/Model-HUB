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

The Chat workspace has a **Current Best** option. Choose its candidate models and use **Check selected models** to send a short real request to each candidate. Checks are scoped to the signed-in account in that browser, expire after seven days, and record response time and whether the model answered. Current Best tries recently successful candidates in speed order, then unchecked candidates, and lastly candidates with recent failed checks; it only moves on after an availability or rate-limit failure. User-owned paid or unknown-priced candidates require confirmation before each check or chat request; app-provided shared paid or unknown-priced models redirect non-owners to the payment placeholder. A check or completion may consume provider quota or incur charges.

The **Council** runs six sequential peer rounds: independent answers, cross-examination, rebuttals, final positions, combined-answer proposals, and a peer vote. Each participant makes one request per round (six completion requests per participant; eight participants use up to 48). Each model proposes a synthesis incorporating the strongest points from the discussion; participants then vote for the strongest proposal. The highest-voted synthesis is shown as the answer card and repeated as the final message in the group-chat timeline. Ties are disclosed and the first proposal is shown provisionally; no external judge decides the result. Round responses appear in a messenger-style group timeline, and per-round output limits (16–160 tokens) keep Council turns concise. The searchable checkbox dropdown (up to eight participants; no modifier key required) lists text-chat models and provides a per-model **Test** action; a successful test automatically selects the model, while only models with a recent successful response in the same browser can participate. Each test sends one real provider request and may consume quota or incur charges. Successful responses remain trusted for seven days. Only a model that fails is cooled down: the provider's `Retry-After` value is honored when present, otherwise the retry delay is 60 seconds; other models' successful checks are preserved. Built-in and private models can be mixed. User-owned paid or unknown-priced models require confirmation; non-owners of the app are redirected to the payment placeholder before testing or joining with shared paid or unknown-priced models. If a participant fails, the Council pauses and preserves every completed answer. You can continue without that participant or replace it and continue; only the replacement's missing turns are requested, and other completed turns are not repeated. Provider model discovery is cached server-side for five minutes and is not fetched for every Council completion. The app-wide shared request limit prevents futile replacement when exhausted.

Council and Current Best requests use the regular chat API, so provider-specific usage/error accounting and shared request caps continue to apply. Current Best speed-check history is stored in browser local storage, not sent to the server.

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

## Docker VPS production deployment

The included Docker Compose stack runs Gunicorn, PostgreSQL, Redis-backed rate limiting, and Caddy for automatic HTTPS. Deploy on a Linux VPS with Docker Compose v2. Point the domain's DNS A/AAAA records at the VPS and allow inbound TCP 80/443 (and UDP 443 for HTTP/3). Do not expose the app or database ports publicly.

On the VPS, copy `.env.production.example` to `.env.production`, set restrictive file permissions, and replace every placeholder:

```sh
cp .env.production.example .env.production
chmod 600 .env.production
python -c 'import secrets; print(secrets.token_urlsafe(48))'
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
openssl rand -hex 32
```

Use those outputs for `SECRET_KEY`, `CREDENTIAL_MASTER_KEY`, and the 64-hex-character PostgreSQL/Redis passwords. Set `DOMAIN`, `APP_OWNER_EMAIL`, and only the shared provider keys you intend to offer. Keep the environment file and generated credentials off source control. The app refuses production startup with weak/missing secrets, SQLite, non-HTTPS public URLs, missing email delivery when email verification is enabled, or in-memory rate-limit storage.

Start and inspect the stack:

```sh
docker compose --env-file .env.production config --quiet
docker compose --env-file .env.production up -d --build
docker compose --env-file .env.production ps
docker compose --env-file .env.production logs -f web proxy
```

The app's `/health/live` endpoint checks process liveness; `/health/ready` and `/health` also verify database connectivity. Compose uses the ready endpoint for container health. Gunicorn logs go to container stdout/stderr. Configure an external uptime monitor for `https://DOMAIN/health/ready` and alert on unhealthy containers, SMTP delivery failures, and provider error/rate-limit metrics.

Back up PostgreSQL regularly and test restores. The helper creates a mode-600 custom-format dump:

```sh
sh scripts/backup-postgres.sh .env.production ./backups
```

Schedule it with the VPS's cron/systemd timer, copy backups off the VPS to encrypted storage, and retain a tested copy of `CREDENTIAL_MASTER_KEY` separately; database backups alone cannot decrypt saved user credentials. Restore with `docker compose --env-file .env.production exec -T db sh -c 'pg_restore --clean --if-exists --username="$POSTGRES_USER" --dbname="$POSTGRES_DB"' < backup.dump`. Backups contain account/provider metadata and must be protected as sensitive data.

The app image initializes the schema before Gunicorn starts unless `INIT_SCHEMA=false`; `WEB_CONCURRENCY` controls the worker count (default `2`). The web process listens on `PORT` when set (default `8000`), so managed container platforms can provide their required port. Take a database backup before upgrades that change models, and roll out schema-changing versions with a single app deployment at a time. This Compose setup is a single-VPS baseline, not a substitute for managed database backups, external secret management, or a full incident-response/penetration review. Verify DNS, email delivery, backup restoration, and provider connections in a staging deployment before opening registration publicly.

## Free managed hosting

The root `render.yaml` configures a free Render Docker web service in Singapore. It also creates a free Render Key Value (Redis) instance in the same region and wires its internal URL into `RATELIMIT_STORAGE_URI` automatically. During Blueprint setup supply the Neon PostgreSQL connection string as `DATABASE_URL` (keep the SQLAlchemy-compatible form Neon provides) and a URL-safe Fernet key as `CREDENTIAL_MASTER_KEY` (`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`); store that key in a password manager, because saved provider credentials cannot be decrypted without it. Email verification is off for this free deployment, so users can register and log in without an email provider; password reset is unavailable until one is configured. The app initializes its schema on startup, suitable for this single-instance hobby deployment.

Free hosting has availability and quota limits. Render sleeps the web service after 15 minutes without inbound traffic; the next request can take about a minute to start. Neon Free includes 1 GB storage and 100 compute hours per month, then scales to zero after inactivity. Render Key Value Free includes 25 MB with no persistence, which is enough for rate-limit counters. Free databases do not include managed backups, so export important data regularly. These services are suitable for a hobby deployment, not a production availability guarantee. Use the Render-provided `onrender.com` URL; a custom domain requires owning a domain. Since email verification is off, users can register with an address they do not control; this configuration does not grant verified-email owner privileges.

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
