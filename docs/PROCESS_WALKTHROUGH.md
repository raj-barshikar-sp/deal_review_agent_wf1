# Deal Review Agent: process walkthrough

How the agent works end to end: which external systems it talks to, how it connects to each one, what it does at each step, which objects it touches, and which scopes and permissions each connection needs.

This document describes the code as it is in `app/` (last commit `16c4830`, Jira replacing Asana). Where something is planned but not built (NetSuite, workflow two), it says so. Where a statement could not be checked against a live system, it is marked **Unverified**.

## Contents

1. [The big picture](#1-the-big-picture)
2. [External systems at a glance](#2-external-systems-at-a-glance)
3. [Connections and permissions, system by system](#3-connections-and-permissions-system-by-system)
4. [Workflow 1a: Purchase Acknowledgement, step by step](#4-workflow-1a-purchase-acknowledgement-step-by-step)
5. [Workflow 1b: Quote lines, screenshot and DRS, step by step](#5-workflow-1b-quote-lines-screenshot-and-drs-step-by-step)
6. [Workflow 2: NetSuite enrichment (planned, three approaches)](#6-workflow-2-netsuite-enrichment-planned-three-approaches)
7. [Cross-cutting behaviour](#7-cross-cutting-behaviour)
8. [Where the data lives](#8-where-the-data-lives)
9. [Configuration reference](#9-configuration-reference)
10. [Known gaps, inconsistencies and open items](#10-known-gaps-inconsistencies-and-open-items)

---

## 1. The big picture

The agent supports SailPoint's new-deal review. Nobody chats with it. It does two jobs today and a third is planned.

| Workflow | Trigger | What it produces | Status |
| --- | --- | --- | --- |
| **1a. Purchase Acknowledgement** | A "Purchase Acknowledgement" email lands in the shared mailbox | A Jira issue in the Deal Review Tracker, plus the quote's PDFs copied from Salesforce to SharePoint | Built |
| **1b. Quote lines + DRS** | A person enters a quote number in the web page, or calls `POST /quote-lines-drs` | Quote lines from Salesforce, a time-stamped screenshot of the Salesforce report, and the Deal Review Sheet (DRS) in SharePoint | Built |
| **2. NetSuite enrichment** | A NetSuite sales order exists for the quote | TCV, customer size, SO/RMA/RA numbers, project codes, written onto the deal task | Planned. Three approaches are documented, none has run against a live account |

**Design rules that shape everything below**

- **Read-only on source systems.** Salesforce, the mailbox and (planned) NetSuite are only read. Writes go only to Jira and SharePoint.
- **Quote number is the key.** It has the form `Q-123456`. It links the email, the Salesforce quote, the Jira issue and the DRS file.
- **No company data kept on the server.** PDFs and screenshots live in memory for one request, then go to SharePoint. Only logs and a small mailbox state file are written to disk (see [section 8](#8-where-the-data-lives)).
- **Deterministic code, no LLM.** Email parsing is a regex, document classification is title matching, the DRS is filled from fixed column maps.
- **Every outbound call goes through one retry helper** (`app/core/http.py`).

### Component diagram

```mermaid
flowchart LR
    subgraph Inputs
        MB[Shared mailbox<br/>Microsoft 365]
        UI[Web page<br/>or API caller]
    end

    subgraph Agent["Deal Review Agent (Cloud Run / local)"]
        POLL[Poller<br/>python -m app.poller]
        API[FastAPI server<br/>/purchase-acknowledge<br/>/quote-lines-drs]
        SHOT[Headless Chrome<br/>screenshot]
    end

    subgraph External
        GRAPH_MAIL[Microsoft Graph<br/>Mail]
        SF[Salesforce<br/>REST + Lightning UI]
        JIRA[Jira Cloud<br/>Deal Review Tracker]
        SP[SharePoint<br/>Microsoft Graph]
        NS[NetSuite<br/>planned]
    end

    MB --> GRAPH_MAIL
    POLL -->|read inbox| GRAPH_MAIL
    POLL -->|check quote already has issue| JIRA
    POLL -->|POST subject + body| API
    UI -->|POST quote number| API
    API -->|create issue| JIRA
    API -->|SOQL + file download| SF
    API --> SHOT -->|JWT login, open report| SF
    API -->|upload PDFs, DRS| SP
    NS -.->|workflow 2| API
```

---

## 2. External systems at a glance

| System | Used for | Direction | How we authenticate | Credential kept in |
| --- | --- | --- | --- | --- |
| **Microsoft 365 shared mailbox** (via Microsoft Graph) | Read Purchase Acknowledgement emails | Read | OAuth 2.0 client credentials, Entra app, **`Mail.Read` (application)** | `MAILBOX_*` |
| **Salesforce** (REST API) | Find the quote, download PDFs, read quote lines | Read | OAuth 2.0 **client credentials** as one integration user (External Client App) | `SF_PROD_ID/SECRET`, `SALESFORCE_CLIENT_ID/SECRET` |
| **Salesforce** (Lightning UI) | Screenshot of the *Quote Lines* report | Read | OAuth 2.0 **JWT bearer** with the `web` scope, then `frontdoor.jsp` | `SALESFORCE_USERNAME`, private key |
| **Jira Cloud** | Create the Deal Review issue; check for duplicates | Read + create | Basic auth: account email + API token | `JIRA_*` |
| **SharePoint** (Finance site, via Microsoft Graph) | Store PDFs and the DRS workbook | Read + write | OAuth 2.0 client credentials, Entra app, **`Sites.Selected` (application)** | `SHAREPOINT_*` |
| **Google Cloud** | Hosting, secrets, calling the private service | n/a | Cloud Run service account; metadata-server ID token | Secret Manager |
| **NetSuite** | Sales order enrichment (workflow 2) | Read | OAuth 2.0 client credentials (planned) | Not issued yet |

> **Not in use any more:** Asana. The code was switched to Jira in commit `16c4830`. The old `ASANA_*` entries in `.env` are dead, and `docs/plan/PLAN.md` and `docs/Compliance_Integrations.pptx` still describe Asana.

---

## 3. Connections and permissions, system by system

### 3.1 Shared mailbox (Microsoft Graph, mail)

**Code:** `app/integrations/mailbox/graph.py`

| | |
| --- | --- |
| Token | `POST https://login.microsoftonline.com/<MAILBOX_TENANT_ID>/oauth2/v2.0/token` with `grant_type=client_credentials`, `scope=https://graph.microsoft.com/.default`. The token is cached in memory until 2 minutes before it expires. No user signs in. |
| Read call | `GET https://graph.microsoft.com/v1.0/users/<MAILBOX_ADDRESS>/mailFolders/inbox/messages` with `$filter=receivedDateTime ge <since>`, `$orderby=receivedDateTime asc`, `$select=id,internetMessageId,subject,body,receivedDateTime`, `$top=50`, following `@odata.nextLink`. |
| Header | `Prefer: outlook.body-content-type="text"`, so the body arrives as plain text. |
| **Objects touched** | Messages in the **Inbox** folder of one mailbox. Fields: id, internet message id, subject, body, received time. Nothing is marked read, moved or deleted. |
| **Permission** | Microsoft Graph **`Mail.Read`**, type **Application**, admin consent granted. |
| Hardening (recommended, not enforced by code) | An **Application Access Policy** limiting the Entra app to this one mailbox. Without it, `Mail.Read` (application) reads every mailbox in the tenant. |
| Settings | `MAILBOX_TENANT_ID`, `MAILBOX_CLIENT_ID`, `MAILBOX_CLIENT_SECRET`, `MAILBOX_ADDRESS` |

This is a **separate Entra app registration** from the SharePoint one (different `MAILBOX_*` and `SHAREPOINT_*` credentials), even though `docs/plan/PLAN.md` proposed reusing one.

### 3.2 Salesforce, REST API (documents and quote lines)

**Code:** `app/integrations/salesforce/auth.py`, `client.py`, `http.py`, `soql.py`

| | |
| --- | --- |
| Org | `SALESFORCE_INSTANCE_URL`, an `https` My Domain URL. The setup doc targets the full sandbox `sailpoint--full.sandbox.my.salesforce.com`. |
| Token | `POST <instance>/services/oauth2/token` with `grant_type=client_credentials`, `client_id`, `client_secret`. The app is an **External Client App** with the Client Credentials flow enabled and **Run As** set to the integration user. A **new token is minted on every call**; nothing is cached. |
| Query | `GET <instance>/services/data/v66.0/query?q=<SOQL>`, following `nextRecordsUrl`. API version is `SALESFORCE_API_VERSION` (default `v66.0`). |
| File download | `GET <instance>/sfc/servlet.shepherd/version/download/<ContentVersionId>`. The response must start with `%PDF`, otherwise it is rejected. |
| Retry | On HTTP 401 the call retries once with a fresh token. Transient failures (timeouts, 429, 5xx) are retried by the shared helper. |
| Input safety | The quote number is validated and quoted as a SOQL literal before it goes into a query. |

**Two credential sets are in use.** This is easy to miss:

| Used for | Function | Variables |
| --- | --- | --- |
| Finding the quote, listing files, downloading PDFs (workflow 1a) | `pdf_access_token()` (marked `TEMPORARY` in code) | `SALESFORCE_CLIENT_ID`, `SALESFORCE_CLIENT_SECRET` |
| Quote lines (workflow 1b) | `access_token()` | `SF_PROD_ID`, `SF_PROD_SECRET` (falls back to `SALESFORCE_CLIENT_*`) |

Both flows are supposed to resolve to the same integration user. See [section 10](#10-known-gaps-inconsistencies-and-open-items).

**Objects and fields read through REST**

| Object (API name) | Fields read | Why |
| --- | --- | --- |
| Quote (`SBQQ__Quote__c`) | `Id`, `Name` (the quote number), `SBQQ__Account__c`, `SBQQ__Account__r.Name` | Resolve the quote and its account |
| Content Document Link (`ContentDocumentLink`) | `ContentDocument.Title`, `.FileExtension`, `.LatestPublishedVersionId`, filtered by `LinkedEntityId` | List files attached to a quote or an agreement |
| Content Version (file bytes) | Downloaded through the `shepherd` servlet by version id | Get the PDF |
| Agreement SailPoint (`SP_Agreement_Sailpoint__c`) | `Id`, `Name`, filtered by `SP_Account__c` | Find the account's master agreements (EULA, SLA, SaaS) |
| Quote Line (`SBQQ__QuoteLine__c`) | `Id`, `Name`, `SBQQ__Quote__r.Name`, `SBQQ__Quote__r.SBQQ__Account__r.Name`, `SBQQ__ProductCode__c`, `SBQQ__ProductName__c`, `SBQQ__ProductFamily__c`, `SBQQ__Quantity__c`, `SBQQ__EffectiveStartDate__c`, `SBQQ__EffectiveEndDate__c`, `CurrencyIsoCode`, `SBQQ__ProratedListPrice__c`, `SBQQ__NetPrice__c`, `SBQQ__TotalDiscountRate__c`, `SBQQ__NetTotal__c`, plus `convertCurrency()` of the three price fields | The DRS "SF Quote Extract" data |
| Account (`Account`) | `Name` (reached through the quote relationship) | Customer name for the folder and file name |

**Permissions required on the integration user** (from `docs/salesforce-screenshot-setup.md`):

| Layer | Setting |
| --- | --- |
| User | License **Salesforce** (a Salesforce Integration license cannot open the report page). Profile **Minimum Access - Salesforce**. No role. **Not** "API Only User" (it blocks the report page). Currency **USD**, so the "(converted)" columns come out in USD. |
| Permission set **Deal Review Agent Access** | System: **API Enabled**, **Lightning Experience User**, **Run Reports**. Objects: **Read + View All Records** on `Account`, `SBQQ__Quote__c`, `SBQQ__QuoteLine__c`, `SP_Agreement_Sailpoint__c`. Nothing else: no Create, Edit, Delete or Modify All. |
| Field-level read | Quote: `SBQQ__Account__c`. Quote Line: the ten CPQ fields listed above (code, name, family, quantity, start and end dates, prorated list price, net price, discount rate, net total). Agreement: `SP_Account__c`. |
| Files | No extra permission. A user who can read a Quote or Agreement can open its linked files. Do **not** grant "Query All Files". |
| CPQ licence | Salesforce CPQ (`SBQQ`, `sbaa`) seat if the org asks for one |
| External Client App | OAuth scopes **`api`**, **`web`**, **`refresh_token, offline_access`**. Client Credentials flow **on**. JWT Bearer flow **on** with `sf-jwt.crt` uploaded. "Issue JWT-based access tokens" **off**. Permitted Users **Admin approved users are pre-authorized**, with the permission set added to the app. Run As = integration user. IP Relaxation: relax IP restrictions. |
| Network | No Login IP Ranges on the user or profile. Cloud Run calls from changing Google addresses. |

### 3.3 Salesforce, Lightning UI (screenshot login)

**Code:** `app/integrations/salesforce/screenshot/session.py`, `report.py`

The client-credentials token cannot open the Lightning UI. The screenshot needs a browser session, so it uses a different login on the **same External Client App and user**.

| | |
| --- | --- |
| Step 1: sign a JWT | PyJWT, `RS256`, claims `iss` = consumer key, `sub` = integration username, `aud` = audience, `exp` = now + 180 s. |
| Audience | For a sandbox host (contains `.sandbox.`) it tries `https://test.salesforce.com` first, then `https://login.salesforce.com`, `https://test.salesforce.com`, then the My Domain URL. Override with `SALESFORCE_JWT_AUDIENCE`. It moves to the next audience only on an "invalid assertion" or "audience" error. |
| Step 2: exchange | `POST <instance>/services/oauth2/token` with `grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer` and the `assertion`. The returned token carries the **`web`** scope. |
| Step 3: browser login | `GET <instance>/secur/frontdoor.jsp?sid=<token>&retURL=<report path>` opens a Lightning session with no password. If Salesforce still asks for an identity-verification code, the capture aborts (see section 5, step 2). |
| Private key | `SALESFORCE_JWT_PRIVATE_KEY`, or file `SALESFORCE_JWT_KEY_FILE`, or `certs/sf-jwt.key`. Only the public certificate `certs/sf-jwt.crt` is committed. |
| Consumer key | `SF_PROD_ID`, else `SALESFORCE_JWT_CLIENT_ID`, else `SALESFORCE_CLIENT_ID` |
| Username | `SALESFORCE_USERNAME`, which must match the integration user exactly |

**Objects touched**

| Object | How |
| --- | --- |
| `Report` | One SOQL query (`SELECT Id FROM Report WHERE ...`) with the web token, only when the report id is not preset. Lookup order: `SALESFORCE_SCREENSHOT_URL` (full URL, skips lookup), then `SALESFORCE_QUOTE_LINES_REPORT_ID`, then `Name = SALESFORCE_QUOTE_LINES_REPORT_NAME`, then `DeveloperName = 'Quote_Lines'`. Exactly one match is required. |
| Report **NDT - Quote Lines**, folder **Financial Reports** | Opened in Lightning at `/lightning/r/Report/<id>/view?fv0=<quote number>`. |

**Report rules the code depends on**

- The **first filter** must be *Quote: Quote Number equals*. The code passes the quote through `fv0`, which fills the first filter only. A different first filter would show the wrong data.
- The report must be shared with the integration user (folder **View** access, set on the folder, not in the permission set).
- The report must render **16 columns**. The code fails rather than save a cropped image if fewer are visible (`EXPECTED_COLUMNS = 16` in `browser.py`).
- In production set `SALESFORCE_QUOTE_LINES_REPORT_NAME=NDT - Quote Lines`. Without it the code looks for developer name `Quote_Lines`, which in the sandbox is a *different* report.

### 3.4 Jira Cloud

**Code:** `app/integrations/jira/`

| | |
| --- | --- |
| Base URL | `JIRA_BASE_URL`, for example `https://yourco.atlassian.net` |
| Auth | HTTP Basic: `base64(JIRA_EMAIL:JIRA_API_TOKEN)`. The token is an Atlassian API token created at id.atlassian.com. Everything the agent does is done as that account. |
| Project | `JIRA_PROJECT_KEY` (default `TDRT`), issue type `JIRA_ISSUE_TYPE` (default `Deal Review`) |

**Calls and objects**

| Call | Purpose |
| --- | --- |
| `GET /rest/api/3/issue/createmeta/<project>/issuetypes` | Find the id of the `Deal Review` issue type |
| `GET /rest/api/3/issue/createmeta/<project>/issuetypes/<id>` | Read the create-screen fields (only in custom-field mode). Cached for 10 minutes. |
| `POST /rest/api/2/issue` | Create the issue. v2 is used because it accepts the description as plain text. |
| `POST /rest/api/3/search/jql` | Duplicate check by quote number (poller only). Read-only, safe to retry. |

**What an issue looks like**

| Field | Custom-field mode (default) | `JIRA_FIELD_MODE=builtin` |
| --- | --- | --- |
| Summary | Account name from the email subject (max 255 chars) | same |
| Description | The email body | Email body, then Delivery Date, Period, Quote Number lines |
| Delivery Date | Custom field *Delivery Date* (date) | Built-in **Due date** |
| Period | Custom field *Period* (select, one option per month such as `DEC 2026`) | Label such as `DEC-2026` |
| Quote Number | Custom field *Quote Number* (text) | Label such as `Q-127182` |

Custom fields are matched **by name**, not by id, so no field ids are configured. The `Deal Review` issue type's create screen must contain all three.

**Permissions the Jira account needs** (Jira project permissions, **Unverified** against the live project): **Browse Projects** (search, createmeta) and **Create Issues** in the tracker project. Nothing edits, transitions or deletes an issue. Because the token is a classic personal API token, it carries everything that user can do in Jira. A dedicated service account with only these two permissions limits the damage if the token leaks.

### 3.5 SharePoint (Microsoft Graph, files)

**Code:** `app/integrations/sharepoint/`

| | |
| --- | --- |
| Token | Same client-credentials flow as the mailbox, but with the `SHAREPOINT_*` app. If `SHAREPOINT_TENANT_ID` is empty, the tenant is discovered from the site host through the public `.well-known/openid-configuration` endpoint. Cached in memory until 2 minutes before expiry. |
| Site | `SHAREPOINT_SITE` (for example `sailpoint.sharepoint.com/sites/Finance`) or `SHAREPOINT_SITE_URL` |
| Drive | The document library named `SHAREPOINT_DRIVE_NAME` (default `Documents`) |
| Root folder | `SHAREPOINT_ROOT_PATH`. **No default on purpose**, so a missing value can never write into the live Finance folders. Test value: `TEST - New Deal Review Agent`. Live value: `Order Processing/2024 Invoices` (per `.env.example`). |

**Graph calls and objects**

| Call | Purpose |
| --- | --- |
| `GET /sites/{host}:/{path}` | Resolve the site id |
| `GET /sites/{id}/drives` | Find the library |
| `GET /drives/{id}/root:/{path}` | Does the folder exist? |
| `POST /drives/{id}/root:/{parent}:/children` | Create a folder (`conflictBehavior=fail`; a 409 from a concurrent run is treated as "exists") |
| `PUT /drives/{id}/root:/{path}:/content?@microsoft.graph.conflictBehavior=replace` | Upload a file up to 4 MB |
| `POST .../createUploadSession`, then chunked `PUT` to the returned URL | Upload larger files in 10 MiB chunks. The upload URL is pre-authorised, so no bearer token is sent to it. |
| `GET /drives/{id}/root:/{path}:/children?$top=200` | List a folder (find an existing DRS) |
| `GET /drives/{id}/items/{id}`, then GET of `@microsoft.graph.downloadUrl` | Download an existing DRS |

**Objects touched:** folders and files in the Finance document library, under the configured root only.

**Permission:** Microsoft Graph **`Sites.Selected`** (application), granted with **write** on the Finance site. `Sites.ReadWrite.All` is deliberately not used. The code never creates folders above the root: `ensure_folder` starts at the first segment *after* the pre-made root, because the app may only have been granted that root as a whole.

### 3.6 Google Cloud

| Piece | Role |
| --- | --- |
| **Cloud Run, web service** | Runs `python -m app.main`. Deployed **private** (no unauthenticated access): a browser request with no Google login gets 403. Sizing in the setup doc: at least 2 GB memory, 2 CPUs, 300 s request timeout, concurrency 1 (one headless Chrome at a time). |
| **Cloud Run job + Cloud Scheduler** | Runs `python -m app.poller --once` every 5 minutes with parallelism 1. |
| **Identity token** | `app/services/mailbox.py` asks the metadata server (`metadata.google.internal`) for an ID token whose audience is the web service address and sends it as `Authorization: Bearer`. The job's service account needs **`roles/run.invoker`** on the web service. Off Google Cloud there is no token and the call goes without one. |
| **Secret Manager** | Holds the client secrets and the JWT private key. Never baked into the image. |
| **Cloud Build** | `cloudbuild.testenv.yaml` builds the test image (`Dockerfile.testenv`, Chrome as non-root). |

### 3.7 NetSuite (planned)

See [section 6](#6-workflow-2-netsuite-enrichment-planned-three-approaches). No NetSuite credentials or code exist yet.

### 3.8 Permission summary

| System | Grant | Type | Reads | Writes |
| --- | --- | --- | --- | --- |
| Microsoft Graph (mail app) | `Mail.Read` | Application | Inbox of one mailbox | Nothing |
| Microsoft Graph (SharePoint app) | `Sites.Selected` with write on the Finance site | Application | Folders and files under the root | Folders and files under the root |
| Salesforce (External Client App) | OAuth scopes `api`, `web`, `refresh_token/offline_access`; client credentials and JWT bearer enabled | OAuth | Quote, Quote Line, Account, Agreement SailPoint, ContentDocumentLink, files, Report | Nothing |
| Salesforce (integration user) | Permission set: API Enabled, Lightning Experience User, Run Reports, Read + View All on 4 objects, field read | User | as above | Nothing |
| Jira Cloud | Account with Browse Projects and Create Issues on the tracker project (API token) | Basic auth | Issue types, create metadata, issues by JQL | Creates issues |
| Google Cloud | `roles/run.invoker` on the web service for the poller job's service account | IAM | n/a | n/a |
| NetSuite (planned) | Integration record plus a read-only role (see section 6) | OAuth 2.0 | Sales orders and related records | Nothing |

---

## 4. Workflow 1a: Purchase Acknowledgement, step by step

### Flow

```mermaid
sequenceDiagram
    autonumber
    participant MB as Shared mailbox
    participant P as Poller
    participant J as Jira
    participant S as Server /purchase-acknowledge
    participant SF as Salesforce
    participant SP as SharePoint

    P->>MB: Graph: inbox messages since watermark
    P->>P: Subject rule + not already handled
    P->>J: JQL: issue with this Quote Number?
    alt already exists
        P->>P: skip, record as done
    else new
        P->>S: POST {subject, body}
        par in parallel
            S->>J: create Deal Review issue
        and
            S->>SF: find quote, list files, download PDFs
        end
        S->>SP: upload PDFs to customer folder
        S-->>P: 200 with jira_key and document report
    end
```

### Step 1. The poller reads the mailbox

`app/poller.py` and `app/services/mailbox.py`. Runs next to the server (not inside it), every `MAILBOX_POLL_SECONDS` (default 60, minimum 10), or once with `--once` for a scheduler.

1. Load `mailbox_state.json`: the watermark (`since`), the handled message ids (`done`) and retry counters (`attempts`).
2. **First run with no state:** start at "now" (or `MAILBOX_LOOKBACK_MINUTES` ago). The existing inbox backlog is never turned into tasks.
3. Call Graph for Inbox messages received at or after `since`, oldest first.
4. For each message, apply the **subject rule** (identical to the one the server enforces):
   - The trimmed subject must **end with** ` - Purchase Acknowledgement for SailPoint Offerings`.
   - There must be a non-empty account name before that suffix.
   - It must **not** start with `RE:`, `FW:` or `FWD:`.
   - The match is case-sensitive. The sender is **not** checked (the revenue team is BCC'd, so recipient checks would not work either).
5. Skip messages already in `done` (keyed by `internetMessageId`).

### Step 2. Duplicate guard

The server creates a **new** Jira issue on every call, so the poller guards twice:

1. **Jira check (the authority).** If the body contains exactly one `Q-######`, search the Deal Review Tracker for an issue with that Quote Number (completed issues count). Found: skip and log. Jira unreachable: **wait**, never send unchecked. No or several quote numbers: skip the check and let the server reject it.
2. **`mailbox_state.json`.** Records what was sent, saved after every delivery so a crash cannot resend.

### Step 3. Deliver to the server

`POST <PURCHASE_ACK_URL>` with JSON `{"subject", "body"}`, 300 s timeout. If the URL is `https://`, a Google identity token is attached.

| Outcome | Meaning | What the poller does |
| --- | --- | --- |
| 2xx | Done | Mark sent |
| Quote already in Jira | | Mark skipped |
| 4xx other than 401/403 (for example 422: no or several quote numbers) | The email is wrong | Log an error, mark dropped, do not retry |
| 429, 5xx, server unreachable | Transient | Retry on later polls, up to 3 attempts, then drop |
| 401, 403 | Our credentials refused | Wait and retry with no limit, watermark held back |
| No answer within 5 minutes | Task may already exist | Do **not** retry; check Jira before resending |
| Jira check failed | | Wait and retry with no limit |

The watermark only advances past messages that reached a final outcome, so a `retry` or `wait` message is seen again on the next poll.

### Step 4. The server parses the email

`app/services/purchase.py` (a regex, no LLM). Request validation: subject up to 300 characters, body up to 50,000, both non-blank. Body size is also capped at 256 KB by the middleware.

| Field | Rule |
| --- | --- |
| Task name | Subject with the suffix removed |
| Quote number | The body must contain **exactly one distinct** match of `\bQ-[0-9]{6}\b`, otherwise HTTP 422 |
| Description | The email body, unchanged |
| Delivery date | **Today** (the date the email is processed) |
| Period | `Mon YYYY` of today, for example `Dec 2026` |

### Step 5. Jira issue and Salesforce documents, in parallel

The route runs `jira.create_task` and `retrieve_documents` at the same time. A failure of one does not stop the other.

**5a. Jira.** Look up the issue type id (cached), build the fields (see [3.4](#34-jira-cloud)), `POST /rest/api/2/issue`. The returned key and `…/browse/<key>` URL go in the response. A create is only resent if Jira cannot have acted on it (429, 503, or no connection made).

**5b. Salesforce documents** (`app/integrations/salesforce/retrieval.py`):

1. SOQL: find the Quote by `Name`. Zero matches or more than one: report an error and stop.
2. Record the quote Id, account Id and account name.
3. SOQL: `ContentDocumentLink` rows for the quote. Classify each file **by title** (lower-cased, punctuation collapsed):

   | Kind | Title contains |
   | --- | --- |
   | `purchase_order` | "purchase order" or the word `po` |
   | `transaction_approval_form` | "transaction approval" or the word `taf` |
   | `fully_executed_quote` | "fully executed", "completed", or the word `fe` |

   One title can satisfy more than one kind.
4. If the quote has an account: SOQL for its `SP_Agreement_Sailpoint__c` records. Keep those whose **Name** contains "end user agreement", "saas agreement", or the words `eula` or `sla`. For each, list its linked files and take every **PDF** as `master_agreement`.
5. Choose documents:
   - `master_agreement`: **all** PDFs found are kept.
   - The other three kinds: exactly one match is used. **Two or more different files are marked `ambiguous` and skipped** (never guessed). None is `missing`.
6. Download the distinct file versions in parallel. A download that is not a PDF fails that file.
7. Name each file `Q-123456 <safe title>.pdf`, adding ` (2)` and so on for clashes.

The report status is `success` when all four kinds were found, `partial` when some were, and `error` when none were or the quote was not found. Each kind carries its own status (`found`, `missing`, `ambiguous`, `error`).

### Step 6. Upload to SharePoint

Runs after both 5a and 5b finish, **even if Jira failed** (the documents are not lost).

- **Skipped** if SharePoint is not configured (the PDFs are then not kept anywhere), or there are no files or no account name.
- Target folder: `<SHAREPOINT_ROOT_PATH>/<Customer>/New Deals/<YYYY.MM Month>/`, for example `…/Fidelity Investments/New Deals/2026.12 December/`. Names are cleaned of characters SharePoint forbids and truncated to 120 characters.
- Missing folders below the root are created. Same-named files are **replaced**, so re-runs are safe.
- Each file is uploaded on its own. One failure goes into `failed` and the rest continue.
- Result status: `uploaded`, `partial` (some failed), or `error` (every file failed).
- The in-memory bytes are cleared right after.

### Step 7. Response

HTTP 200 with the task fields, `jira_key`, `jira_url` and a `documents` block (status per document kind, file names, and the SharePoint outcome with the folder URL). If Jira failed, the route returns an error status with the documents block attached, so the document outcome is still visible.

### Objects touched, workflow 1a

| System | Object | Access |
| --- | --- | --- |
| Mailbox | Inbox messages | Read |
| Jira | Deal Review Tracker project, `Deal Review` issues | Search, create |
| Salesforce | `SBQQ__Quote__c`, `Account` (name), `ContentDocumentLink`, file versions, `SP_Agreement_Sailpoint__c` | Read |
| SharePoint | Customer / New Deals / month folders, PDF files | Create folders, upload |

---

## 5. Workflow 1b: Quote lines, screenshot and DRS, step by step

Triggered by the web page (`app/static/index.html`) or `POST /quote-lines-drs` with `{"quote_number": "Q-127182"}` (must match `^Q-[0-9]{6}$`). Rate limit: 6 requests per minute.

```mermaid
flowchart TD
    A[POST /quote-lines-drs] --> B[SOQL: quote lines<br/>client-credentials token]
    B --> C{Lines found?}
    B -->|error| X1[502 with reference id]
    C --> D[Wait for browser lock<br/>max 120 s, else 503]
    D --> E[JWT bearer login: web token]
    E --> F[Resolve Report id<br/>SOQL on Report]
    F --> G[Chrome: frontdoor.jsp then<br/>Quote Lines report fv0=quote]
    G --> H[Wait for Total Records tile,<br/>table settled, 16 columns visible]
    H --> I[PNG screenshot, stamp time + URL]
    I --> J{SharePoint configured<br/>and lines exist?}
    J -->|yes| K[Find existing DRS for customer<br/>and order-start month]
    K -->|found| L[Patch SF Quote Extract tab<br/>upload, replace]
    K -->|none| M[Build new workbook<br/>upload to New Deals/month]
    J -->|no| N[Skip DRS]
    L --> R[Return lines + PNG base64 + DRS result]
    M --> R
    N --> R
```

### Step 1. Quote lines from Salesforce

`fetch_quote_lines` runs one SOQL query on `SBQQ__QuoteLine__c` where `SBQQ__Quote__r.Name` equals the quote, using the REST client-credentials token. The three price fields also come back converted to the integration user's currency (USD) with `convertCurrency()`. Failure returns 502 with a reference id (the real error is only in the server log).

### Step 2. Screenshot

`app/integrations/salesforce/screenshot/`. Only one headless Chrome runs at a time. Others wait up to 120 s, then get HTTP 503. If `SCREENSHOT_SERVICE_URL` is set, the work is handed to a separate screenshot service instead (see [7.5](#75-optional-split-front-end-and-screenshot-service)).

1. **Login.** JWT bearer → web token ([3.3](#33-salesforce-lightning-ui-screenshot-login)).
2. **Find the report.** Report id from settings, or one SOQL lookup on `Report`.
3. **Start Chrome** headless with a throwaway profile directory in the temp folder, window 2500 px wide for a report.
4. **Open** `frontdoor.jsp?sid=<token>&retURL=/lightning/r/Report/<id>/view?fv0=<quote>`.
5. **Wait for the report.** Up to 30 s for a Lightning page, up to 60 s for the "Total Records" tile (found through shadow DOM and iframes). If Salesforce redirects to an identity-verification page, it aborts with a clear error.
6. **Let it settle.** Wait for the table height to stop changing, then size the window to the table, dismiss in-app guidance pop-ups, widen the window until nothing is cut off on the right.
7. **Check completeness.** All **16** report columns must be fully visible. If not, the request fails rather than save a cropped picture.
8. **Capture** the PNG and record the time with the server's timezone offset (the image sets `TZ=Asia/Kolkata`).
9. **Stamp** a dark bar above the image with "Screenshot taken <time>" and the page URL. The `sid` parameter is stripped from the URL so the session token is never shown or stored.
10. **Clean up.** Chrome quits and the profile folder is deleted. A failed capture is **not** saved as an image because it would show company data.

The screenshot is not retried: it takes about a minute and a failure is usually a report problem, not a network blip.

### Step 3. Deal Review Sheet in SharePoint

`app/services/drs/`. Skipped (and reported as skipped) if SharePoint is not configured or the quote has no lines. The route never fails because of the DRS: the lines and screenshot are still returned and the error is reported in the `drs` block.

1. Customer name = first `SBQQ__Quote__r.SBQQ__Account__r.Name` found. Order start = earliest `SBQQ__EffectiveStartDate__c`. Both are required.
2. **Look for an existing DRS.** Search every month folder under `<root>/<Customer>/New Deals/` (newest first) for a file named `DRS - <date> - <Customer> (<MM.YYYY of order start>).xlsx`.
3. **If found, update it in place.** The workbook is downloaded and edited as a zip package. Only the *SF Quote Extract* tab XML, its screenshot image and a "recalculate on open" flag change. Everything else is copied untouched, because analysts paste NetSuite extracts of 100+ MB into the same file, which a normal spreadsheet library could not load quickly or save without loss.
   - Rows from row 7 down are rewritten in **columns B to W** (22 columns, mapped from the quote-line fields in `app/services/drs/sheet.py`).
   - Column A (analyst category lookup) and anything right of W are kept.
   - Column styles come from the first existing data row, so dates and money keep their formats.
   - The existing screenshot is replaced and re-anchored one row below the last line, scaled to at most 1600 px wide.
   - The file is uploaded back to the same folder with replace.
4. **If not found, create one.** `openpyxl` builds a workbook with only the SF Quote Extract tab (instruction text, the report URL as a hyperlink in `F1`, line count and sum formulas, header row 6, data from row 7, the screenshot below). It is uploaded to `<root>/<Customer>/New Deals/<YYYY.MM Month of today>/` as `DRS - M.DD.YYYY - <Customer> (MM.YYYY).xlsx`.

### Step 4. Response

The lines, the stamped PNG as base64 (nothing is stored server-side), the capture time, the report URL (no session token) and the `drs` result: `created`, `updated`, `skipped` or `error`, with file name, folder and SharePoint URL.

### Objects touched, workflow 1b

| System | Object | Access |
| --- | --- | --- |
| Salesforce REST | `SBQQ__QuoteLine__c`, `SBQQ__Quote__c`, `Account` | Read |
| Salesforce REST (web token) | `Report` | Read (id lookup) |
| Salesforce UI | Report **NDT - Quote Lines** (Financial Reports folder) | View |
| SharePoint | `New Deals` and month folders, the DRS `.xlsx` | List, download, create, replace |

---

## 6. Workflow 2: NetSuite enrichment (planned, three approaches)

Status: **design only**. No NetSuite credentials, variables or code exist in the repo. Detailed query text, caveats and sources are in [NETSUITE_DATA_FETCH_APPROACHES.md](NETSUITE_DATA_FETCH_APPROACHES.md). This section summarises the logic of each approach.

**Goal.** For a quote's sales order, read TCV, deal size, currency, term, customer size, SO number, RMA number, RA number and project codes, and write them onto the deal task. The task is matched by quote number (the Jira lookup already exists; **writing to an existing issue does not**, only create does).

**What all three approaches share**

| | |
| --- | --- |
| Endpoint family | `https://<ACCOUNT_ID>.suitetalk.api.netsuite.com/services/rest/…` |
| Auth | OAuth 2.0 client credentials with a NetSuite integration user. Bearer token valid 60 minutes, so it must be refreshed. |
| Integration setup | **Setup > Integration** record, tied to a role. |
| Role permissions | REST Web Services, Log in using Access Tokens, SuiteAnalytics Workbook, plus **view** on Transactions (Sales Order, Return Authorization, Revenue Arrangement), Customers and the custom fields used. SuiteQL follows Workbook restrictions, so an under-scoped role silently returns **fewer rows, not an error**. |
| Paging | `limit` up to 1000, `offset` a multiple of `limit`, follow `hasMore`. SuiteQL returns at most 100,000 rows. |
| Concurrency | One account-wide pool shared by SOAP, REST and RESTlets. Over the limit returns HTTP 429 `CONCURRENCY_LIMIT_EXCEEDED`. Fetch pages one at a time, back off exponentially. |
| Access level | Read-only |

**Unverified:** the exact OAuth 2.0 mechanics for NetSuite. As far as I know NetSuite's machine-to-machine client credentials flow signs a certificate-based client assertion rather than sending a plain client secret, and the REST scope is `rest_webservices`. The existing doc does not specify this, and `docs/plan/PLAN.md` says OAuth 1.0a token-based auth instead. Confirm with the NetSuite admin when the integration record is created.

### Approach 1: SuiteQL over REST

| | |
| --- | --- |
| Endpoint | `POST /services/rest/query/v1/suiteql?limit=1000&offset=0`, header `Prefer: transient`, JSON body `{"q": "<SQL>", "params": [...]}` |
| Logic | **Stage 1 (discover):** select sales orders with `type = 'SalesOrd'`, status `A` (Pending Approval) or `B` (Pending Fulfillment), `lastmodifieddate > <watermark>`, ordered by `lastmodifieddate, id`. **Stage 2 (detail):** one query per order id (`WHERE t.id = ?`) joining currency, customer, the RMA, the Revenue Arrangement and the order lines. |
| Watermark | Highest `lastmodifieddate` seen minus a small overlap (for example 2 minutes), then dedupe on internal id. |
| Objects | `transaction` (Sales Order, Return Authorization `RtnAuth`, Revenue Arrangement `RevArrng`), `transactionline`, `customer`, `currency` |
| Join rules | RMA found by document number `<SO tranid>_RMA` (a naming convention, not a database link, so an order may have zero or several). RA found by `createdfrom = sales order id`. |
| Strength | Full runtime control: any filter, watermark, bind parameter, direct joins in one query, query kept in version control. |
| Risk | Custom field names (`custbody_tcv`, `custbody_deal_size`, `custbody_term`, `custentity_customer_size`, `custcol_project_code`) are **guesses**. One wrong name rejects the whole query. Verify with `GET /services/rest/record/v1/metadata-catalog/<record>` (header `Accept: application/schema+json`) for `salesorder`, `customer`, `returnAuthorization`, `revenueArrangement`. |

### Approach 2: saved search through REST

| | |
| --- | --- |
| Endpoint | `GET /services/rest/query/v1/savedsearch/<id>/result` (script id such as `customsearch_deal_review_so_daily`, or the numeric internal id). `GET …/savedsearch` lists the searches visible to the role. No body, no `Prefer` header. |
| Logic | A NetSuite admin builds a saved search in the UI (Lists > Search > Saved Searches > Transaction): type is Sales Order, Main Line true, a Date Created window, optional status filter, and the output columns. The agent only **runs** it and reads `items`, `count`, `offset`, `totalResults`, `hasMore`. |
| Limitation | REST **cannot override a saved search's criteria, filters or sorting**, so there is no runtime watermark. The window is baked into the search (for example "created in the last day"), the poller runs on a schedule and dedupes on internal id. |
| Extra permission | The search must be **shared with the integration role**, otherwise it is invisible and cannot run. |
| Gaps | Main Line = true blanks line-level columns such as project code. The RMA join is not available as simply as in SuiteQL and needs its own search. The RA number may not be reachable from a transaction search. |
| Strength | The NetSuite team owns the definition and picks real field names in the UI, so there is no name guessing in code. |
| Risk | Anyone editing the search silently changes what the agent receives. |

### Approach 3: multi-saved-search pipeline

| | |
| --- | --- |
| Logic | **Saved search A** discovers sales orders created on a day. Each internal id is **deduped and queued**. A worker takes **one id at a time** and runs **saved search B** for the detail fields. The result is written onto the task, matched by quote number. |
| Objects | Same as Approach 2 plus a queue (table or message queue) of internal ids |
| **Open blocker** | Saved search B cannot receive a sales order id at run time, for the same reason as Approach 2. Dataset execution has the same limit. As described, step 3 cannot work. |
| Workarounds | (a) B returns the whole window and the worker filters locally, which collapses into one big search. (b) Use SuiteQL for the detail step. (c) A SuiteScript **RESTlet** that loads B and adds an id filter, which needs SuiteScript, a deployment and its own permissions. (d) One saved search per order: impractical. |
| Dedupe | By internal id (not document number). Decide whether a modified order should be reprocessed. |

**How they compare**

| | 1. SuiteQL | 2. Saved search | 3. Pipeline |
| --- | --- | --- | --- |
| Query lives in | Agent code | NetSuite UI | NetSuite UI (two searches) |
| Runtime filter / watermark | Yes | No | No |
| Per-order lookup | Native | No | **Blocked** without a workaround |
| Joins (RMA, RA, project) | Direct | Limited | Limited, likely several searches |
| Field-name risk | High until verified | Low | Low |
| API calls per run | Few | Few | Most |
| Status | Queries drafted | Described | Described, has open blocker |

The existing document's closing line recommends **Approach 3** over Approach 2 because it can use SuiteQL with a bind parameter for the detail step, while its own body concludes Approach 3 *as described* is blocked and that the simplest working variant is **saved search A for discovery plus SuiteQL for detail**. That final line contradicts the body (see [section 10](#10-known-gaps-inconsistencies-and-open-items)).

### What workflow 2 would still need from the existing system

- A Jira **update** call (`PUT /rest/api/3/issue/<key>`), which needs **Edit Issues** permission added to the Jira account.
- A decision on which Jira fields hold TCV, deal size, term and the other values (`builtin` mode has no place for them beyond the description and labels).
- How the quote number is stored on the NetSuite sales order, to match it to the task.
- A trigger. The plan relies on a SuiteScript on sales order creation and has no hook yet for the Revenue Arrangement (open question 18 in `docs/plan/PLAN.md`).

---

## 7. Cross-cutting behaviour

### 7.1 Retries (`app/core/http.py`)

Every outbound call (Salesforce, Jira, SharePoint, Graph, the screenshot service) goes through `fetch`, because there is nothing stored locally to resend from.

- Retried: timeouts, dropped connections, HTTP 408, 429, 500, 502, 503, 504, with exponential backoff (1 s base) plus jitter, honouring `Retry-After`, max wait 30 s.
- **A request that creates something is only resent when the server cannot have acted on it**: HTTP 429/503, or a connection that was never made. That is why a Jira `POST /issue` is safe.
- `HTTP_RETRY_ATTEMPTS` (default 3) tries total, `HTTP_RETRY_BUDGET_SECONDS` (default 60) cap.
- A bad TLS certificate is never retried.

### 7.2 Request protection (`app/core`)

| Control | Behaviour |
| --- | --- |
| Same-origin guard | Cross-origin and cross-site browser requests get 403, except trusted origins (`localhost:8080`, `127.0.0.1:8080`, and `FRONTEND_ORIGIN`). Calls with no `Origin` header (curl, the poller) pass this layer and rely on Cloud Run IAM. |
| Body limit | 256 KB, else 413 |
| Rate limit | 30/min on purchase acknowledgement, 6/min on quote lines (`RATE_LIMIT_PURCHASE`, `RATE_LIMIT_QUOTE_LINES`; `0` disables) |
| Error hygiene | Callers see `"<label> (ref abcd1234)"`. The real error and the reference go only to the server log. |
| Log hygiene | Control characters are stripped so user text cannot forge log lines. |
| Page headers | `nosniff` and `X-Frame-Options: DENY` on the front-end page |

### 7.3 Logging and audit

- **Audit log:** one line per action, `[INFO][2026-12-18:12:06:18]: …`, to stdout and `audit-logs.txt`. Contains quote numbers, customer names, document titles and statuses. Never file contents, tokens or email bodies.
- **Salesforce error log:** `error-logs.txt`, truncated responses with `access_token`, `client_secret`, `refresh_token` and `sid` redacted.

### 7.4 Idempotency summary

| Step | Safe to repeat? | Why |
| --- | --- | --- |
| Poller → server | Yes | Jira check before sending, plus the state file |
| Server `POST /purchase-acknowledge` called directly | **No** | Every call creates a new Jira issue |
| SharePoint upload | Yes | `conflictBehavior=replace` |
| Folder creation | Yes | 409 treated as exists |
| DRS update | Yes | Finds the existing file and rewrites the tab |

### 7.5 Optional split: front end and screenshot service

`SERVICE_ROLE` selects which routes a deployment serves: `all` (default), `frontend` (page, purchase, quote lines) or `screenshot` (only `POST /screenshot`). With `SCREENSHOT_SERVICE_URL` set, the front-end service forwards screenshot requests to the screenshot service with `Authorization: Bearer <SCREENSHOT_SERVICE_TOKEN>`, checked with a constant-time compare. `frontend/Dockerfile` serves the static page from nginx with `window.API_BASE` set to the backend URL.

---

## 8. Where the data lives

| Data | Where | How long |
| --- | --- | --- |
| Quote PDFs | Memory, then SharePoint | One request |
| Screenshot PNG | Memory, returned in the response, copied into the DRS | One request |
| Chrome profile | Temp folder | Deleted when the screenshot ends |
| Quote lines | Memory, response, DRS tab | One request |
| `audit-logs.txt` | Server disk (git-ignored) and stdout | Persistent |
| `error-logs.txt` | Server disk (git-ignored) | Persistent |
| `mailbox_state.json` | Poller's disk (git-ignored). Watermark and message ids only, no mail content | Persistent. A Cloud Run job uses `MAILBOX_STATE_FILE=/tmp/…`, which is lost between runs, so it relies on `MAILBOX_LOOKBACK_MINUTES` and the Jira check instead |
| Jira issue | Jira | Permanent, includes the email body as the description |
| Customer folders, PDFs, DRS | SharePoint | Permanent |

---

## 9. Configuration reference

Settings come from the process environment, then the git-ignored `.env`. Real environment variables win.

| Area | Variables |
| --- | --- |
| Server | `PORT`, `HOST`, `LOG_LEVEL`, `SERVICE_ROLE`, `FRONTEND_ORIGIN`, `RATE_LIMIT_*`, `HTTP_RETRY_ATTEMPTS`, `HTTP_RETRY_BUDGET_SECONDS`, `CHROME_BIN`, `CHROMEDRIVER`, `CHROME_SANDBOX`, `TZ` |
| Salesforce REST | `SALESFORCE_INSTANCE_URL`, `SF_PROD_ID`, `SF_PROD_SECRET`, `SALESFORCE_CLIENT_ID`, `SALESFORCE_CLIENT_SECRET`, `SALESFORCE_API_VERSION` |
| Salesforce screenshot | `SALESFORCE_USERNAME`, `SALESFORCE_JWT_PRIVATE_KEY` / `SALESFORCE_JWT_KEY_FILE` / `certs/sf-jwt.key`, `SALESFORCE_JWT_CLIENT_ID`, `SALESFORCE_JWT_AUDIENCE`, `SALESFORCE_QUOTE_LINES_REPORT_NAME`, `SALESFORCE_QUOTE_LINES_REPORT_ID`, `SALESFORCE_SCREENSHOT_URL` |
| Screenshot service | `SCREENSHOT_SERVICE_URL`, `SCREENSHOT_SERVICE_TOKEN` |
| Jira | `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`, `JIRA_PROJECT_KEY`, `JIRA_ISSUE_TYPE`, `JIRA_FIELD_MODE` |
| SharePoint | `SHAREPOINT_TENANT_ID` (optional), `SHAREPOINT_CLIENT_ID`, `SHAREPOINT_CLIENT_SECRET`, `SHAREPOINT_SITE` or `SHAREPOINT_SITE_URL`, `SHAREPOINT_DRIVE_NAME`, `SHAREPOINT_ROOT_PATH` |
| Mailbox | `MAILBOX_TENANT_ID`, `MAILBOX_CLIENT_ID`, `MAILBOX_CLIENT_SECRET`, `MAILBOX_ADDRESS`, `PURCHASE_ACK_URL`, `MAILBOX_POLL_SECONDS`, `MAILBOX_LOOKBACK_MINUTES`, `MAILBOX_STATE_FILE` |

---

## 10. Known gaps, inconsistencies and open items

Things found while writing this doc. None were changed.

**Code and config**

1. **Two Salesforce credential sets.** `pdf_access_token()` (documents, marked `TEMPORARY`) reads `SALESFORCE_CLIENT_ID/SECRET`, while quote lines and the JWT login read `SF_PROD_ID/SECRET`. `.env.example` and the README describe a single app. If the two point at different apps or users, document access and quote-line access can differ. Decide whether to collapse them.
2. **README says the token is cached in `.env`.** The code mints a fresh token on every call and caches nothing. The README line ("The cached token and its expiry are written back to `.env`") and `SALESFORCE_ACCESS_TOKEN` / `SALESFORCE_TOKEN_EXPIRES_AT` in `.env` are leftovers. `scripts/fetch_quote_lines.py` still checks for `SALESFORCE_ACCESS_TOKEN`.
3. **Old Asana references.** `ASANA_*` in `.env`, and Asana wording in `docs/plan/PLAN.md`, `docs/plan/README.md` and `docs/Compliance_Integrations.pptx` (which also lists Jira as "planned").
4. **`salesforce_metadata/` is not what the app reads.** It is a developer-org scaffold (`Deal__c`, `Quote__c`, `Quote_Line__c`, permission sets `Deal Review Data` and `Screenshot Bot Access`, ECAs `Deal_Review_Agent` and `Screenshot_Bot`). No app code references those objects. The app reads the CPQ objects (`SBQQ__*`) and `SP_Agreement_Sailpoint__c` in the full sandbox. The retrieved ECA policies also show **Client Credentials disabled**, unlike the setup doc, so they are not a copy of the production app.
5. **`Delivery Date` is the processing date**, not a date from the email. If an email is processed days after it was sent, the Jira Delivery Date and Period reflect when the poller handled it.
6. **Server-side Quote regex is stricter than the Salesforce query.** The email parser and request model require exactly six digits (`Q-123456`), while `quote_id()` in the SOQL builder accepts any `[A-Za-z]+-[0-9]+`. Harmless today because the routes validate first.
7. **Direct calls to `/purchase-acknowledge` create duplicates.** Only the poller has the duplicate guard.
8. **Jira failure still uploads documents.** SharePoint upload runs before the Jira error is raised. That is intentional, but it means a retry after a Jira failure re-uploads (harmless, files are replaced) and the poller's Jira check will not stop it because no issue exists yet.
9. **Mailbox scope.** Unless an Application Access Policy is set, `Mail.Read` (application) reads all mailboxes in the tenant.
10. **Jira token is personal.** It inherits everything the owning account can do. Prefer a dedicated service account with Browse Projects and Create Issues only.

**NetSuite doc**

11. The last line of `NETSUITE_DATA_FETCH_APPROACHES.md` ("Why Approach 3 over Approach 2") describes Approach 3 as doing a per-order SuiteQL lookup, but the Approach 3 section itself describes a second *saved search* and calls that step blocked. Pick one wording.
12. `docs/plan/PLAN.md` section 7 says NetSuite uses **OAuth 1.0a token-based auth**; the NetSuite doc says **OAuth 2.0 client credentials**. They conflict. The Compliance deck follows the OAuth 2.0 version.
13. The NetSuite doc lists `Log in using Access Tokens` as a needed permission, which is a token-based-auth permission, not an OAuth 2.0 one. Check with the NetSuite admin whether it is needed.
14. No NetSuite credentials exist. Integration user ownership has been open since 19 Oct 2026 (ITFINSYS-673).

**Plan items not built**

15. Everything in `docs/plan/PLAN.md` beyond workflow 1 is not implemented: Cloud Tasks queue, API Gateway with HMAC, amendment analysis of the signed quote, NetSuite enrichment, DRS review tabs, the $250k threshold, and resolving an annual tracker project by name. The current build is a simpler poller-plus-server design.

---

## Source map

| Topic | Files |
| --- | --- |
| Poller and mailbox rules | `app/poller.py`, `app/services/mailbox.py`, `app/integrations/mailbox/graph.py` |
| Email parsing | `app/services/purchase.py`, `app/schemas.py` |
| Routes | `app/routes/purchase.py`, `quote_lines.py`, `screenshot.py`, `pages.py` |
| Salesforce REST | `app/integrations/salesforce/{auth,client,http,soql,retrieval,documents,quote_lines}.py` |
| Salesforce screenshot | `app/integrations/salesforce/screenshot/{session,report,browser,capture,imaging,page_scripts,remote}.py` |
| Jira | `app/integrations/jira/{client,settings,tasks,lookup,errors}.py` |
| SharePoint | `app/integrations/sharepoint/{graph,client,layout}.py` |
| DRS workbook | `app/services/drs/{__init__,sheet,build,patch,image}.py` |
| Shared helpers | `app/core/{http,env,log,limits,origin}.py` |
| Salesforce setup | `docs/salesforce-screenshot-setup.md` |
| Access to the deployed service | `docs/access.md` |
| NetSuite approaches | `docs/NETSUITE_DATA_FETCH_APPROACHES.md` |
| Original design | `docs/plan/PLAN.md` |
