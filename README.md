# Slack Request-Approval Bot

A small **Python / FastAPI** service that automates request approvals inside Slack.

```
/request laptop "need for new project"
```

1. A user runs `/request` in any channel.
2. The service verifies the request really came from Slack (**HMAC-SHA256** signature + replay protection).
3. It saves the request in **SQLite** and posts it to an approvers channel with **Approve / Reject** buttons.
4. An approver clicks a button. The status changes **exactly once** (idempotent), the buttons are replaced with the outcome, and the requester gets a **DM** with the result.
5. Every step is written as a **structured JSON log line**, and `GET /health` reports service + database health.

This is the same request → approval → notification shape that HR/IT workflow tools (Workday, ServiceNow, Workato) automate.

---

## Table of contents

- [How it works](#how-it-works)
- [Features](#features)
- [Project structure](#project-structure)
- [Prerequisites](#prerequisites)
- [Setup, step by step](#setup-step-by-step)
  - [1. Clone and install](#1-clone-and-install)
  - [2. Create a Slack workspace](#2-create-a-slack-workspace)
  - [3. Create the Slack app](#3-create-the-slack-app)
  - [4. Add bot permissions and install](#4-add-bot-permissions-and-install)
  - [5. Copy the Signing Secret](#5-copy-the-signing-secret)
  - [6. Create the approvals channel and invite the bot](#6-create-the-approvals-channel-and-invite-the-bot)
  - [7. Create your `.env`](#7-create-your-env)
  - [8. Run the server](#8-run-the-server)
  - [9. Expose it with ngrok](#9-expose-it-with-ngrok)
  - [10. Point Slack at your server](#10-point-slack-at-your-server)
  - [11. Try it](#11-try-it)
- [API endpoints](#api-endpoints)
- [How the security works](#how-the-security-works)
- [How idempotency works](#how-idempotency-works)
- [Logging](#logging)
- [Running the tests](#running-the-tests)
- [Configuration reference](#configuration-reference)
- [Data model](#data-model)
- [Troubleshooting](#troubleshooting)
- [Optional: Docker](#optional-docker)
- [Optional: GitLab CI/CD](#optional-gitlab-cicd)

---

## How it works

```mermaid
sequenceDiagram
    actor U as Requester
    participant S as Slack
    participant B as FastAPI bot
    participant D as SQLite
    actor A as Approver

    U->>S: /request laptop "need for new project"
    S->>B: POST /slack/commands (signed)
    B->>B: verify HMAC + timestamp + not replayed
    B->>D: INSERT request (status = pending)
    B-->>S: 200 "Request #1 submitted" (within 3s)
    B->>S: chat.postMessage to #approvals with buttons (background)

    A->>S: clicks Approve
    S->>B: POST /slack/interactions (signed)
    B->>B: verify HMAC + timestamp + not replayed
    B->>D: UPDATE ... WHERE status = 'pending'
    B-->>S: 200
    B->>S: chat.update (replace buttons with outcome)
    B->>S: DM requester with the result
```

Slack requires an answer within **3 seconds**, so the handlers do the fast work (verify + write to the DB), reply right away, and make the slower Slack API calls in a **background task** after the response is sent.

---

## Features

| Area | What's implemented |
|---|---|
| **Webhooks** | `POST /slack/commands` (slash command) and `POST /slack/interactions` (button clicks) |
| **Authentication** | Slack HMAC-SHA256 signature verification with constant-time comparison |
| **Replay protection** | Rejects requests older than 5 minutes **and** any signature already seen within that window |
| **Idempotency** | Approve/Reject uses a compare-and-set `UPDATE … WHERE status='pending'`, so double clicks, two approvers clicking at once, or retries change state only once |
| **Input safety** | User text is escaped before it goes into Slack messages, so a request can't trigger `@channel` pings or fake links |
| **Observability** | JSON logs (one object per line) with a per-request `trace_id`, latency, and business events; `GET /health` checks the database |
| **Tests** | 16 pytest tests covering signatures, replays, the full approve flow, double clicks and edge cases. Slack is mocked, so no network access is needed |
| **Packaging** | Dockerfile (non-root, healthcheck) and a GitLab CI pipeline (lint → test → build → deploy), both optional |

---

## Project structure

```
slack-request-bot/
├── app/
│   ├── main.py           # FastAPI app: routes, signature dependency, access-log middleware
│   ├── security.py       # HMAC-SHA256 signature + timestamp verification
│   ├── db.py             # SQLite schema, idempotent decide(), replay-signature store
│   ├── workflow.py       # Parse /request text, build Slack blocks, post/update/DM
│   └── logging_conf.py   # JSON log formatter
├── tests/
│   └── test_app.py       # End-to-end tests with a fake Slack client
├── .env.example          # Template for your secrets (copy to .env)
├── requirements.txt      # Runtime dependencies
├── requirements-dev.txt  # + pytest, httpx, ruff
├── pyproject.toml        # pytest + ruff config
├── Dockerfile            # Optional
└── .gitlab-ci.yml        # Optional
```

---

## Prerequisites

- **Python 3.12+** (`python3 --version`)
- A **Slack account** (free)
- **ngrok** to give your laptop a public HTTPS URL that Slack can reach
  - macOS: `brew install ngrok`
  - Others: https://ngrok.com/download
- Git

---

## Setup, step by step

Follow the steps in order. Expect about 20 minutes the first time.

### 1. Clone and install

```bash
git clone https://github.com/chiranth27/slack-request-bot.git
cd slack-request-bot

python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

pip install -r requirements-dev.txt
```

Check that it works:

```bash
pytest -q
# 16 passed
```

> If you see `bad interpreter: no such file or directory`, the virtualenv was created in another folder and then moved. Delete it and create it again: `rm -rf .venv && python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements-dev.txt`.

### 2. Create a Slack workspace

Use **your own sandbox workspace**, not your company's. Installing apps in a work workspace usually needs admin approval.

1. Go to https://slack.com/get-started#/createnew and sign in.
2. Click **Create a workspace** and give it a name like `dev-sandbox`. You can skip inviting teammates.

### 3. Create the Slack app

1. Open https://api.slack.com/apps and click **Create New App**.
2. Choose **From scratch**.
3. **App Name:** e.g. `Request Bot`. **Workspace:** pick your sandbox workspace.
4. Click **Create App**.

> **Important: two settings must stay off**
>
> - **Socket Mode must be OFF** (left sidebar → *Socket Mode*). If it's on, Slack sends events over a websocket instead of calling your URL, the *Request URL* fields disappear, and this server never receives anything.
> - **Event Subscriptions are not needed.** If you're asked *"What should this app respond to?"*, leave everything unselected and skip it. This bot only uses **Slash Commands** and **Interactivity**.
>
> You also **don't need an App-Level Token (`xapp-…`)**. That token is only used for Socket Mode.

### 4. Add bot permissions and install

1. Left sidebar → **OAuth & Permissions**.
2. Scroll to **Scopes → Bot Token Scopes** → **Add an OAuth Scope**, and add these three:

   | Scope | Why |
   |---|---|
   | `commands` | Lets the app own the `/request` slash command |
   | `chat:write` | Post the approval message and update it |
   | `im:write` | Open a DM with the requester to send the result |

3. Scroll back up and click **Install to Workspace**, then **Allow**.
4. Copy the **Bot User OAuth Token**. It starts with `xoxb-`. You'll need it in step 7.

### 5. Copy the Signing Secret

1. Left sidebar → **Basic Information**.
2. Scroll to **App Credentials**.
3. Click **Show** next to **Signing Secret** and copy it. It's a 32-character hex string.

> Don't confuse it with the *Client Secret* or the *Verification Token* right next to it. You need the **Signing Secret**.

### 6. Create the approvals channel and invite the bot

1. In your Slack workspace, create a channel called **`#approvals`**.
2. In that channel, type `/invite @Request Bot` (use your app's name) and press Enter.
   - If the bot doesn't show up: click the channel name → **Integrations** → **Add apps** → pick your app.
3. Click the channel name at the top, scroll to the bottom of the popup, and copy the **Channel ID**. It starts with `C`.

### 7. Create your `.env`

```bash
cp .env.example .env
```

Open `.env` and fill in the three values from steps 4–6:

```dotenv
SLACK_BOT_TOKEN=xoxb-...            # step 4
SLACK_SIGNING_SECRET=...            # step 5
APPROVER_CHANNEL=C...               # step 6
DB_PATH=requests.db
LOG_LEVEL=INFO
```

`.env` is in `.gitignore`. **Never commit it.**

### 8. Run the server

```bash
uvicorn app.main:app --reload --port 8000
```

You should see JSON log lines ending with `"Application startup complete."`. Check it from another terminal:

```bash
curl http://localhost:8000/health
# {"status":"ok"}
```

Leave this terminal running.

### 9. Expose it with ngrok

Slack has to reach your laptop over public HTTPS. ngrok sets up that tunnel.

**One-time setup:**

1. Sign up at https://dashboard.ngrok.com/signup.
2. Copy your authtoken from https://dashboard.ngrok.com/get-started/your-authtoken.
3. Save it:
   ```bash
   ngrok config add-authtoken <your-token>
   ```

**Start the tunnel** in a second terminal:

```bash
ngrok http 8000
```

Copy the **Forwarding** URL, e.g. `https://something-random.ngrok-free.app`. Open `https://<that-url>/health` in a browser (click **Visit Site** if ngrok shows a warning page). You should see `{"status":"ok"}`.

> **Tip:** with the free plan, the URL changes every time you restart ngrok, and then you have to update Slack (step 10) again. To avoid that, claim your **free static domain** in the ngrok dashboard (*Domains*) and run `ngrok http --url=<your-domain> 8000`.

Leave this terminal running too.

### 10. Point Slack at your server

Back at https://api.slack.com/apps → your app:

**a) Slash command**

1. Left sidebar → **Slash Commands** → **Create New Command**.
2. Fill in:

   | Field | Value |
   |---|---|
   | Command | `/request` |
   | Request URL | `https://<your-ngrok-url>/slack/commands` |
   | Short Description | `Submit a request for approval` |
   | Usage Hint | `<item> "<reason>"` |

3. **Save**.

**b) Interactivity (the buttons)**

1. Left sidebar → **Interactivity & Shortcuts**.
2. Turn **Interactivity** **On**.
3. **Request URL:** `https://<your-ngrok-url>/slack/interactions`
4. **Save Changes**.

**c) Reinstall**

Click **reinstall your app** on the yellow banner at the top, then **Allow**. (Or go to **OAuth & Permissions → Reinstall to Workspace**.) Your `xoxb-` token stays the same.

### 11. Try it

In any channel of your workspace:

```
/request laptop "need for new project"
```

What should happen:

1. You get a private reply: *"Request #1 for **laptop** submitted. You'll get a DM once it's decided."*
2. A message appears in **#approvals** with **Approve** and **Reject** buttons.
3. Click **Approve**. The buttons are replaced with *"✅ Approved by @you"*.
4. The bot sends you a **DM**: *"✅ Your request #1 for laptop was approved by @you."*
5. In the server terminal you'll see the flow as JSON events: `request_created` → `approval_posted` → `request_decided` → `requester_notified`.

Running `/request` with no text replies with usage help.

---

## API endpoints

| Method | Path | Called by | Purpose |
|---|---|---|---|
| `POST` | `/slack/commands` | Slack (slash command) | Validates and stores a new request, replies with a confirmation, and posts the approval message in the background |
| `POST` | `/slack/interactions` | Slack (button click) | Applies Approve/Reject once, then updates the message and DMs the requester in the background |
| `GET` | `/health` | You / a load balancer | `200 {"status":"ok"}` if the database is reachable, else `503` |
| `GET` | `/docs` | You | FastAPI's automatic Swagger UI |

Both `/slack/*` endpoints return **`401`** when a request isn't signed by Slack, is too old, or is a replay.

---

## How the security works

Code: [`app/security.py`](app/security.py), `verified_body()` in [`app/main.py`](app/main.py).

Slack signs every request with your app's **Signing Secret**:

```
X-Slack-Request-Timestamp: 1733070000
X-Slack-Signature:         v0=HMAC_SHA256(signing_secret, "v0:1733070000:<raw request body>")
```

For every incoming request the server:

1. **Reads the raw body** before any parsing, because the signature covers the exact bytes.
2. **Checks the timestamp.** If it's more than **5 minutes** from now, it's rejected (`stale timestamp`), so an old captured request can't be reused.
3. **Recomputes the HMAC** with its own copy of the secret and compares with `hmac.compare_digest`. This constant-time comparison avoids leaking information through timing.
4. **Remembers the signature** in the `seen_signatures` table. If the same signature arrives again within the 5-minute window, it's rejected (`replayed request`). Entries older than the window are pruned automatically, because the timestamp check already blocks those.

Any failure logs a `signature_rejected` or `replay_rejected` event with the reason and returns `401`. The secret itself is never logged.

---

## How idempotency works

Code: `decide()` in [`app/db.py`](app/db.py).

```sql
UPDATE requests
SET status = ?, decided_by = ?, decided_at = ?
WHERE id = ? AND status = 'pending';
```

The status change and the "is it still pending?" check happen in **one atomic statement**. If `rowcount == 1`, this click won, and only then does the bot update the message and DM the requester. If `rowcount == 0`, the request was already decided, so the click is logged as `decision_ignored` and nothing else happens.

This covers:

- an approver double-clicking
- two approvers clicking Approve and Reject at the same moment (the first one wins, the second is ignored)
- Slack retrying a delivery

---

## Logging

Code: [`app/logging_conf.py`](app/logging_conf.py).

Every line is a single JSON object on stdout, ready for Datadog, CloudWatch, Loki, ELK, or `jq`:

```json
{"ts": "2026-12-01T17:41:30.120Z", "level": "INFO", "logger": "app", "msg": "request_created", "request_id": 1, "requester": "U0123ABC"}
{"ts": "2026-12-01T17:41:30.121Z", "level": "INFO", "logger": "app", "msg": "http_request", "trace_id": "5b96cdc4d175", "method": "POST", "path": "/slack/commands", "status": 200, "duration_ms": 6.4}
{"ts": "2026-12-01T17:41:35.900Z", "level": "INFO", "logger": "app", "msg": "decision_ignored", "request_id": 1, "attempted": "approved", "approver": "U0456DEF"}
{"ts": "2026-12-01T17:42:01.002Z", "level": "WARNING", "logger": "app", "msg": "signature_rejected", "reason": "stale timestamp", "path": "/slack/commands"}
```

Each HTTP response also carries an `X-Request-ID` header that matches the `trace_id` in the logs.

Useful one-liners:

```bash
# Follow just the business events
uvicorn app.main:app --port 8000 | jq -c 'select(.msg != "http_request")'

# Show only warnings/errors
uvicorn app.main:app --port 8000 | jq -c 'select(.level != "INFO")'
```

| Event | Meaning |
|---|---|
| `startup` | App booted; shows the DB path |
| `missing_config` | One of the required env vars is empty |
| `http_request` | Every request: method, path, status, latency |
| `request_created` | `/request` stored a new pending request |
| `approval_posted` | Approve/Reject message posted in the approvals channel |
| `request_decided` | A click moved a request to approved/rejected |
| `decision_ignored` | A click on an already-decided request (idempotent no-op) |
| `requester_notified` | DM sent to the requester |
| `signature_rejected` / `replay_rejected` | Request blocked by the security checks |
| `*_failed` | A Slack API call failed; includes Slack's error code |

---

## Running the tests

```bash
pytest -q          # run the tests
ruff check .       # lint
ruff format .      # auto-format
```

The tests use a **fake Slack client** and a temporary SQLite file, so they need no network access or Slack credentials. They cover:

- `/health`
- missing, wrong-secret, tampered-body, stale and replayed signatures → `401`
- `/request` text parsing, including quoted reasons and unbalanced quotes
- empty `/request` → usage message
- the full flow: create → buttons posted → approve → message updated → requester DM'd
- reject
- **double click** → only one update and one DM
- **approve, then a late reject** → stays approved
- clicks on unknown request IDs are ignored
- user text is escaped (`<!channel>` can't ping everyone)

---

## Configuration reference

All configuration comes from environment variables, loaded from `.env` in development.

| Variable | Required | Default | Description |
|---|---|---|---|
| `SLACK_BOT_TOKEN` | yes | none | Bot User OAuth Token (`xoxb-…`) from *OAuth & Permissions* |
| `SLACK_SIGNING_SECRET` | yes | none | From *Basic Information → App Credentials* |
| `APPROVER_CHANNEL` | yes | none | Channel ID (`C…`) where approval requests are posted. The bot must be a member |
| `DB_PATH` | no | `requests.db` | Path of the SQLite file (created automatically) |
| `LOG_LEVEL` | no | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |

---

## Data model

```sql
requests
  id            INTEGER PK
  requester_id  TEXT      -- Slack user ID
  item          TEXT      -- "laptop"
  reason        TEXT      -- "need for new project"
  status        TEXT      -- 'pending' | 'approved' | 'rejected'
  decided_by    TEXT      -- approver's Slack user ID
  channel_id    TEXT      -- where the approval message lives
  message_ts    TEXT      -- its timestamp (Slack's message ID), used to edit it
  created_at    REAL
  decided_at    REAL

seen_signatures            -- replay protection, auto-pruned after 5 min
  signature     TEXT PK
  seen_at       REAL
```

To inspect it:

```bash
sqlite3 requests.db "SELECT id, item, status, decided_by FROM requests;"
```

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| No *Request URL* field on Slash Commands / Interactivity | **Socket Mode is on** | Left sidebar → *Socket Mode* → turn it **off** |
| `/request failed with the error "dispatch_failed"` | Slack couldn't reach your server | Check that both `uvicorn` and `ngrok` are running and that the URL in Slack matches the current ngrok URL |
| Worked yesterday, `dispatch_failed` today | ngrok was restarted and the URL changed | Update both Request URLs (step 10), or use a static ngrok domain |
| `ERR_NGROK_4018 authentication failed` | ngrok isn't linked to an account | `ngrok config add-authtoken <token>` (step 9) |
| Server logs `signature_rejected: signature mismatch` | Wrong `SLACK_SIGNING_SECRET` (often the Client Secret by mistake) | Copy the **Signing Secret** from *Basic Information*, then restart uvicorn |
| Server logs `signature_rejected: stale timestamp` | Your computer's clock is off by more than 5 minutes | Turn on automatic date & time |
| `approval_post_failed` with `not_in_channel` | The bot isn't a member of `#approvals` | `/invite @YourBot` in that channel |
| `approval_post_failed` with `channel_not_found` | `APPROVER_CHANNEL` is wrong | Use the **Channel ID** (`C…`), not the channel name |
| `invalid_auth` / `not_authed` | Bad or missing `SLACK_BOT_TOKEN` | Copy the `xoxb-` token again; reinstall the app if you changed scopes |
| `/request` isn't recognized as a command | The app wasn't reinstalled after adding the command | Click *reinstall your app* on the yellow banner |
| `bad interpreter: no such file or directory` | The virtualenv was moved after it was created | Delete `.venv` and create it again (step 1) |
| Buttons do nothing | Interactivity is off or has the wrong URL | Step 10b, and make sure the path ends in `/slack/interactions` |

---

## Optional: Docker

Not needed for local development. To run it in a container instead:

```bash
docker build -t slack-request-bot .
docker run --rm -p 8000:8000 --env-file .env -v "$(pwd)/data:/data" slack-request-bot
```

- Runs as a non-root user.
- The SQLite file lives in `/data`. Mount a volume there (as above) so it survives restarts.
- Has a built-in `HEALTHCHECK` against `/health`.
- Respects a `PORT` env var, as used by hosts like Render and Railway.

## Optional: GitLab CI/CD

`.gitlab-ci.yml` defines a four-stage pipeline that runs when the project is hosted on GitLab:

| Stage | Job | Runs on |
|---|---|---|
| lint | `ruff check` + `ruff format --check` | every push |
| test | `pytest` (JUnit report shown in merge requests) | every push |
| build | builds the Docker image and pushes it to the GitLab Container Registry | default branch |
| deploy | `POST`s to `$DEPLOY_HOOK_URL` (e.g. a Render deploy hook) | default branch, only when that variable is set |

To use it, push the repo to GitLab and, for deploys, add `DEPLOY_HOOK_URL` as a **masked** variable under *Settings → CI/CD → Variables*. Put the Slack secrets in your hosting provider's environment settings, never in the repository.
