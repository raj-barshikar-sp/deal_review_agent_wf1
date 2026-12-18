# Deal Review Agent (workflow 1)

A small FastAPI service that supports SailPoint deal review. It does two jobs:

1. **Purchase acknowledgement** (`POST /purchase-acknowledge`). It reads a "Purchase Acknowledgement" email, creates an issue in the Jira *Deal Review Tracker*, and copies the quote's PDFs from Salesforce (purchase order, fully executed quote, transaction approval form, master agreement) to SharePoint.
2. **Quote lines** (`POST /quote-lines-drs`). It fetches a quote's lines from Salesforce, takes a time-stamped screenshot of the Salesforce *Quote Lines* report, and writes both into the Deal Review Sheet in SharePoint.

**No company data is stored on the server.** PDFs and screenshots live in memory for the length of one request and are then gone; SharePoint is the only place they end up. There is no file download route. See [What is written to disk](#what-is-written-to-disk).

A single-page front end is served at `/` (quote lines). Purchase acknowledgement emails are not typed in any more: a separate poller, `python -m app.poller`, reads the shared mailbox and POSTs each matching email to `/purchase-acknowledge`. See [Shared mailbox](#shared-mailbox).

## Project layout

```
.
├── app/                         Application package
│   ├── main.py                  App factory, same-origin guard, uvicorn entry point
│   ├── poller.py                Shared-mailbox poller entry point (python -m app.poller)
│   ├── config.py                Paths (.env, certs) and server settings
│   ├── schemas.py               Pydantic request/response models
│   ├── routes/                  HTTP layer only: parse, call a service, map errors to HTTP
│   │   ├── pages.py             GET /
│   │   ├── purchase.py          POST /purchase-acknowledge(ment)
│   │   └── quote_lines.py       POST /quote-lines-drs
│   ├── services/                Business logic that is not tied to one external system
│   │   ├── purchase.py          Parse the email subject/body into a task
│   │   └── mailbox.py           Classify mailbox mail by subject, POST matches to /purchase-acknowledge
│   ├── integrations/
│   │   ├── jira/                errors, settings, client (Jira Cloud REST), tasks (create issue), lookup (find by Quote Number)
│   │   ├── mailbox/             Shared mailbox over Microsoft Graph: app-only token, read inbox since a time
│   │   └── salesforce/
│   │       ├── constants.py     Document kinds, API version, token skew
│   │       ├── soql.py          SOQL builders and quote-ID validation
│   │       ├── http.py          Raw HTTP and form posts (no auth)
│   │       ├── auth.py          Client-credentials token cache
│   │       ├── client.py        Authenticated SOQL queries and file downloads
│   │       ├── documents.py     Classify and choose PDFs, and name them
│   │       ├── retrieval.py     retrieve_documents(): the full PDF workflow, returns the PDFs as bytes
│   │       ├── quote_lines.py   fetch_quote_lines()
│   │       └── screenshot/      JWT web login, headless Chrome, report capture, time stamp
│   ├── core/                    Shared helpers: .env reading/writing, TLS context, HTTP with retries (http.py)
│   └── static/index.html        Front end
├── scripts/                     Manual tools (need real credentials in .env)
│   ├── fetch_quote_lines.py
│   └── screenshot_smoke.py
├── tests/                       Offline unit tests (pytest)
├── docs/                        Access guide, Salesforce setup, ITAI-1270 plan (docs/plan/)
├── salesforce_metadata/         SFDX project: custom objects, report, permission sets, ECA configs
├── certs/                       Public JWT certificate (the private key is git-ignored)
├── Dockerfile
├── requirements.txt             Runtime dependencies
└── requirements-dev.txt         Runtime plus pytest
```

Dependencies point one way: `routes` -> `services` / `integrations` -> `core` / `config`. Integrations never import from `routes`.

## Quick start

Requires Python 3.12+. For screenshots you also need Chrome and chromedriver.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt certifi
cp .env.example .env   # or create .env by hand, see Configuration
python -m app.main     # http://127.0.0.1:8000
```

`uvicorn app.main:app --reload` also works for development.

### Tests

```bash
pytest
```

The tests are offline and need no credentials.

### Manual scripts

Run these from the repo root. They call real Salesforce.

```bash
python -m scripts.fetch_quote_lines Q-127182
SCREENSHOT_TEST_QUOTE=Q-127182 python -m scripts.screenshot_smoke
```

### Shared mailbox

The poller runs next to the server, not inside it, and calls the server's existing `/purchase-acknowledge`.

```bash
PORT=3000 python -m app.main     # the server
python -m app.poller             # the mailbox reader, in a second terminal
python -m app.poller --once      # a single pass (cron / scheduler)
```

**What it does.** Every `MAILBOX_POLL_SECONDS` (default 60) it reads the mailbox's Inbox for mail received since its last pass, oldest first. A message is a purchase acknowledgement when its subject (trimmed) **ends with** ` - Purchase Acknowledgement for SailPoint Offerings`, has a non-empty account name before that, and does not start with `RE:`, `FW:` or `FWD:`. That is the same rule the handler enforces. Only those messages are POSTed, as `{"subject", "body"}` with the body as plain text. Everything else is ignored. The sender is not checked, and the match is case-sensitive.

**No duplicates.** The handler creates a new Jira issue on every call, so the poller guards twice:

1. **Jira check (the authority).** Before sending, it takes the one quote number in the body and asks Jira whether an issue in the Deal Review Tracker already has that Quote Number (done issues count). If one does, the email is skipped and logged. If Jira cannot be asked, the poller waits and tries again on the next poll. It never sends without having checked. Emails with no quote number, or several, skip the check and go to the handler, which rejects them.
2. **`mailbox_state.json` (git-ignored).** It records what was sent, so the same message is not even looked up twice, and it holds the watermark between polls.

With no saved state the first pass starts at "now", so the existing inbox backlog is not turned into tasks. Set `MAILBOX_LOOKBACK_MINUTES` to start that far back instead. That is for a Cloud Run job, which has no saved state between runs and relies on the Jira check. The lookback must be longer than the schedule interval plus the overlap you want: every 5 minutes with a 3-minute overlap is `8`. Delete the file to start over.

**Outcomes.** 2xx: sent. Quote already in Jira: skipped. 4xx other than 401 and 403 (for example 422, no or several quote numbers): logged as an error and not retried. 429, 5xx or the server being down: retried on the next polls, up to 3 attempts. 401 and 403 (the server refused our credentials) and a failed Jira check: the poller waits and tries again, with no attempt limit, because neither is the email's fault. No answer within 5 minutes: not retried, because the task may already exist. Everything goes to the audit log (`audit-logs.txt` and stdout) with the subject and status, never the body.

**Calling a private Cloud Run service.** When `PURCHASE_ACK_URL` is `https://`, the poller asks the Google metadata server for an identity token for that address and sends it as a bearer token. This works wherever Google credentials are available, such as a Cloud Run job, and the job's service account needs `roles/run.invoker` on the web service. Off Google Cloud there is no token and the call goes without one.

### Running the poller as a Cloud Run job

Same image as the web service, started with `python -m app.poller --once` on a schedule (Cloud Scheduler, every 5 minutes), parallelism 1, a task timeout shorter than the interval so runs cannot overlap. Settings on the job: the `MAILBOX_*` values (the client secret from Secret Manager), `PURCHASE_ACK_URL` set to the service's `https` address plus `/purchase-acknowledge`, the `JIRA_*` settings (the Jira check needs them), `MAILBOX_LOOKBACK_MINUTES=8` (5-minute schedule plus a 3-minute overlap) and `MAILBOX_STATE_FILE=/tmp/mailbox_state.json` (the app folder may be read-only). A failed run loses mail once two successful runs are further apart than the lookback, so alert on `[ERROR]` in the job's log. Stop any other poller on the same mailbox first.

**Entra setup.** An app registration with the `Mail.Read` **application** permission, admin-consented, ideally limited to this one mailbox with an Application Access Policy. Set the `MAILBOX_*` values below. The reader uses the client-credentials flow, so no user signs in.

### Docker

```bash
docker build -t deal-review-agent .
docker run -p 8080:8080 --env-file .env deal-review-agent
```

The image installs Chromium and chromedriver and starts `python -m app.main` on `$PORT` (8080).

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/` | Front end |
| POST | `/purchase-acknowledge` (alias `/purchase-acknowledgement`) | Body `{"subject", "body"}`. The subject must end with ` - Purchase Acknowledgement for SailPoint Offerings`. The body must contain exactly one quote number like `Q-127182`. |
| POST | `/quote-lines-drs` | Body `{"quote_number": "Q-127182"}`. Returns the lines plus the screenshot inline as base64 PNG. |

Interactive docs are at `/docs`. For the deployed Cloud Run service and curl examples, see [docs/access.md](docs/access.md).

## Configuration

Settings come from the process environment, or from a git-ignored `.env` in the repo root. Real environment variables win.

**Server**

| Variable | Default | Notes |
| --- | --- | --- |
| `PORT` | `8000` | |
| `HOST` | `127.0.0.1` | The Docker image sets `0.0.0.0` |
| `LOG_LEVEL` | `INFO` | `DEBUG` also logs SOQL and file titles |
| `RATE_LIMIT_PURCHASE`, `RATE_LIMIT_QUOTE_LINES` | `30`, `6` | Requests per minute per route, `0` disables |
| `HTTP_RETRY_ATTEMPTS` | `3` | Total tries per outbound call (Salesforce, Jira, SharePoint, Graph), `1` turns retries off |
| `HTTP_RETRY_BUDGET_SECONDS` | `60` | No new try starts once a call has been going this long |
| `CHROME_BIN`, `CHROMEDRIVER` | auto | Set in the Docker image |

**Salesforce, REST (documents and quote lines)**

| Variable | Notes |
| --- | --- |
| `SALESFORCE_INSTANCE_URL` | https My Domain URL |
| `SALESFORCE_CLIENT_ID`, `SALESFORCE_CLIENT_SECRET` | Client-credentials app. The cached token and its expiry are written back to `.env`. |
| `SALESFORCE_API_VERSION` | Default `v66.0` |

**Salesforce, screenshot login (JWT bearer)**

| Variable | Notes |
| --- | --- |
| `SALESFORCE_MY_DOMAIN_URL` | Falls back to `SALESFORCE_INSTANCE_URL` |
| `SALESFORCE_JWT_CLIENT_ID` | Falls back to `SALESFORCE_CLIENT_ID` |
| `SALESFORCE_USERNAME` | The integration user's exact username |
| `SALESFORCE_JWT_PRIVATE_KEY` / `SALESFORCE_JWT_KEY_FILE` | Or place the key at `certs/sf-jwt.key` |
| `SALESFORCE_JWT_AUDIENCE` | Optional override |
| `SALESFORCE_QUOTE_LINES_REPORT_ID` / `_REPORT_NAME` / `SALESFORCE_SCREENSHOT_URL` | Optional ways to point at the report. The default is the `Quote_Lines` report by developer name. |

Setup details are in [docs/salesforce-screenshot-setup.md](docs/salesforce-screenshot-setup.md).

**Shared mailbox (Microsoft Graph, read by `python -m app.poller`)**

| Variable | Notes |
| --- | --- |
| `MAILBOX_TENANT_ID`, `MAILBOX_CLIENT_ID`, `MAILBOX_CLIENT_SECRET` | The Entra app with `Mail.Read` (application) |
| `MAILBOX_ADDRESS` | The shared mailbox, for example `deals@your-domain.com` |
| `PURCHASE_ACK_URL` | Where matches are POSTed. Default `http://127.0.0.1:$PORT/purchase-acknowledge`, so set it (or `PORT`) when the server is not on 8000 |
| `MAILBOX_POLL_SECONDS` | Default `60`, minimum `10` |
| `MAILBOX_LOOKBACK_MINUTES` | Default `0`: with no saved state, start at "now". For a job with no saved state between runs, set the schedule interval plus the overlap (`8` for every 5 minutes with a 3-minute overlap) |
| `MAILBOX_STATE_FILE` | Default `mailbox_state.json` in the app folder. Set a writable path such as `/tmp/mailbox_state.json` where the app folder is read-only |

The Jira check also needs the Jira settings below wherever the poller runs.

**Jira**

| Variable | Notes |
| --- | --- |
| `JIRA_BASE_URL` | Your Jira Cloud site, for example `https://yourco.atlassian.net`. |
| `JIRA_EMAIL`, `JIRA_API_TOKEN` | The account that creates issues, and an API token from id.atlassian.com. |
| `JIRA_PROJECT_KEY` | Project that receives the issues (default `TDRT`). |
| `JIRA_ISSUE_TYPE` | Optional. Issue type name for new issues (default `Deal Review`), for example `Story`. |
| `JIRA_FIELD_MODE` | Optional. `builtin` writes no custom fields, so the project needs no Jira admin setup: Delivery Date goes in *Due date*, Period and Quote Number become labels (`DEC-2026`, `Q-127182`), and all three are repeated in the description. The duplicate check then looks for the Quote Number label. Leave unset to use the custom fields below. |

Issues are created with the `Deal Review` issue type. Its create screen must have the fields *Delivery Date* (date), *Period* (select) and *Quote Number* (text). They are matched by name, so no field IDs are configured. The *Period* select must have an option for each month, such as `DEC 2026` (case does not matter). The response of `/purchase-acknowledge` returns `jira_key` and `jira_url`.

## What is written to disk

The quote PDFs and the report screenshots are **not** saved. They are held in memory for one request, uploaded to SharePoint, and discarded. Chrome's throwaway profile is created in the temp folder and deleted when the screenshot is done. A screenshot of a page that failed to load is not kept either.

The only files the app writes (all git-ignored):

- `audit-logs.txt`: one line per action (quote numbers, customer names, document titles; never file contents or tokens). Also sent to stdout.
- `error-logs.txt`: truncated Salesforce error responses, with tokens redacted.
- `mailbox_state.json`: the poller's position in the mailbox and the message IDs it has handled. No mail content.

## Retries

Every outbound call goes through `app.core.http.fetch`, because nothing is kept locally to re-send from. It retries timeouts, dropped connections and HTTP 408/429/500/502/503/504 with exponential backoff and jitter, and obeys `Retry-After`. A request that creates something (the Jira `POST /issue`) is only sent again when the server cannot have acted on it: HTTP 429/503, or a connection that was never made. Unreachable services give up after `HTTP_RETRY_ATTEMPTS` tries or `HTTP_RETRY_BUDGET_SECONDS`, and the route then reports the failure. A failed upload of one PDF to SharePoint is reported in `failed` and does not stop the other PDFs. The headless Chrome screenshot itself is not retried: it takes about a minute and a failure is usually a report problem, not a blip.

If SharePoint is not configured, the PDFs are still looked up but are not kept, so local runs produce no files.

## Further reading

- [docs/access.md](docs/access.md): reaching the deployed service
- [docs/salesforce-screenshot-setup.md](docs/salesforce-screenshot-setup.md): integration user, certificate, report sharing
- [docs/plan/](docs/plan/): the ITAI-1270 deal review agent plan and diagrams
