# Deal Review Agent: complete process walkthrough

| | |
| --- | --- |
| **Purpose** | One reference for how the Deal Review Agent works: the external systems it uses, how it connects to each one, the logic at every step, the objects it touches, and the scopes and permissions it needs. |
| **Audience** | Engineers who run or extend the agent, and IT, security and Salesforce, Jira, SharePoint and NetSuite admins who must grant or review access. |
| **Describes** | The code in `app/` as of commit `16c4830` (Jira replacing Asana), plus the planned NetSuite step. |
| **Status labels** | **Built**: in the code and used. **Planned**: designed, not built. **Unverified**: stated from documentation or inference, not checked against the live system. |

## Contents

1. [Overview](#1-overview)
2. [Architecture](#2-architecture)
3. [The process end to end](#3-the-process-end-to-end)
4. [External systems](#4-external-systems)
5. [Access, scopes and permissions](#5-access-scopes-and-permissions)
6. [Workflow 1a: Purchase Acknowledgement](#6-workflow-1a-purchase-acknowledgement)
7. [Workflow 1b: Quote lines, screenshot and Deal Review Sheet](#7-workflow-1b-quote-lines-screenshot-and-deal-review-sheet)
8. [Workflow 2: NetSuite enrichment (planned)](#8-workflow-2-netsuite-enrichment-planned)
9. [The agent's own API](#9-the-agents-own-api)
10. [Cross-cutting behaviour](#10-cross-cutting-behaviour)
11. [Operations](#11-operations)
12. [Known limitations, inconsistencies and open items](#12-known-limitations-inconsistencies-and-open-items)
13. [Appendices](#13-appendices)

---

## 1. Overview

### 1.1 What the agent does

The agent supports SailPoint's new-deal review. Nobody chats with it. It is started by an email or by a person entering a quote number, and it does the repetitive assembly work a Revenue Analyst used to do by hand across email, Jira, Salesforce and SharePoint.

| Workflow | Trigger | Output | Status |
| --- | --- | --- | --- |
| **1a. Purchase Acknowledgement** | A "Purchase Acknowledgement" email arrives in the shared mailbox | A Jira issue in the Deal Review Tracker, and the quote's PDFs copied from Salesforce to SharePoint | **Built** |
| **1b. Quote lines and Deal Review Sheet (DRS)** | A person enters a quote number on the web page, or calls the API | Quote lines from Salesforce, a time-stamped screenshot of the Salesforce report, and the DRS workbook in SharePoint | **Built** |
| **2. NetSuite enrichment** | A NetSuite sales order exists for the quote | TCV, customer size, SO/RMA/RA numbers and project codes written onto the deal task | **Planned**. Three approaches documented, none run against a live account |

### 1.2 Design principles

| Principle | What it means in practice |
| --- | --- |
| **Read-only on sources** | Salesforce, the mailbox and (planned) NetSuite are only read. Writes go only to Jira (create issue) and SharePoint (folders, files). |
| **Quote number is the key** | The form is `Q-123456`. It links the email, the Salesforce quote, the Jira issue and the DRS file name. |
| **No company data kept on the server** | PDFs and screenshots exist in memory for one request, then live only in SharePoint. See [10.5](#105-where-data-lives). |
| **Deterministic, no LLM** | Email parsing is a regex, document classification is title matching, the DRS is filled from a fixed column map. |
| **Never guess** | Ambiguous documents are reported and skipped. A cropped screenshot fails instead of being saved. A missing SharePoint root stops the write instead of defaulting to a live folder. |
| **Safe to retry** | Every outbound call goes through one retry helper that is careful not to repeat a create. |
| **Auditable** | One audit line per action, with no tokens, file contents or email bodies. |

### 1.3 Glossary

| Term | Meaning |
| --- | --- |
| **PA** | Purchase Acknowledgement email, sent by Salesforce when an opportunity closes. Subject: `<Account> - Purchase Acknowledgement for SailPoint Offerings` |
| **DRS** | Deal Review Sheet, an Excel workbook per deal. The agent fills its *SF Quote Extract* tab |
| **TAF** | Transaction Approval Form |
| **PO** | Purchase Order |
| **Fully executed quote** | The signed quote PDF |
| **Master agreement** | EULA, End User Agreement, SLA or SaaS Agreement for the account |
| **CPQ** | Salesforce CPQ, the quoting package. Its objects use the `SBQQ__` prefix |
| **SOQL** | Salesforce's query language |
| **ECA** | External Client App, the Salesforce object that holds the OAuth settings for the agent |
| **Integration user** | The one Salesforce user all Salesforce calls run as |
| **Entra app** | A Microsoft Entra ID (Azure AD) app registration used to call Microsoft Graph |
| **Graph** | Microsoft Graph API, used for both the mailbox and SharePoint |
| **SO / RMA / RA** | NetSuite Sales Order / Return Authorization / Revenue Arrangement |
| **TCV** | Total Contract Value |
| **SuiteQL** | NetSuite's SQL-like query language, exposed over REST |

---

## 2. Architecture

### 2.1 Components

```mermaid
flowchart LR
    subgraph Inputs
        MB[Shared mailbox<br/>Microsoft 365]
        UI[Web page<br/>or API caller]
    end

    subgraph Agent["Deal Review Agent"]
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
    POLL -->|has quote an issue already?| JIRA
    POLL -->|POST subject + body| API
    UI -->|POST quote number| API
    API -->|create issue| JIRA
    API -->|SOQL + file download| SF
    API --> SHOT -->|JWT login, open report| SF
    API -->|upload PDFs, DRS| SP
    NS -.->|workflow 2| API
```

| Component | Entry point | Job |
| --- | --- | --- |
| **Web server** | `python -m app.main` (FastAPI, uvicorn) | Serves the page and the two workflow endpoints. Does all Salesforce, Jira and SharePoint work. |
| **Poller** | `python -m app.poller` (or `--once`) | Reads the shared mailbox, filters, checks Jira for duplicates, POSTs each match to the server. Runs next to the server, not inside it. |
| **Screenshot browser** | Called from the server | Headless Chromium driven by Selenium. One at a time. |
| **Screenshot service** (optional) | `SERVICE_ROLE=screenshot` | A separate deployment that only takes screenshots. |
| **Front end** | `app/static/index.html` | Single page. Today it exposes only the quote-lines workflow. |

### 2.2 Deployment topologies

| Topology | How it runs | Notes |
| --- | --- | --- |
| **Local** | `python -m app.main` on `127.0.0.1:8000`, poller in a second terminal | Needs Python 3.12+, Chrome and chromedriver for screenshots. Secrets in a git-ignored `.env`. |
| **Docker** | `Dockerfile` (Chromium, chromedriver, `TZ=Asia/Kolkata`, port 8080, host `0.0.0.0`) | `Dockerfile.testenv` runs Chrome as a non-root user with Chrome's own sandbox on. |
| **Cloud Run, web service** | The image, **private** (no unauthenticated access) | Region `asia-south1`. Recommended: 2 GB memory, 2 CPUs, 300 s request timeout, concurrency 1. |
| **Cloud Run, poller job** | Same image, `python -m app.poller --once`, triggered by Cloud Scheduler every 5 minutes | Parallelism 1, task timeout shorter than the interval, `MAILBOX_LOOKBACK_MINUTES=8`, `MAILBOX_STATE_FILE=/tmp/mailbox_state.json`. |
| **Split services** (optional) | `SERVICE_ROLE=frontend` plus `SERVICE_ROLE=screenshot`, linked by `SCREENSHOT_SERVICE_URL` and a shared token | `frontend/Dockerfile` serves the static page from nginx. |

### 2.3 Code layout and dependency rule

```
routes  ->  services / integrations  ->  core / config
```

Integrations never import from routes.

| Package | Contents |
| --- | --- |
| `app/routes/` | HTTP only: parse, call a service, map errors to status codes |
| `app/services/` | Logic not tied to one system: `purchase.py` (email parsing), `mailbox.py` (poll and deliver), `drs/` (workbook build and patch) |
| `app/integrations/` | One package per external system: `salesforce/` (incl. `screenshot/`), `jira/`, `mailbox/`, `sharepoint/` |
| `app/core/` | `.env` reading, shared HTTP with retries, logging, rate limit, same-origin guard |
| `salesforce_metadata/` | An SFDX scaffold for a developer org. **Not read by the app** (see [12](#12-known-limitations-inconsistencies-and-open-items)) |

---

## 3. The process end to end

This is the whole journey of a deal through the built workflows, in order. Section numbers point to the detailed steps.

| # | Step | System | What happens | Output | Detail |
| --- | --- | --- | --- | --- | --- |
| 1 | Deal closes | Salesforce | Salesforce sends the PA email. The revenue team is BCC'd | Email in the shared mailbox | n/a |
| 2 | Read mail | Mailbox (Graph) | Poller reads Inbox mail received since its watermark | Candidate messages | [6.1](#61-the-poller-reads-the-mailbox) |
| 3 | Filter | Poller | Subject must end with the PA suffix, not be a reply or forward | Matching messages | [6.1](#61-the-poller-reads-the-mailbox) |
| 4 | Duplicate check | Jira | Does the quote already have an issue? | Send or skip | [6.2](#62-duplicate-guard) |
| 5 | Deliver | Agent server | Poller POSTs subject and body | HTTP result | [6.3](#63-deliver-to-the-server) |
| 6 | Parse | Agent server | Account name, quote number, delivery date, period | Task fields | [6.4](#64-the-server-parses-the-email) |
| 7a | Create task | Jira | Create a Deal Review issue | Issue key and URL | [6.5](#65-jira-issue-and-salesforce-documents-in-parallel) |
| 7b | Fetch documents | Salesforce | Find the quote, list its files and the account's agreements, download the PDFs | PDFs in memory | [6.5](#65-jira-issue-and-salesforce-documents-in-parallel) |
| 8 | Store documents | SharePoint | Upload PDFs to `<root>/<Customer>/New Deals/<YYYY.MM Month>/` | Files in SharePoint | [6.6](#66-upload-to-sharepoint) |
| 9 | Analyst requests quote lines | Web page / API | Enter the quote number | Request | [7](#7-workflow-1b-quote-lines-screenshot-and-deal-review-sheet) |
| 10 | Read quote lines | Salesforce | SOQL on quote lines | Line records | [7.1](#71-quote-lines-from-salesforce) |
| 11 | Screenshot | Salesforce UI | JWT login, open the *NDT - Quote Lines* report in headless Chrome, stamp it | Stamped PNG | [7.2](#72-screenshot) |
| 12 | Build or update DRS | SharePoint | Update the existing DRS tab, or create a new workbook | DRS file | [7.3](#73-deal-review-sheet-in-sharepoint) |
| 13 | (Planned) Enrich | NetSuite | Read SO data, write to the task | Enriched task | [8](#8-workflow-2-netsuite-enrichment-planned) |

---

## 4. External systems

Each system uses the same layout: what it is used for, how we connect, what we call, what objects it touches, what it needs, how it fails, and its limits.

### 4.1 Shared mailbox (Microsoft Graph, mail)

**Status:** Built. **Code:** `app/integrations/mailbox/graph.py`

| | |
| --- | --- |
| **Used for** | Reading Purchase Acknowledgement emails (workflow 1a trigger) |
| **Direction** | Read-only |
| **Connection** | OAuth 2.0 client credentials with an Entra app. No user signs in. |
| **Token** | `POST https://login.microsoftonline.com/<MAILBOX_TENANT_ID>/oauth2/v2.0/token`, `grant_type=client_credentials`, `scope=https://graph.microsoft.com/.default`. Cached in memory until 2 minutes before expiry. |
| **Read call** | `GET https://graph.microsoft.com/v1.0/users/<MAILBOX_ADDRESS>/mailFolders/inbox/messages` with `$filter=receivedDateTime ge <since>`, `$orderby=receivedDateTime asc`, `$select=id,internetMessageId,subject,body,receivedDateTime`, `$top=50`, following `@odata.nextLink`. Header `Prefer: outlook.body-content-type="text"` returns the body as plain text. |
| **Objects touched** | Messages in the **Inbox** folder of one mailbox: id, internet message id, subject, body, received time. Nothing is marked read, moved or deleted. |
| **Permission** | Microsoft Graph **`Mail.Read`**, type **Application**, admin consent granted. |
| **Recommended hardening** | An **Application Access Policy** limiting the app to this one mailbox. Without it `Mail.Read` (application) can read every mailbox in the tenant. The code does not enforce this. |
| **Settings** | `MAILBOX_TENANT_ID`, `MAILBOX_CLIENT_ID`, `MAILBOX_CLIENT_SECRET`, `MAILBOX_ADDRESS` |
| **Failure modes** | Token error (`Mailbox token request HTTP …`): wrong tenant, client id or secret. `Mailbox read HTTP 403`: permission not consented or blocked by an access policy (**Unverified** cause). A failed poll is logged and, with `--once`, exits with code 1. |
| **Limits** | The sender is never checked. The match is on subject only. Replies and forwards are excluded by prefix. |

This is a **separate Entra app** from the SharePoint one, even though `docs/plan/PLAN.md` proposed reusing one.

### 4.2 Salesforce, REST API (documents and quote lines)

**Status:** Built. **Code:** `app/integrations/salesforce/{auth,client,http,soql,retrieval,documents,quote_lines}.py`

| | |
| --- | --- |
| **Used for** | Finding the quote, listing and downloading its PDFs and the account's agreement PDFs, reading quote lines |
| **Direction** | Read-only |
| **Org** | `SALESFORCE_INSTANCE_URL`, an `https` My Domain URL. The setup doc targets the full sandbox `sailpoint--full.sandbox.my.salesforce.com`. |
| **Connection** | OAuth 2.0 **client credentials** on an **External Client App**, with **Run As** set to the integration user. |
| **Token** | `POST <instance>/services/oauth2/token` with `grant_type=client_credentials`, `client_id`, `client_secret`. **A new token is minted on every call. Nothing is cached.** |
| **Query** | `GET <instance>/services/data/v66.0/query?q=<SOQL>`, following `nextRecordsUrl`. Version from `SALESFORCE_API_VERSION` (default `v66.0`). |
| **File download** | Each file is downloaded by its content version id. The response must start with `%PDF`, otherwise it is rejected and logged. |
| **Retry** | One retry on HTTP 401 with a fresh token. Timeouts, 429 and 5xx are retried by the shared helper. |
| **Input safety** | The quote number is validated, then quoted as a SOQL literal (backslash and quote escaped) before use. |

**Two credential sets are in use.**

| Used for | Function | Variables |
| --- | --- | --- |
| Finding the quote, listing files, downloading PDFs (workflow 1a) | `pdf_access_token()` (marked `TEMPORARY` in code) | `SALESFORCE_CLIENT_ID`, `SALESFORCE_CLIENT_SECRET` |
| Quote lines (workflow 1b) | `access_token()` | `SF_PROD_ID`, `SF_PROD_SECRET` (falls back to `SALESFORCE_CLIENT_*`) |

Both are meant to resolve to the same integration user. See [section 12](#12-known-limitations-inconsistencies-and-open-items).

> **Known limitation: the integration user can see the links to the files but cannot download them.** With the integration user's current access, the `ContentDocumentLink` query works and returns each file's title, extension and version id, but the file download itself is not permitted. Listing and classifying the PDFs works. Getting the bytes does not. The code downloads with `pdf_access_token()`, so the PDF download depends on that credential set having access the integration user lacks. The setup doc's claim that read access to a Quote or Agreement is enough to open its files does not hold for this user. The cause has not been confirmed.

**Objects and fields read**

| Object (API name) | Fields read | Why |
| --- | --- | --- |
| Quote (`SBQQ__Quote__c`) | `Id`, `Name` (the quote number), `SBQQ__Account__c`, `SBQQ__Account__r.Name` | Resolve the quote and its account |
| Content Document Link (`ContentDocumentLink`) | `ContentDocument.Title`, `.FileExtension`, `.LatestPublishedVersionId`, filtered by `LinkedEntityId` | List files on a quote or an agreement |
| Content Version (file bytes) | Downloaded by version id | Get the PDF |
| Agreement SailPoint (`SP_Agreement_Sailpoint__c`) | `Id`, `Name`, filtered by `SP_Account__c` | Find the account's master agreements |
| Quote Line (`SBQQ__QuoteLine__c`) | `Id`, `Name`, `SBQQ__Quote__r.Name`, `SBQQ__Quote__r.SBQQ__Account__r.Name`, `SBQQ__ProductCode__c`, `SBQQ__ProductName__c`, `SBQQ__ProductFamily__c`, `SBQQ__Quantity__c`, `SBQQ__EffectiveStartDate__c`, `SBQQ__EffectiveEndDate__c`, `CurrencyIsoCode`, `SBQQ__ProratedListPrice__c`, `SBQQ__NetPrice__c`, `SBQQ__TotalDiscountRate__c`, `SBQQ__NetTotal__c`, plus `convertCurrency()` of the three price fields | DRS "SF Quote Extract" data |
| Account (`Account`) | `Name`, reached through the quote relationship | Customer name for folder and file names |

**Permissions required** (from `docs/salesforce-screenshot-setup.md`; the screenshot login in [4.3](#43-salesforce-lightning-ui-screenshot-login) uses the same user and app)

| Layer | Setting |
| --- | --- |
| **User** | License **Salesforce** (a Salesforce Integration license cannot open the report page). Profile **Minimum Access - Salesforce**. No role. **Not** "API Only User" (it blocks the report page). Currency **USD**, so "(converted)" columns come out in USD. Username unique and sent back exactly as Salesforce shows it. |
| **Permission set** `Deal Review Agent Access` | System: **API Enabled**, **Lightning Experience User**, **Run Reports**. Objects: **Read + View All Records** on `Account`, `SBQQ__Quote__c`, `SBQQ__QuoteLine__c`, `SP_Agreement_Sailpoint__c`. Nothing else: no Create, Edit, Delete or Modify All. View All is needed because the user has no role and owns none of these records. |
| **Field read** | Quote: `SBQQ__Account__c`. Quote Line: product code, name, family, quantity, start and end dates, prorated list price, net price, discount rate, net total. Agreement: `SP_Account__c`. |
| **Files** | The setup doc says no extra permission is needed. In practice the integration user can see the links but cannot download (see the callout above). Do **not** grant "Query All Files" as a shortcut. |
| **CPQ licence** | A Salesforce CPQ (`SBQQ`, `sbaa`) seat, if the org asks for one |
| **External Client App** | OAuth scopes **`api`**, **`web`**, **`refresh_token, offline_access`**. **Client Credentials flow on.** **JWT Bearer flow on** with `sf-jwt.crt` uploaded. "Issue JWT-based access tokens" **off**. Callback URL `https://localhost/callback` (required by the form, never used). Permitted Users **Admin approved users are pre-authorized**, with the permission set added to the app. **Run As** = integration user. IP Relaxation: relax IP restrictions. |
| **Network** | No Login IP Ranges on the user or profile, and no office-network restriction on the app, because Cloud Run calls from changing Google addresses. If "Lock sessions to the IP address from which they originated" is on, a fixed outbound IP (Cloud NAT) is needed. |

**Failure modes**

| Symptom | Likely cause |
| --- | --- |
| `user is not admin approved to access this app` | The permission set is assigned to the user but not added to the app's policies |
| Token request HTTP 400/401 | Wrong consumer key or secret, or Client Credentials flow not enabled |
| `Quote … was not found` | No `SBQQ__Quote__c` with that `Name`, or the user cannot see it |
| `matched multiple Salesforce records` | Duplicate quote names. Nothing is guessed |
| Quote found, links listed, download fails | The file-download limitation above |
| `ContentVersion … is not a PDF` | The response was not a PDF, usually an HTML error page |
| Quote lines empty | Quote has no lines, or Quote Line read access is missing |

### 4.3 Salesforce, Lightning UI (screenshot login)

**Status:** Built. **Code:** `app/integrations/salesforce/screenshot/{session,report,browser,capture,imaging,page_scripts}.py`

| | |
| --- | --- |
| **Used for** | A time-stamped picture of the *NDT - Quote Lines* report, as audit evidence in the DRS |
| **Direction** | Read-only (view a report) |
| **Why a second login** | The client-credentials token cannot open the Lightning UI. A browser session needs a **web-scoped** token. The same app and user are used. |
| **Step 1: sign a JWT** | PyJWT, `RS256`. Claims: `iss` = consumer key, `sub` = integration username, `aud` = audience, `exp` = now + 180 s. |
| **Audience** | For a sandbox host (contains `.sandbox.`) it tries `https://test.salesforce.com` first, then `https://login.salesforce.com`, `https://test.salesforce.com`, then the My Domain URL. Override with `SALESFORCE_JWT_AUDIENCE`. It moves on only on an "invalid assertion" or "audience" error. |
| **Step 2: exchange** | `POST <instance>/services/oauth2/token`, `grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer`, `assertion=<jwt>`. The returned token carries the **`web`** scope. |
| **Step 3: browser login** | `GET <instance>/secur/frontdoor.jsp?sid=<token>&retURL=<report path>`. This opens a Lightning session with no password. If Salesforce still asks for an identity-verification code, the capture aborts. |
| **Private key** | `SALESFORCE_JWT_PRIVATE_KEY`, else file `SALESFORCE_JWT_KEY_FILE`, else `certs/sf-jwt.key`. Only the public certificate `certs/sf-jwt.crt` is committed. |
| **Consumer key** | `SF_PROD_ID`, else `SALESFORCE_JWT_CLIENT_ID`, else `SALESFORCE_CLIENT_ID` |
| **Username** | `SALESFORCE_USERNAME`, which must be exactly the integration user's username |

**Objects touched**

| Object | How |
| --- | --- |
| `Report` | One SOQL query (`SELECT Id FROM Report WHERE … LIMIT 2`) with the web token, only when no report id is preset. Order of lookup: `SALESFORCE_SCREENSHOT_URL` (full URL, no lookup), `SALESFORCE_QUOTE_LINES_REPORT_ID`, `Name = SALESFORCE_QUOTE_LINES_REPORT_NAME`, then `DeveloperName = 'Quote_Lines'`. Exactly one match is required. |
| Report **NDT - Quote Lines**, folder **Financial Reports** | Opened at `/lightning/r/Report/<id>/view?fv0=<quote number>` |

**Report rules the code depends on**

| Rule | Why |
| --- | --- |
| The **first filter** is *Quote: Quote Number equals* | The quote is passed through `fv0`, which fills only the first filter. Another first filter shows the wrong data. |
| Show Me is **All quote lines**, Created Date is **All Time** | So no rows are hidden by default filters |
| The report renders **16 columns** | The capture fails rather than save a cropped picture (`EXPECTED_COLUMNS = 16`) |
| The report is shared with the integration user | Set on the **folder** (at least View), not in the permission set |
| The report keeps the name **NDT - Quote Lines** | It is looked up by name. A rename needs a settings change |
| `SALESFORCE_QUOTE_LINES_REPORT_NAME=NDT - Quote Lines` is set in production | Without it the code looks for developer name `Quote_Lines`, which in the sandbox is a **different** report |

**Failure modes**

| Symptom | Likely cause |
| --- | --- |
| `Salesforce rejected the screenshot JWT` | Wrong uploaded certificate, wrong consumer key, or the username is not exact |
| `Screenshot login is missing …` | A required setting or the private key is absent |
| `Expected one Salesforce report with …` | Name or developer name matches zero or several reports |
| `The Quote Lines report never rendered` | Missing Run Reports, folder not shared, or the user cannot read the report's object |
| Identity verification requested | The login was not the JWT web-scoped token |
| `Only N of 16 report columns visible` | The report changed, or the window could not be widened enough |
| HTTP 503 `screenshot service is busy` | Another capture held the single-browser lock for more than 120 s |

### 4.4 Jira Cloud

**Status:** Built. **Code:** `app/integrations/jira/{client,settings,tasks,lookup,errors}.py`

| | |
| --- | --- |
| **Used for** | Creating the Deal Review issue (workflow 1a), and checking whether a quote already has one (the poller's duplicate guard) |
| **Direction** | Read and create. Never edits, transitions or deletes. |
| **Connection** | HTTP Basic: `base64(JIRA_EMAIL:JIRA_API_TOKEN)`. The token is an Atlassian API token from id.atlassian.com. Everything is done as that account. |
| **Target** | Project `JIRA_PROJECT_KEY` (default `TDRT`), issue type `JIRA_ISSUE_TYPE` (default `Deal Review`), on `JIRA_BASE_URL` |

**Calls**

| Call | Purpose |
| --- | --- |
| `GET /rest/api/3/issue/createmeta/<project>/issuetypes` | Find the id of the `Deal Review` issue type |
| `GET /rest/api/3/issue/createmeta/<project>/issuetypes/<id>` | Read the create-screen fields (custom-field mode only). The type id and fields are cached for 10 minutes. |
| `POST /rest/api/2/issue` | Create the issue. v2 is used because it takes the description as plain text. |
| `POST /rest/api/3/search/jql` | Duplicate check by quote number (poller). Read-only, safe to repeat. |

**What an issue looks like**

| Field | Custom-field mode (default) | `JIRA_FIELD_MODE=builtin` |
| --- | --- | --- |
| Summary | Account name from the email subject, max 255 characters | same |
| Description | The email body | Email body, then Delivery Date, Period and Quote Number lines |
| Delivery Date | Custom field *Delivery Date* (date) | Built-in **Due date** |
| Period | Custom field *Period* (select, one option per month such as `DEC 2026`, case-insensitive) | Label such as `DEC-2026` |
| Quote Number | Custom field *Quote Number* (text) | Label such as `Q-127182` |

Custom fields are matched **by name**, so no field ids are configured. The `Deal Review` issue type's create screen must hold all three fields.

**Duplicate lookup.** In builtin mode the JQL checks `labels = "<quote>"`. In custom-field mode it runs a phrase search on the Quote Number field, then confirms the exact value in code. The quote is validated (`[A-Za-z0-9-]{1,40}`) before it enters JQL. Completed issues count. If Jira cannot be asked, an error is raised so a failure is never mistaken for "no issue".

**Permissions** (**Unverified** against the live project): **Browse Projects** (search, createmeta) and **Create Issues** on the tracker project. Nothing needs Edit, Transition or Delete. The token is a classic personal API token, so it carries everything its owner can do in Jira.

**Failure modes**

| Symptom | Cause |
| --- | --- |
| 404 `has no 'Deal Review' issue type` | Issue type missing from the project, or `JIRA_ISSUE_TYPE` wrong |
| 422 `is missing fields: …` | The create screen lacks Delivery Date, Period or Quote Number |
| 422 `has no option '…'` | The Period select lacks the month |
| 500 `Set JIRA_BASE_URL` / `Set JIRA_EMAIL and JIRA_API_TOKEN` | Settings absent |
| Jira 401/403 | Bad token, or the account lacks Create Issues |

### 4.5 SharePoint (Microsoft Graph, files)

**Status:** Built. **Code:** `app/integrations/sharepoint/{graph,client,layout}.py`

| | |
| --- | --- |
| **Used for** | Storing the quote PDFs and the DRS workbook |
| **Direction** | Read and write |
| **Connection** | OAuth 2.0 client credentials, a **separate** Entra app from the mailbox. If `SHAREPOINT_TENANT_ID` is empty, the tenant is found from the site host through the public `.well-known/openid-configuration` endpoint. Token cached in memory until 2 minutes before expiry. |
| **Site** | `SHAREPOINT_SITE` (for example `sailpoint.sharepoint.com/sites/Finance`) or `SHAREPOINT_SITE_URL` |
| **Library** | The drive named `SHAREPOINT_DRIVE_NAME` (default `Documents`) |
| **Root folder** | `SHAREPOINT_ROOT_PATH`. **No default on purpose**, so a missing value can never write into the live Finance folders. Test: `TEST - New Deal Review Agent`. Live: `Order Processing/2024 Invoices` (per `.env.example`). |

**Graph calls**

| Call | Purpose |
| --- | --- |
| `GET /sites/{host}:/{path}` | Resolve the site id |
| `GET /sites/{id}/drives` | Find the library |
| `GET /drives/{id}/root:/{path}` | Does a folder exist? |
| `POST /drives/{id}/root:/{parent}:/children` | Create a folder (`conflictBehavior=fail`; a 409 from a concurrent run is treated as "exists") |
| `PUT /drives/{id}/root:/{path}:/content?@microsoft.graph.conflictBehavior=replace` | Upload a file up to 4 MB |
| `POST …:/createUploadSession`, then chunked `PUT` to the returned URL | Upload larger files in 10 MiB chunks. The upload URL is pre-authorised, so no bearer token is sent to it. |
| `GET /drives/{id}/root:/{path}:/children?$top=200` | List a folder (find an existing DRS) |
| `GET /drives/{id}/items/{id}`, then GET of `@microsoft.graph.downloadUrl` | Download an existing DRS |

**Objects touched:** folders and files in the Finance document library, under the configured root only.

**Permission:** Microsoft Graph **`Sites.Selected`** (application), granted with **write** on the Finance site. `Sites.ReadWrite.All` is deliberately not used. The code never creates folders above the root: `ensure_folder` starts at the first segment after the pre-made root, because the app may only have been granted that root as a whole.

**Naming rules** (`layout.py`): names have characters SharePoint forbids replaced by a space (`" * : < > ? / \ | # % ~` and control characters), trailing dots and spaces removed, and are cut to 120 characters. Month folder: `2026.12 December`. DRS file: `DRS - M.DD.YYYY - <Customer> (MM.YYYY).xlsx`.

**Failure modes**

| Symptom | Cause |
| --- | --- |
| `Set SHAREPOINT_ROOT_PATH …` (500) | Root path unset. Intentional guard |
| `Finance site lookup: HTTP 403/404` | `Sites.Selected` grant missing or the site string wrong (**Unverified** cause) |
| `Drive 'Documents' not found on the site` | Wrong `SHAREPOINT_DRIVE_NAME` |
| `Folder … exists but is not a folder` | A file has the folder's name |
| `partial` upload status | One or more files failed after retries. Others still uploaded |

### 4.6 Google Cloud

**Status:** Built (hosting). **Code:** `app/services/mailbox.py` (identity token), `Dockerfile*`, `cloudbuild.testenv.yaml`

| Piece | Role |
| --- | --- |
| **Cloud Run, web service** | Runs the server. **Private**: a browser request without a Google login gets 403. Deployed at `https://deal-review-agent-236208394643.asia-south1.run.app`. |
| **Cloud Run job and Cloud Scheduler** | Run the poller every 5 minutes |
| **Identity token** | The poller asks the metadata server (`metadata.google.internal`) for an ID token whose audience is the web service address and sends it as `Authorization: Bearer`. Off Google Cloud, no token is available and the call goes without one (logged as a warning). |
| **IAM** | The poller job's service account needs **`roles/run.invoker`** on the web service. Humans use `gcloud auth print-identity-token` or `gcloud run services proxy deal-review-agent --region asia-south1 --port 8080`. |
| **Secret Manager** | Holds client secrets and the JWT private key. Never baked into the image. |
| **Cloud Build** | `cloudbuild.testenv.yaml` builds the test image from `Dockerfile.testenv` |

### 4.7 NetSuite

**Status:** Planned. No credentials, variables or code exist. See [section 8](#8-workflow-2-netsuite-enrichment-planned).

---

## 5. Access, scopes and permissions

### 5.1 Scope and permission matrix

| System | Credential | Grant or scope | Type | Reads | Writes |
| --- | --- | --- | --- | --- | --- |
| Microsoft Graph, mail | Entra app `MAILBOX_*` | **`Mail.Read`** | Application, admin-consented | Inbox of one mailbox | Nothing |
| Microsoft Graph, SharePoint | Entra app `SHAREPOINT_*` | **`Sites.Selected`**, write on the Finance site | Application | Folders and files under the root | Folders and files under the root |
| Salesforce, REST | External Client App, client credentials | OAuth scopes `api`, `web`, `refresh_token/offline_access` | OAuth | Quote, Quote Line, Account, Agreement SailPoint, ContentDocumentLink, Report | Nothing |
| Salesforce, UI | Same app, JWT bearer, certificate `sf-jwt.crt` | `web` | OAuth | The *NDT - Quote Lines* report | Nothing |
| Salesforce, user | Permission set `Deal Review Agent Access` | API Enabled, Lightning Experience User, Run Reports, Read + View All on 4 objects, field read | User permissions | as above | Nothing |
| Salesforce, folder | Report folder share | View on **Financial Reports** | Sharing | The report | Nothing |
| Jira Cloud | API token for a service account | Browse Projects, Create Issues on the tracker project | Basic auth | Issue types, create metadata, issues by JQL | Creates issues |
| Google Cloud | Poller job service account | `roles/run.invoker` on the web service | IAM | n/a | n/a |
| NetSuite (planned) | Integration record and read-only role | See [section 8](#8-workflow-2-netsuite-enrichment-planned) | OAuth 2.0 | Sales orders and related records | Nothing |

### 5.2 Object access matrix

Every external object the agent touches, with the operation and where it happens.

| System | Object | Operation | Workflow and step |
| --- | --- | --- | --- |
| Mailbox | Inbox messages | Read | 1a, [6.1](#61-the-poller-reads-the-mailbox) |
| Jira | Deal Review Tracker issues | Search by quote number | 1a, [6.2](#62-duplicate-guard) |
| Jira | Project issue types and create metadata | Read | 1a, [6.5](#65-jira-issue-and-salesforce-documents-in-parallel) |
| Jira | `Deal Review` issue | **Create** | 1a, [6.5](#65-jira-issue-and-salesforce-documents-in-parallel) |
| Salesforce | `SBQQ__Quote__c` | Read | 1a [6.5](#65-jira-issue-and-salesforce-documents-in-parallel) |
| Salesforce | `Account` (name via the quote) | Read | 1a, 1b |
| Salesforce | `ContentDocumentLink`, files | Read (list), download | 1a [6.5](#65-jira-issue-and-salesforce-documents-in-parallel) |
| Salesforce | `SP_Agreement_Sailpoint__c` | Read | 1a [6.5](#65-jira-issue-and-salesforce-documents-in-parallel) |
| Salesforce | `SBQQ__QuoteLine__c` | Read | 1b [7.1](#71-quote-lines-from-salesforce) |
| Salesforce | `Report` | Read (id lookup) | 1b [7.2](#72-screenshot) |
| Salesforce | Report *NDT - Quote Lines* | View in UI | 1b [7.2](#72-screenshot) |
| SharePoint | Customer / New Deals / month folders | Create, list | 1a, 1b |
| SharePoint | Quote PDFs | **Upload** (replace) | 1a [6.6](#66-upload-to-sharepoint) |
| SharePoint | DRS `.xlsx` | List, download, **upload** (replace) | 1b [7.3](#73-deal-review-sheet-in-sharepoint) |
| NetSuite (planned) | Sales Order, Return Authorization, Revenue Arrangement, line items, customer, currency | Read | 2 |

### 5.3 Least-privilege review

| Area | Current state | Recommendation |
| --- | --- | --- |
| Mailbox | `Mail.Read` (application) is tenant-wide unless limited | Apply an **Application Access Policy** to the one mailbox |
| SharePoint | `Sites.Selected`, write on one site, root path required | Good. Keep the root grant as narrow as the root folder |
| Salesforce | Read-only permission set, no Create/Edit/Delete/Modify All, no Query All Files | Good. Resolve the file-download limitation without widening to "Query All Files" |
| Salesforce | Two credential sets, one marked `TEMPORARY` | Collapse to one app and user once downloads work |
| Jira | A personal API token inherits all of its owner's rights | Use a **service account** with only Browse Projects and Create Issues. Workflow 2 will additionally need Edit Issues |
| Secrets | Local `.env` holds live secrets (git-ignored) | Use Secret Manager outside local work. Rotate anything that has been shared |
| Service access | Cloud Run is private. The same-origin guard does not apply to calls without an `Origin` header | Rely on Cloud Run IAM for non-browser callers |

### 5.4 Credential inventory

| Secret | Variables | Where it should live |
| --- | --- | --- |
| Salesforce app (documents) | `SALESFORCE_CLIENT_ID`, `SALESFORCE_CLIENT_SECRET` | Secret Manager (Cloud Run), `.env` (local) |
| Salesforce app (quote lines, JWT) | `SF_PROD_ID`, `SF_PROD_SECRET` | same |
| Salesforce JWT private key | `SALESFORCE_JWT_PRIVATE_KEY`, `SALESFORCE_JWT_KEY_FILE` or `certs/sf-jwt.key` | Secret Manager. Never committed |
| Jira | `JIRA_EMAIL`, `JIRA_API_TOKEN` | same |
| SharePoint Entra app | `SHAREPOINT_CLIENT_ID`, `SHAREPOINT_CLIENT_SECRET` | same |
| Mailbox Entra app | `MAILBOX_CLIENT_ID`, `MAILBOX_CLIENT_SECRET` | same |
| Screenshot service token | `SCREENSHOT_SERVICE_TOKEN` | same |

---

## 6. Workflow 1a: Purchase Acknowledgement

**Entry point:** the poller, then `POST /purchase-acknowledge` (alias `/purchase-acknowledgement`).

```mermaid
sequenceDiagram
    autonumber
    participant MB as Shared mailbox
    participant P as Poller
    participant J as Jira
    participant S as Server
    participant SF as Salesforce
    participant SP as SharePoint

    P->>MB: Graph: inbox messages since watermark
    P->>P: Subject rule, not already handled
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

### 6.1 The poller reads the mailbox

`app/poller.py`, `app/services/mailbox.py`. Runs every `MAILBOX_POLL_SECONDS` (default 60, minimum 10), or once with `--once`.

1. Load `mailbox_state.json`: the watermark `since`, handled message ids `done`, retry counters `attempts`.
2. **First run, no state:** start at "now", or `MAILBOX_LOOKBACK_MINUTES` ago. The existing backlog is never turned into tasks.
3. Read Inbox messages received at or after `since`, oldest first.
4. Apply the **subject rule** (the same rule the server enforces):

   | Check | Rule |
   | --- | --- |
   | Suffix | Trimmed subject **ends with** ` - Purchase Acknowledgement for SailPoint Offerings` |
   | Account name | Non-empty text before the suffix |
   | Not a reply | Does **not** start with `RE:`, `FW:` or `FWD:` (case-insensitive) |
   | Case | The suffix match is case-sensitive |
   | Sender | **Not checked**. The revenue team is BCC'd, so recipient checks would not work either |

5. Skip messages already in `done` (keyed by `internetMessageId`, else message id).

### 6.2 Duplicate guard

The server creates a **new** Jira issue on every call, so the poller guards twice.

| Guard | Behaviour |
| --- | --- |
| **Jira check (the authority)** | If the body has exactly one `Q-######`, search the tracker for an issue with that Quote Number (done issues count). Found: skip and log. Jira unreachable: **wait**, never send unchecked. No or several quote numbers: skip the check and let the server reject it. |
| **`mailbox_state.json`** | Records what was sent, saved after every delivery so a crash cannot resend |

### 6.3 Deliver to the server

`POST <PURCHASE_ACK_URL>` with JSON `{"subject", "body"}`, 300 s timeout. For `https://` addresses a Google identity token is attached ([4.6](#46-google-cloud)).

| Outcome | Meaning | Poller action |
| --- | --- | --- |
| 2xx | Done | Mark **sent** |
| Quote already in Jira | n/a | Mark **skipped** |
| 4xx other than 401/403 (for example 422) | The email itself is wrong | Log error, **drop**, no retry |
| 429, 5xx, server unreachable | Transient | **Retry** on later polls, up to 3 attempts, then drop |
| 401, 403 | Our credentials refused | **Wait** and retry with no limit |
| No answer in 5 minutes | The task may already exist | **Drop**. Check Jira before resending |
| Jira check failed | Not the email's fault | **Wait** and retry with no limit |

The watermark advances only past messages that reached a final outcome, so a `retry` or `wait` message is seen again on the next poll.

### 6.4 The server parses the email

`app/services/purchase.py` (a regex, no LLM). Request limits: subject up to 300 characters, body up to 50,000, both non-blank, whole request up to 256 KB.

| Field | Rule |
| --- | --- |
| Task name | Subject with the suffix removed |
| Quote number | The body must contain **exactly one distinct** match of `\bQ-[0-9]{6}\b`, otherwise HTTP 422 |
| Description | The email body, unchanged |
| Delivery date | **Today**, the date of processing |
| Period | `Mon YYYY` of today, for example `Dec 2026` |

### 6.5 Jira issue and Salesforce documents, in parallel

The route runs both at once. One failing does not stop the other.

**Jira** ([4.4](#44-jira-cloud)): resolve the issue type id (cached), build the fields, `POST /rest/api/2/issue`. A create is only resent if Jira cannot have acted on it.

**Salesforce documents** (`retrieval.py`):

1. SOQL: find the quote by `Name`. Zero or several matches: report an error and stop.
2. Record the quote Id, account Id and account name.
3. SOQL: `ContentDocumentLink` rows for the quote. Classify each file **by title** (lower-cased, punctuation collapsed):

   | Kind | Title contains |
   | --- | --- |
   | `purchase_order` | "purchase order", or the word `po` |
   | `transaction_approval_form` | "transaction approval", or the word `taf` |
   | `fully_executed_quote` | "fully executed", "completed", or the word `fe` |

   One title can satisfy more than one kind.
4. If the quote has an account: SOQL for its `SP_Agreement_Sailpoint__c` records. Keep those whose **Name** contains "end user agreement", "saas agreement", or the words `eula` or `sla`. For each, list its linked files and take every **PDF** as `master_agreement`.
5. Choose documents:
   - `master_agreement`: **all** PDFs found are kept.
   - The other three: exactly one match is used. **Two or more different files are marked `ambiguous` and skipped**. None is `missing`.
6. Download the distinct file versions in parallel. A response that is not a PDF fails that file. *Subject to the file-download limitation in [4.2](#42-salesforce-rest-api-documents-and-quote-lines).*
7. Name each file `Q-123456 <safe title>.pdf`, adding ` (2)`, ` (3)` for clashes.

**Report status:** `success` when all four kinds are found, `partial` when some are, `error` when none are or the quote is missing. Each kind carries its own status: `found`, `missing`, `ambiguous` or `error`.

### 6.6 Upload to SharePoint

Runs after both branches finish, **even if Jira failed**, so the documents are not lost.

- **Skipped** if SharePoint is not configured (the PDFs are then kept nowhere), or there are no files or no account name.
- Folder: `<SHAREPOINT_ROOT_PATH>/<Customer>/New Deals/<YYYY.MM Month>/`, for example `…/Fidelity Investments/New Deals/2026.12 December/`.
- Missing folders below the root are created. Same-named files are **replaced**, so re-runs are safe.
- Each file uploads on its own. A failure goes into `failed` and the rest continue.
- Status: `uploaded`, `partial` or `error` (every file failed). The in-memory bytes are cleared afterwards.

### 6.7 Response

HTTP 200 with the task fields, `jira_key`, `jira_url` and a `documents` block (status per kind, file names, SharePoint outcome and folder URL). If Jira failed, the route returns the Jira error status with the documents block attached, so the document outcome is still visible.

---

## 7. Workflow 1b: Quote lines, screenshot and Deal Review Sheet

**Entry point:** the web page, or `POST /quote-lines-drs` with `{"quote_number": "Q-127182"}` (must match `^Q-[0-9]{6}$`). Rate limit 6 per minute.

```mermaid
flowchart TD
    A[POST /quote-lines-drs] --> B[SOQL: quote lines<br/>client-credentials token]
    B -->|error| X1[502 with reference id]
    B --> D[Wait for browser lock<br/>max 120 s, else 503]
    D --> E[JWT bearer login: web token]
    E --> F[Resolve Report id<br/>SOQL on Report]
    F --> G[Chrome: frontdoor.jsp, then<br/>Quote Lines report, fv0 = quote]
    G --> H[Wait for Total Records tile,<br/>table settled, 16 columns visible]
    H --> I[PNG screenshot, stamp time + URL]
    I --> J{SharePoint configured<br/>and lines exist?}
    J -->|yes| K[Find existing DRS for customer<br/>and order-start month]
    K -->|found| L[Patch SF Quote Extract tab,<br/>upload, replace]
    K -->|none| M[Build new workbook,<br/>upload to New Deals/month]
    J -->|no| N[Skip DRS]
    L --> R[Return lines + PNG base64 + DRS result]
    M --> R
    N --> R
```

### 7.1 Quote lines from Salesforce

`fetch_quote_lines` runs one SOQL query on `SBQQ__QuoteLine__c` where `SBQQ__Quote__r.Name` equals the quote, with the client-credentials token. The three price fields also come back converted into the integration user's currency (USD) using `convertCurrency()`. A failure returns 502 with a reference id. The real error is only in the server log.

### 7.2 Screenshot

Only one headless Chrome runs at a time. Others wait up to 120 s, then get HTTP 503. If `SCREENSHOT_SERVICE_URL` is set, the work goes to a separate screenshot service ([10.6](#106-optional-split-front-end-and-screenshot-service)).

| # | Step | Detail |
| --- | --- | --- |
| 1 | **Login** | JWT bearer web token ([4.3](#43-salesforce-lightning-ui-screenshot-login)) |
| 2 | **Find the report** | Report id from settings, or one SOQL lookup on `Report` |
| 3 | **Start Chrome** | Headless, throwaway profile directory in the temp folder, window 2500 px wide for a report |
| 4 | **Open** | `frontdoor.jsp?sid=<token>&retURL=/lightning/r/Report/<id>/view?fv0=<quote>` |
| 5 | **Wait for the report** | Up to 30 s for a Lightning page, up to 60 s for the "Total Records" tile (found through shadow DOM and iframes). An identity-verification page aborts with a clear error. |
| 6 | **Settle** | Wait for the table height to stop changing, size the window to the table, dismiss in-app guidance pop-ups, widen the window until nothing is cut off on the right |
| 7 | **Check completeness** | All **16** columns must be fully visible. If not, the request fails rather than save a cropped picture |
| 8 | **Capture** | PNG, with the time recorded using the server's timezone offset (the image sets `TZ=Asia/Kolkata`) |
| 9 | **Stamp** | A dark bar above the image: "Screenshot taken <time>" and the page URL. The `sid` parameter is stripped from the URL so the session token is never shown or stored |
| 10 | **Clean up** | Chrome quits and the profile folder is deleted. A failed capture is **not** saved as an image because it would show company data |

The screenshot is not retried: it takes about a minute and a failure is usually a report problem, not a network blip.

### 7.3 Deal Review Sheet in SharePoint

`app/services/drs/`. Skipped (and reported as skipped) if SharePoint is not configured or the quote has no lines. The route **never fails because of the DRS**: lines and screenshot are still returned and the error is reported in the `drs` block.

1. **Inputs.** Customer = the first `SBQQ__Quote__r.SBQQ__Account__r.Name` found. Order start = the earliest `SBQQ__EffectiveStartDate__c`. Both are required.
2. **Look for an existing DRS.** Search every month folder under `<root>/<Customer>/New Deals/` (newest first) for a file named `DRS - <date> - <Customer> (<MM.YYYY of order start>).xlsx`.
3. **If found, update in place.** The workbook is downloaded and edited as a zip package. Only the *SF Quote Extract* tab XML, its screenshot image and a "recalculate on open" flag change. Everything else is copied untouched, because analysts paste NetSuite extracts of 100+ MB into the same file, which a normal spreadsheet library cannot load quickly or save without loss.
   - Rows from row 7 down are rewritten in **columns B to W**, mapped from the quote-line fields by `app/services/drs/sheet.py`.
   - Column A (analyst category lookup) and anything right of W are kept.
   - Column styles come from the first existing data row, so dates and money keep their formats.
   - The screenshot is replaced and re-anchored one row below the last line, scaled to at most 1600 px wide.
   - The file is uploaded to the same folder with replace.
4. **If not found, create one.** `openpyxl` builds a workbook with only the SF Quote Extract tab: instruction text, the report URL as a hyperlink in `F1`, line count and sum formulas, header row 6, data from row 7, the screenshot below. It goes to `<root>/<Customer>/New Deals/<YYYY.MM Month of today>/` as `DRS - M.DD.YYYY - <Customer> (MM.YYYY).xlsx`.

**Column map of the SF Quote Extract tab**

| Column | Header | Source |
| --- | --- | --- |
| B | Quote Number | `SBQQ__Quote__r.Name` |
| C | Line Name | `Name` |
| D | Product Code | `SBQQ__ProductCode__c` |
| E | Product Name | `SBQQ__ProductName__c` |
| F | Product Family | `SBQQ__ProductFamily__c` |
| G | Quantity | `SBQQ__Quantity__c` |
| H, I | Effective Start / End Date | `SBQQ__EffectiveStartDate__c`, `SBQQ__EffectiveEndDate__c` |
| J, K | Prorated List Price Currency, amount | `CurrencyIsoCode`, `SBQQ__ProratedListPrice__c` |
| L, M | Prorated List Price (converted) Currency, amount | `USD`, `ProratedListPriceConverted` |
| N, O | Net Unit Price Currency, amount | `CurrencyIsoCode`, `SBQQ__NetPrice__c` |
| P, Q | Net Unit Price (converted) Currency, amount | `USD`, `NetUnitPriceConverted` |
| R | Total Discount (%) | `SBQQ__TotalDiscountRate__c` |
| S, T | Net Total Currency, amount | `CurrencyIsoCode`, `SBQQ__NetTotal__c` |
| U, V | Net Total (converted) Currency, amount | `USD`, `NetTotalConverted` |
| W | Currency | `CurrencyIsoCode` |

### 7.4 Response

The lines, the stamped PNG as base64 (nothing stored server-side), the capture time, the report URL (without a session token) and the `drs` result: `created`, `updated`, `skipped` or `error`, with file name, folder and SharePoint URL.

---

## 8. Workflow 2: NetSuite enrichment (planned)

**Status:** design only. No NetSuite credentials, variables or code exist in the repo. Full query text, caveats and sources are in [NETSUITE_DATA_FETCH_APPROACHES.md](NETSUITE_DATA_FETCH_APPROACHES.md). This section explains the logic of each approach.

**Goal.** For a quote's sales order, read TCV, deal size, currency, term, customer size, SO number, RMA number, RA number and project codes, and write them onto the deal task. The task is matched by quote number. The Jira lookup already exists. **Writing to an existing issue does not**: only create exists today.

### 8.1 What all three approaches share

| | |
| --- | --- |
| **Endpoint family** | `https://<ACCOUNT_ID>.suitetalk.api.netsuite.com/services/rest/…` |
| **Authentication** | OAuth 2.0 client credentials through a NetSuite integration user. Bearer token valid 60 minutes, so it must be refreshed. |
| **Setup** | An integration record under **Setup > Integration**, tied to a role |
| **Role permissions** | REST Web Services, Log in using Access Tokens, SuiteAnalytics Workbook, plus **view** on Transactions (Sales Order, Return Authorization, Revenue Arrangement), Customers and the custom fields used. SuiteQL follows Workbook restrictions, so an under-scoped role silently returns **fewer rows, not an error**. |
| **Paging** | `limit` up to 1000, `offset` a multiple of `limit`, follow `hasMore`. SuiteQL returns at most 100,000 rows. |
| **Concurrency** | One account-wide pool shared by SOAP, REST and RESTlets. Over the limit returns HTTP 429 `CONCURRENCY_LIMIT_EXCEEDED`. Fetch one page at a time and back off exponentially. |
| **Access level** | Read-only |

**Unverified: NetSuite OAuth mechanics.** As far as I know, NetSuite's machine-to-machine client credentials flow signs a certificate-based client assertion rather than sending a plain client secret, and the REST scope is `rest_webservices`. The existing doc does not specify this, and `docs/plan/PLAN.md` says OAuth 1.0a token-based auth instead. Confirm with the NetSuite admin when the integration record is created.

### 8.2 Approach 1: SuiteQL over REST

| | |
| --- | --- |
| **Endpoint** | `POST /services/rest/query/v1/suiteql?limit=1000&offset=0`, header `Prefer: transient`, JSON body `{"q": "<SQL>", "params": [...]}` |
| **Logic** | **Stage 1, discover:** sales orders with `type = 'SalesOrd'`, status `A` (Pending Approval) or `B` (Pending Fulfillment), `lastmodifieddate > <watermark>`, ordered by `lastmodifieddate, id`. **Stage 2, detail:** one query per order (`WHERE t.id = ?`) joining currency, customer, the RMA, the Revenue Arrangement and the order lines. |
| **Watermark** | Highest `lastmodifieddate` seen minus a small overlap (for example 2 minutes), then dedupe on internal id |
| **Objects** | `transaction` (Sales Order, Return Authorization `RtnAuth`, Revenue Arrangement `RevArrng`), `transactionline`, `customer`, `currency` |
| **Join rules** | RMA by document number `<SO tranid>_RMA` (a naming convention, so an order may have zero or several). RA by `createdfrom = sales order id`. |
| **Strength** | Full runtime control: any filter, watermark or bind parameter, direct joins in one query, query kept in version control |
| **Risk** | Custom field names (`custbody_tcv`, `custbody_deal_size`, `custbody_term`, `custentity_customer_size`, `custcol_project_code`) are **guesses**. One wrong name rejects the whole query. Verify with `GET /services/rest/record/v1/metadata-catalog/<record>` (header `Accept: application/schema+json`) for `salesorder`, `customer`, `returnAuthorization`, `revenueArrangement`. |

### 8.3 Approach 2: saved search through REST

| | |
| --- | --- |
| **Endpoint** | `GET /services/rest/query/v1/savedsearch/<id>/result`, where `<id>` is a script id such as `customsearch_deal_review_so_daily` or the numeric internal id. `GET …/savedsearch` lists searches visible to the role. No body, no `Prefer` header. |
| **Logic** | A NetSuite admin builds a saved search in the UI (Lists > Search > Saved Searches > Transaction): type Sales Order, Main Line true, a Date Created window, an optional status filter, and the output columns. The agent only **runs** it and reads `items`, `count`, `offset`, `totalResults`, `hasMore`. |
| **Limitation** | REST **cannot override a saved search's criteria, filters or sorting**, so there is no runtime watermark. The window is baked into the search, the poller runs on a schedule and dedupes on internal id. |
| **Extra permission** | The search must be **shared with the integration role**, otherwise it is invisible and cannot run |
| **Gaps** | Main Line = true blanks line-level columns such as project code. The RMA join needs its own search. The RA number may not be reachable from a transaction search. |
| **Strength** | The NetSuite team owns the definition and picks real field names in the UI, so no name guessing in code |
| **Risk** | Anyone editing the search silently changes what the agent receives |

### 8.4 Approach 3: multi-saved-search pipeline

| | |
| --- | --- |
| **Logic** | **Saved search A** discovers sales orders created on a day. Each internal id is **deduped and queued**. A worker takes **one id at a time** and runs **saved search B** for the detail fields. The result is written onto the task, matched by quote number. |
| **Objects** | As Approach 2, plus a queue (table or message queue) of internal ids |
| **Open blocker** | Saved search B cannot receive a sales order id at run time, for the same reason as Approach 2. Dataset execution has the same limit. As described, the per-order step cannot work. |
| **Workarounds** | (a) B returns the whole window and the worker filters locally, which collapses into one big search. (b) Use SuiteQL for the detail step. (c) A SuiteScript **RESTlet** that loads B and adds an id filter, needing SuiteScript, a deployment and its own permissions. (d) One saved search per order, which is impractical. |
| **Dedupe** | By internal id, not document number. Decide whether a modified order is reprocessed. |

### 8.5 Comparison

| | 1. SuiteQL | 2. Saved search | 3. Pipeline |
| --- | --- | --- | --- |
| Query lives in | Agent code | NetSuite UI | NetSuite UI (two searches) |
| Runtime filter or watermark | Yes | No | No |
| Per-order lookup | Native | No | **Blocked** without a workaround |
| Joins (RMA, RA, project) | Direct | Limited | Limited, likely several searches |
| Field-name risk | High until verified | Low | Low |
| API calls per run | Few | Few | Most |
| Status | Queries drafted | Described | Described, open blocker |

The closing line of the NetSuite doc recommends Approach 3 because it can use SuiteQL with a bind parameter for the detail step. Its own body concludes that Approach 3 *as described* is blocked and that the simplest working variant is **saved search A for discovery plus SuiteQL for detail**. See [section 12](#12-known-limitations-inconsistencies-and-open-items).

### 8.6 What workflow 2 still needs from the existing system

- A Jira **update** call (`PUT /rest/api/3/issue/<key>`), which needs **Edit Issues** permission on the Jira account.
- A decision on which Jira fields hold TCV, deal size, term and the other values. `builtin` mode only has the description and labels.
- How the quote number is stored on the NetSuite sales order, to match it to the task.
- A trigger. The plan relies on a SuiteScript on sales order creation, and has no hook yet for the Revenue Arrangement (open question 18 in `docs/plan/PLAN.md`).

---

## 9. The agent's own API

Interactive docs are served at `/docs`.

| Method and path | Purpose | Request body | Success response |
| --- | --- | --- | --- |
| `GET /` | Front end page | n/a | HTML with `nosniff` and `X-Frame-Options: DENY` |
| `POST /purchase-acknowledge` (alias `/purchase-acknowledgement`) | Workflow 1a | `{"subject", "body"}` | `task_name`, `description`, `delivery_date`, `period`, `quote_number`, `jira_key`, `jira_url`, `documents` |
| `POST /quote-lines-drs` | Workflow 1b | `{"quote_number": "Q-123456"}` | `quote_number`, `record_count`, `records`, `screenshot_taken_at`, `screenshot_png_base64`, `page_url`, `drs` |
| `POST /screenshot` | Screenshot service only (`SERVICE_ROLE=screenshot` or `all`) | `{"quote_number"}` plus `Authorization: Bearer <SCREENSHOT_SERVICE_TOKEN>` | `taken_at`, `page_url`, `png_base64` |

**Status codes**

| Code | When |
| --- | --- |
| 200 | Success |
| 400 / 413 | Bad `content-length` / body over 256 KB |
| 401 | Screenshot service token missing or wrong |
| 403 | Cross-origin or cross-site browser request. Also Cloud Run IAM when not signed in |
| 422 | Validation: bad subject suffix, not exactly one quote number, bad quote format |
| 429 | Rate limit: 30 per minute (purchase), 6 per minute (quote lines) |
| 502 | Salesforce, screenshot or Jira failure. The body has a reference id, not the raw error |
| 503 | Screenshot browser busy for over 120 s |

A `purchase-acknowledge` request that fails on Jira returns the Jira status (or 502) with `{"error", "documents"}`. A `quote-lines-drs` screenshot failure returns 502 with the quote lines still included.

---

## 10. Cross-cutting behaviour

### 10.1 Retries (`app/core/http.py`)

Every outbound call (Salesforce, Jira, SharePoint, Graph, the screenshot service) goes through `fetch`, because nothing is stored locally to resend from.

| Rule | Detail |
| --- | --- |
| Retried | Timeouts, dropped connections, HTTP 408, 429, 500, 502, 503, 504 |
| Backoff | Exponential from 1 s with jitter. `Retry-After` is honoured. Maximum single wait 30 s |
| Limits | `HTTP_RETRY_ATTEMPTS` (default 3 tries in total), `HTTP_RETRY_BUDGET_SECONDS` (default 60) |
| **Creates are protected** | A request that creates something is only resent when the server cannot have acted: HTTP 429/503, or a connection never made. A Jira `POST /issue` is therefore safe. |
| Never retried | A bad TLS certificate, and the screenshot itself |

### 10.2 Request protection (`app/core`)

| Control | Behaviour |
| --- | --- |
| Same-origin guard | Cross-origin and cross-site browser requests get 403, except trusted origins (`localhost:8080`, `127.0.0.1:8080` and `FRONTEND_ORIGIN`). Calls with no `Origin` header (curl, the poller) pass this layer and depend on Cloud Run IAM. |
| Body limit | 256 KB |
| Rate limit | Sliding window per route: 30 per minute purchase, 6 per minute quote lines. `RATE_LIMIT_PURCHASE`, `RATE_LIMIT_QUOTE_LINES`, `0` disables |
| Error hygiene | Callers see `"<label> (ref abcd1234)"`. The real error and reference go only to the server log |
| Log hygiene | Control characters are stripped so user text cannot forge log lines |
| Input hygiene | Quote numbers validated before SOQL or JQL, and quoted as literals |

### 10.3 Logging and audit

| Log | Content | Location |
| --- | --- | --- |
| **Audit log** | One line per action: `[INFO][2026-12-18:12:06:18]: …`. Quote numbers, customer names, document titles, statuses. Never file contents, tokens or email bodies | stdout and `audit-logs.txt` |
| **Salesforce error log** | Truncated error responses with `access_token`, `client_secret`, `refresh_token`, `sid` redacted | `error-logs.txt` |
| **Server log** | Warnings, errors and the real detail behind each reference id | stdout. `LOG_LEVEL=DEBUG` also logs SOQL and file titles |

### 10.4 Idempotency

| Step | Safe to repeat? | Why |
| --- | --- | --- |
| Poller to server | Yes | Jira check before sending, plus the state file |
| `POST /purchase-acknowledge` called directly | **No** | Every call creates a new Jira issue |
| SharePoint upload | Yes | `conflictBehavior=replace` |
| Folder creation | Yes | 409 treated as exists |
| DRS update | Yes | Finds the existing file and rewrites the tab |
| Quote lines and screenshot | Yes | Read-only |

### 10.5 Where data lives

| Data | Where | How long |
| --- | --- | --- |
| Quote PDFs | Memory, then SharePoint | One request |
| Screenshot PNG | Memory, response, copy inside the DRS | One request |
| Chrome profile | Temp folder | Deleted when the screenshot ends |
| Quote lines | Memory, response, DRS tab | One request |
| `audit-logs.txt`, `error-logs.txt` | Server disk (git-ignored) | Persistent |
| `mailbox_state.json` | Poller disk (git-ignored): watermark and message ids only, no mail content | Persistent. On a Cloud Run job it sits in `/tmp` and is lost between runs, so the job relies on `MAILBOX_LOOKBACK_MINUTES` and the Jira check |
| Jira issue | Jira | Permanent. Holds the email body as the description |
| Customer folders, PDFs, DRS | SharePoint | Permanent |

### 10.6 Optional split: front end and screenshot service

`SERVICE_ROLE` selects the routes a deployment serves: `all` (default), `frontend` (page, purchase, quote lines) or `screenshot` (only `POST /screenshot`). With `SCREENSHOT_SERVICE_URL` set, the front-end service forwards screenshot requests to the screenshot service with `Authorization: Bearer <SCREENSHOT_SERVICE_TOKEN>`, checked with a constant-time compare. Timeout 280 s. A forwarded POST is only resent when the service did not start it (429, 503, no connection).

---

## 11. Operations

### 11.1 Running it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt certifi
cp .env.example .env          # then fill in
python -m app.main            # server on http://127.0.0.1:8000
python -m app.poller          # mailbox reader, second terminal
python -m app.poller --once   # one pass, for a scheduler
docker build -t deal-review-agent . && docker run -p 8080:8080 --env-file .env deal-review-agent
```

### 11.2 Poller as a Cloud Run job

Same image, `python -m app.poller --once`, on Cloud Scheduler every 5 minutes, parallelism 1, task timeout shorter than the interval. Settings: the `MAILBOX_*` values (secret from Secret Manager), `PURCHASE_ACK_URL` set to the web service's `https` address plus `/purchase-acknowledge`, the `JIRA_*` settings, `MAILBOX_LOOKBACK_MINUTES=8` (5-minute schedule plus 3-minute overlap) and `MAILBOX_STATE_FILE=/tmp/mailbox_state.json`. A failed run loses mail once two successful runs are further apart than the lookback, so alert on `[ERROR]` in the job log. Stop any other poller on the same mailbox first.

### 11.3 Configuration reference

Settings come from the process environment, then the git-ignored `.env`. Real environment variables win.

| Area | Variables |
| --- | --- |
| Server | `PORT`, `HOST`, `LOG_LEVEL`, `SERVICE_ROLE`, `FRONTEND_ORIGIN`, `RATE_LIMIT_PURCHASE`, `RATE_LIMIT_QUOTE_LINES`, `HTTP_RETRY_ATTEMPTS`, `HTTP_RETRY_BUDGET_SECONDS`, `CHROME_BIN`, `CHROMEDRIVER`, `CHROME_SANDBOX`, `TZ` |
| Salesforce REST | `SALESFORCE_INSTANCE_URL`, `SF_PROD_ID`, `SF_PROD_SECRET`, `SALESFORCE_CLIENT_ID`, `SALESFORCE_CLIENT_SECRET`, `SALESFORCE_API_VERSION` |
| Salesforce screenshot | `SALESFORCE_USERNAME`, `SALESFORCE_JWT_PRIVATE_KEY` / `SALESFORCE_JWT_KEY_FILE` / `certs/sf-jwt.key`, `SALESFORCE_JWT_CLIENT_ID`, `SALESFORCE_JWT_AUDIENCE`, `SALESFORCE_QUOTE_LINES_REPORT_NAME`, `SALESFORCE_QUOTE_LINES_REPORT_ID`, `SALESFORCE_SCREENSHOT_URL` |
| Screenshot service | `SCREENSHOT_SERVICE_URL`, `SCREENSHOT_SERVICE_TOKEN` |
| Jira | `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`, `JIRA_PROJECT_KEY`, `JIRA_ISSUE_TYPE`, `JIRA_FIELD_MODE` |
| SharePoint | `SHAREPOINT_TENANT_ID` (optional), `SHAREPOINT_CLIENT_ID`, `SHAREPOINT_CLIENT_SECRET`, `SHAREPOINT_SITE` or `SHAREPOINT_SITE_URL`, `SHAREPOINT_DRIVE_NAME`, `SHAREPOINT_ROOT_PATH` |
| Mailbox | `MAILBOX_TENANT_ID`, `MAILBOX_CLIENT_ID`, `MAILBOX_CLIENT_SECRET`, `MAILBOX_ADDRESS`, `PURCHASE_ACK_URL`, `MAILBOX_POLL_SECONDS`, `MAILBOX_LOOKBACK_MINUTES`, `MAILBOX_STATE_FILE` |

### 11.4 Testing and manual checks

| Tool | Command | What it checks |
| --- | --- | --- |
| Unit tests | `pytest` | 92 offline test functions across 12 files, no credentials needed (Jira, mailbox, retries, security, SharePoint, DRS, screenshot, retrieval and others) |
| Quote lines | `python -m scripts.fetch_quote_lines Q-127182` | Real Salesforce quote-line query |
| Screenshot smoke | `SCREENSHOT_TEST_QUOTE=Q-127182 python -m scripts.screenshot_smoke` | JWT login and capture. Prints `ok`, the PNG size and the report URL. Nothing is saved |
| Screenshot probe | `python -m scripts.screenshot_probe Q-127182` | Checks the capture is not cropped, then takes a real stamped shot |
| SharePoint smoke | `python -m scripts.sharepoint_smoke "Test Customer"` | Resolves site and drive, creates the month folder, uploads a note |
| UI preview | `python -m scripts.ui_preview` | Renders the front end with stubbed replies |

**Acceptance check after Salesforce setup**

1. As an admin, open *NDT - Quote Lines*, set the Quote Number filter to a real quote such as `Q-127182`. Rows should appear.
2. Run the screenshot smoke script. It should print `ok`.
3. Call `/purchase-acknowledge` with the same quote. The quote PDFs and agreement files should appear in the customer's SharePoint folder.

### 11.5 Troubleshooting

| Symptom | Where to look | Likely cause |
| --- | --- | --- |
| Poller logs `could not check Jira … will try again` | `audit-logs.txt` | Jira settings wrong or Jira down. Nothing is sent until it works |
| Poller logs `refused our credentials (HTTP 401/403)` | `audit-logs.txt` | The poller's call to Cloud Run has no valid identity token, or lacks `roles/run.invoker` |
| Poller logs `no Google identity token available` | `audit-logs.txt` | Not running on Google Cloud. Fine locally, a problem against a private service |
| Email ignored with no log line | Subject | It did not match the suffix rule, or was a `RE:`/`FW:` |
| 422 on `/purchase-acknowledge` | Response detail | Not exactly one `Q-######` in the body, or the subject suffix is wrong |
| `documents.status = partial` with `ambiguous` | Response | Two different files matched one document kind. Rename or remove one in Salesforce |
| `documents.status = error`, links found, download fails | Server log | The file-download limitation ([4.2](#42-salesforce-rest-api-documents-and-quote-lines)) |
| `sharepoint.status = skipped` | Response `reason` | SharePoint not configured, no files, or no account name |
| Screenshot shows the wrong report | `SALESFORCE_QUOTE_LINES_REPORT_NAME` | Unset, so the `Quote_Lines` developer name matched a different report |
| Screenshot fails, `ref` in the message | Server log, search the ref | See the failure table in [4.3](#43-salesforce-lightning-ui-screenshot-login) |
| `error-logs.txt` has Salesforce HTTP errors | The file | Truncated responses with secrets redacted |

---

## 12. Known limitations, inconsistencies and open items

Found while writing this document. None were changed in the code.

### 12.1 Access and credentials

| # | Item | Impact |
| --- | --- | --- |
| 1 | **The integration user can see file links but cannot download the files.** The setup doc says it should be able to. | Document retrieval relies on a separate credential set |
| 2 | **Two Salesforce credential sets.** `pdf_access_token()` (`TEMPORARY`) reads `SALESFORCE_CLIENT_ID/SECRET`; quote lines and the JWT login read `SF_PROD_ID/SECRET`. `.env.example` and the README describe one app. | Document access and quote-line access can differ. Possibly related to item 1. Collapse once resolved |
| 3 | **Jira token is personal.** It inherits all of its owner's rights | Use a service account with Browse Projects and Create Issues only |
| 4 | **Mailbox scope.** Without an Application Access Policy, `Mail.Read` (application) reads all mailboxes | Apply the policy |
| 5 | **Jira permissions are Unverified** against the live tracker project | Confirm with the Jira admin |

### 12.2 Behaviour

| # | Item | Impact |
| --- | --- | --- |
| 6 | **Delivery Date is the processing date**, not a date in the email | If the poller handles an email days later, Delivery Date and Period reflect that day |
| 7 | **Direct calls to `/purchase-acknowledge` create duplicates.** Only the poller has the guard | Avoid calling it twice for one quote |
| 8 | **A Jira failure still uploads documents.** Upload runs before the Jira error is raised | A retry re-uploads harmlessly (files are replaced), and the poller's Jira check will not stop it because no issue exists yet |
| 9 | **Quote validation differs.** The email parser and request model need exactly six digits; `quote_id()` in the SOQL builder accepts any `[A-Za-z]+-[0-9]+` | Harmless today because routes validate first |

### 12.3 Documentation drift

| # | Item |
| --- | --- |
| 10 | **README** says the Salesforce token is cached in `.env`. The code mints a new token every call and caches nothing. `SALESFORCE_ACCESS_TOKEN` and `SALESFORCE_TOKEN_EXPIRES_AT` in `.env`, and the check in `scripts/fetch_quote_lines.py`, are leftovers |
| 11 | **Asana** still appears in `.env` (`ASANA_*`), `docs/plan/PLAN.md`, `docs/plan/README.md` and `docs/Compliance_Integrations.pptx` (which also lists Jira as "planned") |
| 12 | **`docs/access.md`** says the page has a purchase acknowledgement form. The page now only has the quote-lines pane; purchase acknowledgements arrive through the poller |
| 13 | **`salesforce_metadata/`** is a developer-org scaffold (`Deal__c`, `Quote__c`, `Quote_Line__c`, permission sets `Deal Review Data` and `Screenshot Bot Access`, ECAs `Deal_Review_Agent` and `Screenshot_Bot`). No app code references it. The app reads CPQ `SBQQ__*` objects and `SP_Agreement_Sailpoint__c` in the full sandbox. The retrieved ECA policies show Client Credentials **disabled**, unlike the setup doc, so they are not a copy of the production app |

### 12.4 NetSuite

| # | Item |
| --- | --- |
| 14 | The last line of `NETSUITE_DATA_FETCH_APPROACHES.md` ("Why Approach 3 over Approach 2") describes a per-order SuiteQL lookup for Approach 3, but the Approach 3 section describes a second *saved search* and calls that step blocked. Pick one wording |
| 15 | `docs/plan/PLAN.md` says NetSuite uses **OAuth 1.0a token-based auth**. The NetSuite doc says **OAuth 2.0 client credentials**. The Compliance deck follows OAuth 2.0 |
| 16 | The NetSuite doc lists `Log in using Access Tokens`, which is a token-based-auth permission, not an OAuth 2.0 one. Check whether it is needed |
| 17 | No NetSuite credentials exist. Integration user ownership has been open since 19 Oct 2026 (ITFINSYS-673) |

### 12.5 Designed but not built

`docs/plan/PLAN.md` describes more than exists: a Cloud Tasks queue, API Gateway with HMAC, amendment analysis of the signed quote, NetSuite enrichment, DRS review tabs, the $250k threshold, and resolving an annual tracker project by name. The current build is a simpler poller-plus-server design.

---

## 13. Appendices

### Appendix A: SOQL used

Quote numbers are validated, then inserted as escaped literals.

```sql
-- Find the quote (workflow 1a)
SELECT Id, SBQQ__Account__c, SBQQ__Account__r.Name FROM SBQQ__Quote__c WHERE Name = 'Q-127182'

-- Files on a quote or an agreement (workflow 1a)
SELECT ContentDocument.Title, ContentDocument.FileExtension, ContentDocument.LatestPublishedVersionId
FROM ContentDocumentLink WHERE LinkedEntityId = '<quote or agreement Id>'

-- The account's agreements (workflow 1a)
SELECT Id, Name FROM SP_Agreement_Sailpoint__c WHERE SP_Account__c = '<account Id>'

-- Quote lines (workflow 1b)
SELECT Id, SBQQ__Quote__r.Name, SBQQ__Quote__r.SBQQ__Account__r.Name, Name, SBQQ__ProductCode__c,
       SBQQ__ProductName__c, SBQQ__ProductFamily__c, SBQQ__Quantity__c,
       SBQQ__EffectiveStartDate__c, SBQQ__EffectiveEndDate__c, CurrencyIsoCode, SBQQ__ProratedListPrice__c,
       convertCurrency(SBQQ__ProratedListPrice__c) ProratedListPriceConverted,
       SBQQ__NetPrice__c, convertCurrency(SBQQ__NetPrice__c) NetUnitPriceConverted,
       SBQQ__TotalDiscountRate__c, SBQQ__NetTotal__c,
       convertCurrency(SBQQ__NetTotal__c) NetTotalConverted
FROM SBQQ__QuoteLine__c WHERE SBQQ__Quote__r.Name = 'Q-127182'

-- The report (workflow 1b, only when no report id is preset)
SELECT Id FROM Report WHERE Name = 'NDT - Quote Lines' LIMIT 2
```

### Appendix B: Source map

| Topic | Files |
| --- | --- |
| Poller and mailbox rules | `app/poller.py`, `app/services/mailbox.py`, `app/integrations/mailbox/graph.py` |
| Email parsing | `app/services/purchase.py`, `app/schemas.py` |
| Routes | `app/routes/purchase.py`, `quote_lines.py`, `screenshot.py`, `pages.py`, `__init__.py` |
| Salesforce REST | `app/integrations/salesforce/{auth,client,http,soql,retrieval,documents,quote_lines,constants,error_log}.py` |
| Salesforce screenshot | `app/integrations/salesforce/screenshot/{session,report,browser,capture,imaging,page_scripts,remote}.py` |
| Jira | `app/integrations/jira/{client,settings,tasks,lookup,errors}.py` |
| SharePoint | `app/integrations/sharepoint/{graph,client,layout}.py` |
| DRS workbook | `app/services/drs/{__init__,sheet,build,patch,image}.py` |
| Shared helpers | `app/core/{http,env,log,limits,origin}.py`, `app/config.py` |
| Salesforce setup | `docs/salesforce-screenshot-setup.md` |
| Access to the deployed service | `docs/access.md` |
| NetSuite approaches | `docs/NETSUITE_DATA_FETCH_APPROACHES.md` |
| Original design | `docs/plan/PLAN.md` |
| Compliance summary | `docs/Compliance_Integrations.pptx` |
