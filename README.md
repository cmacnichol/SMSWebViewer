# <img src="logo.png" width="60" height="60" align="left" style="margin-right: 10px;" alt="Logo"> SMS Web Viewer
<br clear="left"/>

A modern, self-hosted web application that acts as a robust backend data pipeline and frontend interface for your [SMS Backup & Restore](https://play.google.com/store/apps/details?id=com.riteshsahu.SMSBackupRestore) XML files. It synchronizes with your Google Drive (or accepts manual uploads), parses your backups, and presents them in a beautiful, searchable, chat-like UI.

![SMS Web Viewer](https://img.shields.io/badge/Status-Active-success) ![Docker](https://img.shields.io/badge/Docker-Enabled-blue) ![FastAPI](https://img.shields.io/badge/Backend-FastAPI-009688)

## Quick Start

### Docker

Run the latest version directly from the GitHub Container Registry:
```bash
docker run -d \
  -p 8000:8000 \
  -v $(pwd)/data:/data \
  --name smsviewer \
  ghcr.io/cmacnichol/smswebviewer:latest
```

This runs the web app only. You can upload backups and use **Sync Now**, but **scheduled syncs will not run**, whatever schedule you choose in Settings. They need a second container, the worker, which the Docker Compose setup below includes. To use **Sync Now**, also pass your Google credentials with `-e` (see [Environment Variables](#environment-variables)).

### Docker Compose

This runs the web app and the worker that carries out scheduled syncs. Create a `docker-compose.yml` file:
```yaml
services:
  smsviewer:
    image: ghcr.io/cmacnichol/smswebviewer:latest
    ports:
      - "8000:8000"
    volumes:
      - ./data:/data
    # The worker below reuses these settings. ${...} values can also come from an .env file.
    environment: &settings
      DATABASE_URL: sqlite+aiosqlite:////data/smsviewer.db
      APP_HOST: 0.0.0.0
      APP_PORT: 8000
      GCP_CLIENT_ID: ${GCP_CLIENT_ID:-}
      GCP_CLIENT_SECRET: ${GCP_CLIENT_SECRET:-}
      OAUTH_REDIRECT_URI: http://localhost:8000/api/auth/callback
      DEFAULT_COUNTRY_CODE: ${DEFAULT_COUNTRY_CODE:-US}
      ALLOW_PRIVATE_NOTIFICATION_ADDRESSES: ${ALLOW_PRIVATE_NOTIFICATION_ADDRESSES:-false}
      LOG_LEVEL: ${LOG_LEVEL:-INFO}
    healthcheck:
      test: ["CMD-SHELL", "python -c \"import httpx; httpx.get('http://localhost:8000/health').raise_for_status()\""]
      interval: 30s
      timeout: 10s
      retries: 3
      start_period: 10m # Allows for slow database upgrades
    restart: unless-stopped

  # Runs the sync schedules chosen in Settings. Run only one of these.
  worker:
    image: ghcr.io/cmacnichol/smswebviewer:latest
    command: ["runuser", "-u", "appuser", "--", "python", "-m", "app.worker"]
    # Wait for the web app to create the database
    depends_on:
      smsviewer:
        condition: service_healthy
    volumes:
      - ./data:/data
    environment:
      <<: *settings
      TZ: ${TZ:-UTC} # Time zone for schedules, such as Europe/London
    healthcheck:
      test: ["CMD-SHELL", "find /tmp/worker_heartbeat -mmin -2 | grep -q . || exit 1"]
      interval: 30s
      timeout: 10s
      retries: 3
      start_period: 10m # Allows for slow database upgrades
    restart: unless-stopped
```
Then run `docker-compose up -d`. The worker starts once the web app is healthy, which can take up to a minute, or longer while a new version upgrades a large database.

## Features

- **Automated Sync Pipeline** - A background worker automatically pulls the latest XML backups directly from your Google Drive. Schedule it daily, hourly, or run it manually. Schedules need the worker container, which the Docker Compose and Swarm setups include.
- **Dynamic OAuth Integration** - Securely connect your Google account via a standard OAuth2 flow right from the UI.
- **Fast, Deduplicated Ingestion** - Uses a normalized SQLite database to deduplicate messages and calls based on content hashes. Works seamlessly with multi-GB backups.
- **Global Full-Text Search** - Instantly search for keywords across all your contacts and conversations simultaneously. Clicking any search result instantly jumps you directly to its original context in the chat thread.
- **Manual XML Imports** - Easily upload XML files directly from the web interface if you don't want to use Google Drive sync.
- **Photos, Videos, and Audio** - Common types show right inside the conversation. Any other attachment downloads as a file and never opens as a page in the app, because a backup can contain files that other people sent you.
- **Export Capabilities** - Export conversations to CSV, JSON, or beautifully formatted PDFs. In a CSV, text that a spreadsheet could run as a formula, including any phone number that starts with `+`, has an apostrophe (`'`) in front.
- **Multi-User Management** - Support for multiple users with configurable permission levels, role-based access control, and password authentication (can be disabled via `AUTH_MODE=NONE`).
- **AI-Ready (MCP Enabled)** - Built with an integrated Model Context Protocol (FastMCP) server to expose your database to external AI agents securely. Generate personal [API tokens](#api-tokens) directly from the UI, which can only read messages and start a sync.
- **Full Privacy** - No telemetry. Operates entirely on your local machine using your own Google API credentials.
- **Continuous Improvement** - See the [CHANGELOG](CHANGELOG.md) for the latest features, security patches, and memory optimizations.

## Tech Stack

- **Backend**: Python 3.11 with FastAPI and SQLAlchemy
- **Frontend**: Vanilla Javascript, HTML5, and Bootstrap 5.3
- **Database**: SQLite or PostgreSQL (stores messages, calls, configuration, and sync states)

## Data Persistence

The standalone Docker Compose setup uses a bind mount to persist your local SQLite database.
- Host path: `./data`
- Container path: `/data`

Inside this folder, the application will create `smsviewer.db` (your messages and calls). The empty files beside it whose names contain `lock` let the web app and the worker take turns, and make sure that each user has only one import running. Don't delete them while the app is running. If using Docker Swarm and PostgreSQL, state is fully externalized and this folder is not required.

## Google Cloud Platform (GCP) Setup

Because this is a self-hosted application, you need to create your own Google OAuth credentials. This ensures your data remains completely private and you get your own dedicated API quotas.

1. **Create a Project:**
   - Go to the [Google Cloud Console](https://console.cloud.google.com/).
   - Click the project dropdown at the top and select **New Project**. Name it `SMS Web Viewer`.

2. **Enable the Google Drive API:**
   - Navigate to **APIs & Services > Library**.
   - Search for **Google Drive API** and click **Enable**.

3. **Configure the OAuth Consent Screen:**
   - Navigate to **APIs & Services > OAuth consent screen**.
   - Choose **External** or **Internal** and click **Create**.
   - Fill in the required fields. On the **Scopes** page, manually add `https://www.googleapis.com/auth/drive.readonly`.
   - Add your Google email address as a **Test User**.
   - **IMPORTANT NOTE:** If you leave your Consent Screen Publishing Status as "Testing", Google will force your authentication token to expire every 7 days. To prevent having to re-authenticate weekly, click the **PUBLISH APP** button to move the status to "In production". 
   - **Bypassing Verification:** When you click Publish, Google will show a warning stating that "Verification is required" because you are requesting sensitive scopes. Simply click **Confirm** on the pop-up to push it to production. A new button will appear asking you to "Prepare for Verification", but **you can completely ignore this button**. Since this is a self-hosted app for your own personal use, you do *not* need to verify it. By leaving it in "Production" but "Unverified", the 7-day expiration is lifted permanently!

4. **Create OAuth Credentials:**
   - Navigate to **APIs & Services > Credentials**.
   - Click **Create Credentials** -> **OAuth client ID**.
   - Set the Application type to **Web application**.
   - Under **Authorized redirect URIs**, add: `http://localhost:8000/api/auth/callback`
   - Copy your **Client ID** and **Client Secret**.

## Environment Variables

You can configure the application by passing environment variables either via an `.env` file or by specifying them directly in your `docker-compose.yml` under the `environment:` section. Docker Compose only passes on the `.env` values that your `docker-compose.yml` refers to, such as `${GCP_CLIENT_ID:-}`.

### Google Drive Sync (Required for Syncing)
- `GCP_CLIENT_ID` - Your Google Cloud Client ID (e.g. `*.apps.googleusercontent.com`).
- `GCP_CLIENT_SECRET` - Your Google Cloud Client Secret.

### Optional Overrides
- `DATABASE_URL` - Connection string for the database (default: `sqlite+aiosqlite:////data/smsviewer.db`). Useful if you wish to connect to an external PostgreSQL database instead of the embedded SQLite.
- `APP_HOST` - The host IP the web server binds to (default: `0.0.0.0`).
- `APP_PORT` - The internal port the web server listens on (default: `8000`).
- `MAX_UPLOAD_GB` - The largest backup that can be uploaded from the web page, in GB (default: `4`). It doesn't affect Google Drive sync. While a file arrives, it needs as much free space in the container's `/tmp` folder. Importing a large backup needs hardly more memory than importing a small one. If you use a reverse proxy, it may have a lower limit of its own, such as `client_max_body_size` in Nginx.
- `OAUTH_REDIRECT_URI` - The callback URI for Google OAuth. Must exactly match your GCP setting (default: `http://localhost:8000/api/auth/callback`).
- `DEFAULT_COUNTRY_CODE` - The two-letter ISO country code used for normalizing phone numbers (default: `US`). Set it before your first import, and give the web app and the worker the same value. If the value differs or changes later, messages you already have can be stored a second time under a different number.
- `TZ` - The time zone for sync schedules, such as `Europe/London` or `America/New_York` (default: `UTC`). Set it on the worker. With the default, "Daily at 2 AM" means 2 AM UTC.
- `ALLOW_PRIVATE_NOTIFICATION_ADDRESSES` - Set to `true` to let notifications go to services on your own network (default: `false`). Set it on both the web app and the worker. See [Notifications](#notifications).
- `LOG_LEVEL` - How much the web app and the worker write to their logs: `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`, from most to least (default: `INFO`). Set it on both. They won't start with any other value. `DEBUG` only adds what the worker's scheduler is doing. At every level, messages, passwords, tokens and notification addresses are left out, but phone numbers and user names are not.
- `AUTH_MODE` - Set to `BASIC` to enable password-based user authentication, or `NONE` to disable auth (default: `NONE`).
- `SECRET_KEY` - The private key that signs logins. Required unless `AUTH_MODE` is `NONE`. See [Signing Key](#signing-key).

### Signing Key

With login on, anyone who knows your `SECRET_KEY` can log in as any user. The app therefore won't start if the key is missing, shorter than 32 characters, or an example that was published with this project.

Create a key with:
```bash
openssl rand -hex 32
```
If you don't have `openssl`, Docker can create one:
```bash
docker run --rm python:3.11-slim python -c "import secrets; print(secrets.token_hex(32))"
```
Add `AUTH_MODE=BASIC` and `SECRET_KEY=<your key>` to your `.env` file, and check that the web app in your `docker-compose.yml` is given both. The worker doesn't need them.
```yaml
      AUTH_MODE: ${AUTH_MODE:-NONE}
      SECRET_KEY: ${SECRET_KEY:-}
```
Keep the same key from then on. Changing it logs everyone out.

The first time, log in as `admin` with the password `admin`. Then click **Change Password** in the menu and choose your own.

### Docker Secrets

Private settings can also come from [Docker secrets](https://docs.docker.com/engine/swarm/secrets/) named after them: `secret_key`, `database_url`, `gcp_client_id`, `gcp_client_secret`, `oidc_client_id` and `oidc_client_secret`. If a setting is given both ways, the secret is used.

The app won't start if a secret can't be read. It runs as `appuser`, so if you mount your own files in `/run/secrets`, that user must be able to read them.

## Installation (Docker Compose)

The easiest way to run SMS Web Viewer locally is using Docker Compose.

```bash
docker-compose up -d --build
```
This starts the web app and the worker that runs scheduled syncs. The application will be available at `http://localhost:8000`. By default, it uses a local SQLite database stored in `./data/smsviewer.db`.

## Installation (Docker Swarm / Production)

For production deployments, high availability, and horizontal scaling, SMS Web Viewer fully supports Docker Swarm backed by an external PostgreSQL database. 

A `docker-stack.yml` is provided in the repository.

1. **Initialize Swarm** (if not already running):
   ```bash
   docker swarm init
   ```

2. **Create Docker Secrets**:
   To secure your credentials, define the following Docker secrets:
   ```bash
   openssl rand -hex 32 | docker secret create secret_key -
   echo "postgresql+asyncpg://postgres:your_db_password@db:5432/smsviewer" | docker secret create database_url -
   
   # Optional: Google OAuth or OIDC secrets
   echo "your_gcp_client_id" | docker secret create gcp_client_id -
   echo "your_gcp_client_secret" | docker secret create gcp_client_secret -
   echo "your_oidc_client_id" | docker secret create oidc_client_id -
   echo "your_oidc_client_secret" | docker secret create oidc_client_secret -
   ```

3. **Deploy the Stack**:
   `docker stack deploy` doesn't read an `.env` file, so set your country and time zone in the shell first. The web app and the worker both get the same country. To use a notification service on your own network, also export `ALLOW_PRIVATE_NOTIFICATION_ADDRESSES=true`. To change how much is logged, also export `LOG_LEVEL`.
   ```bash
   export DEFAULT_COUNTRY_CODE=US
   export TZ=UTC
   docker stack deploy -c docker-stack.yml smsviewer
   ```

> **Note on External Databases**: The `docker-stack.yml` includes an optional PostgreSQL `db` service. If you are using a managed database (like AWS RDS), simply comment out the `db` service in `docker-stack.yml` and point your `database_url` secret to the external instance.

## Container Healthchecks

When running SMS Web Viewer in a production environment (like Docker Swarm), the following healthcheck strategies apply to the containers:

- **Background Worker (`worker`)**: Because this container does not run an HTTP server, it utilizes a custom file-based heartbeat. Every time the worker successfully completes its scheduling loop (every 60 seconds), it touches a file at `/tmp/worker_heartbeat`. The provided `docker-stack.yml` includes a built-in healthcheck that verifies this file has been updated within the last 2 minutes. If the process locks up, the container will automatically be marked as `unhealthy`.
- **Web API (`web`)**: The web container runs a FastAPI server on port 8000. The provided `docker-stack.yml` includes a built-in standard Docker HTTP healthcheck utilizing the `/health` endpoint to verify the application is successfully responding to web requests.
- **Database (`db`)**: The PostgreSQL container can be health-checked using its native `pg_isready` command (e.g., `pg_isready -U postgres -d smsviewer`).
- **Startup allowance (`start_period`)**: The web app and the worker can't pass their checks until the database is ready, and only one process prepares it at a time. The 10-minute allowance stops Docker from marking them `unhealthy` during a slow upgrade. It ends at the first successful check, so a normal start isn't any slower. If an upgrade ever needs longer, raise it for both services.

## Usage Instructions

1. Access the web interface at `http://localhost:8000`.
2. Click the **Settings** gear icon in the top right.
3. Click **Connect Google Drive** and authorize the app. (If you see an "unverified app" warning, click Advanced -> Go to SMS Web Viewer).
4. Once connected, reopen Settings and select your Sync Folder from the dropdown.
5. Choose your Background Sync Schedule (e.g., Every hour, Daily at 2AM).
6. Click **Save Settings** and then click **Sync Now** to run your first ingestion!

Scheduled syncs are paused while Google Drive isn't connected, because your Google login expired or because you disconnected it. Once you reconnect, they go on with the same schedule and folder.

Each user has one import at a time, which is either a sync or an upload. While it runs, the page shows how far it is, **Sync Now** and **Upload XML** tell you to wait, and a scheduled sync skips its turn. Others can go on using the app, and import their own backups.

If the app or the worker is restarted or updated during a sync, the page says that the sync was interrupted. Click **Sync Now** or wait for the next scheduled sync. If it happens during an upload, upload the file again. In both cases, the messages that were already saved stay, and nothing is missed or stored twice.

## Notifications

You can configure the application to send notifications when a sync adds something new, and when a sync fails or your Google login expires. Each user has their own settings. SMS Web Viewer utilizes the [Apprise](https://github.com/caronc/apprise) library, which supports almost 100 different notification services including Discord, Telegram, Pushover, Slack, and more.

1. Open the **Settings** modal in the UI.
2. Enter your Apprise URL(s) in the **Notifications** section (e.g., `discord://webhook_id/webhook_token`). Separate multiple URLs with commas, spaces or new lines.
3. Toggle whether you want alerts on Sync Success, Sync Failure, or both.
4. Click **Test Notification** to verify your configuration. If an address doesn't work, you are told which one and why.

With **Notify on Sync Failure** on, you get one alert when your Google login expires, and one when syncs start to fail for another reason. There are no more alerts until a sync has succeeded or fails for a different reason. Disconnecting Google Drive yourself sends no alert, and neither does a sync that was interrupted by a restart.

### Services on your own network

Notifications to private and local network addresses, such as an ntfy or Gotify server at `192.168.1.20`, are refused unless you allow them. Otherwise, any user could make the app send requests to other devices on your network.

If you trust everyone who can use your install, set `ALLOW_PRIVATE_NOTIFICATION_ADDRESSES=true` for **both** the web app and the worker, and recreate the containers. With the provided Compose file, one line in your `.env` file does this. If you made your own `docker-compose.yml` from an older version, first add this to the environment of both services:
```yaml
      ALLOW_PRIVATE_NOTIFICATION_ADDRESSES: ${ALLOW_PRIVATE_NOTIFICATION_ADDRESSES:-false}
```
This also covers the container's own addresses, Tailscale and other private VPN addresses, and services that only a proxy on your network can reach. A device with a public IPv6 address counts as part of the internet, even if it is in your home.

Two kinds of address never work, even with this setting: services that only show a message on the computer the app runs on, such as `syslog://` and `dbus://`, and addresses that use a file on it, such as `?template=/path` or `?keyfile=/path`.

## API Tokens

An API token lets an AI assistant or a script use the app without your password. Click **API Tokens** in the menu to create one. It is shown only once. You can revoke it there at any time.

- **A token can** read contacts, conversations, attachments, calls and statistics, search and export messages, start a sync, and show how the last sync went.
- **A token can't** upload backups, or see or change users, passwords, settings, the Google Drive connection or other tokens, even if it belongs to an admin. The web API answers such a request with status 403. A script that needs to do these things has to log in with a username and password, as the page does. This one uploads a backup:
  ```bash
  curl -c cookies.txt --data-urlencode "username=NAME" --data-urlencode "password=PASSWORD" http://localhost:8000/api/user/login
  curl -b cookies.txt -F file=@sms.xml -F file_type=sms http://localhost:8000/api/upload
  ```

A new token lasts 90 days, unless you choose 30 days, 1 year or **Never expires**. The list shows when each token expires.

A token reads only your own messages. Admins can also create a **global token**, with which an AI assistant can read the messages and calls of every user. In the web API, a global token reads only the admin's own.

With `AUTH_MODE=NONE`, anyone who can reach the web API can do everything, with or without a token. Only MCP asks for one.

## Testing the MCP Server

This application includes a built-in Model Context Protocol (MCP) server.

### 1. Local Connection (Same Machine)
If your AI assistant is running on the same machine as your Docker container, you can instruct it to execute the MCP server directly via `docker exec`.

Add the following to your MCP settings file (e.g., `claude_desktop_config.json`):
```json
{
  "mcpServers": {
    "sms-viewer": {
      "command": "docker",
      "args": [
        "exec",
        "-i",
        "smsviewer",
        "python",
        "-c",
        "from app.core.mcp_server import mcp; mcp.run()"
      ]
    }
  }
}
```

### 2. Remote Network Connection (via SSH)
If you are hosting SMS Web Viewer on a separate local network server (e.g., a NAS or a Raspberry Pi) and want to connect your local AI assistant to it, you can bridge the `stdio` connection over SSH. Note: You must have passwordless SSH keys configured between your local machine and the server.

```json
{
  "mcpServers": {
    "sms-viewer-remote": {
      "command": "ssh",
      "args": [
        "user@192.168.1.100",
        "docker",
        "exec",
        "-i",
        "smsviewer",
        "python",
        "-c",
        "\"from app.core.mcp_server import mcp; mcp.run()\""
      ]
    }
  }
}
```

### 3. Remote Network Connection (via SSE)
If your AI Client supports **SSE (Server-Sent Events)** natively (such as the official `@modelcontextprotocol/inspector` or Roo Code), you do not need SSH. You can connect directly over HTTP using an [API token](#api-tokens).

- **Transport Type:** `SSE`
- **URL:** `http://192.168.1.100:8000/mcp/sse`
- **Headers:** `Authorization: Bearer mcp_xxxxxx`

The web API and MCP accept the same tokens. A token is refused once it expires, is revoked, or its user is deleted. MCP messages sent with it are refused at once, and its open connections end within about 5 seconds. A connection accepts messages only with the token that opened it.

### 4. LM Studio Example (SSE)
To connect LM Studio to your SMS Web Viewer's MCP server over the local network using an API Token:

```json
{
  "sms-viewer-sse": {
    "url": "http://127.0.0.1:8000/mcp/sse",
    "headers": {
      "Authorization": "Bearer mcp_YOUR_TOKEN_HERE"
    }
  }
}
```

> **Note for Windows Users**: If you are running Docker Desktop on Windows, use `127.0.0.1` instead of `localhost` in your MCP client's configuration URL. Node.js applications (like LM Studio) often prioritize IPv6 for `localhost`, which will cause connection failures (`fetch failed`) when trying to communicate with Docker's IPv4 port mapping.

---

Available Tools:
- `query_contacts`: Look up contacts by name or phone number.
- `search_messages`: Perform a full-text search across all messages.
- `get_conversation_context`: Retrieve recent messages with a specific number.
- `get_conversation_text`: Retrieve raw chat logs specifically formatted for LLM summarization.
- `get_communication_frequency`: Get monthly message volume statistics.
- `get_call_stats`: Summarize call history (duration, missed vs. answered).

## Running the tests

The tests start the real app with a temporary database and a made-up backup. They never use your `data` folder, your `.env` file or any outside service.

You need Python 3.11 and Google Chrome, which some tests use to check the page. Install the packages once from the repository folder, ideally in a virtual environment:

```bash
pip install -r requirements-test.txt
```

Then run everything with:

```bash
python -m pytest
```

This uses SQLite. To run the same tests on PostgreSQL, give the address of a server. The tests create their own database on it and delete it afterwards, so a throwaway container works well:

```bash
docker run --rm -d --name smsviewer-test-db -p 127.0.0.1:5433:5432 -e POSTGRES_PASSWORD=test postgres:15-alpine
docker exec smsviewer-test-db sh -c "until pg_isready -h localhost; do sleep 1; done"
TEST_DATABASE_URL=postgresql+asyncpg://postgres:test@localhost:5433/postgres python -m pytest
docker stop smsviewer-test-db
```

In PowerShell, set the address first with `$env:TEST_DATABASE_URL = "postgresql+asyncpg://postgres:test@localhost:5433/postgres"`, then run `python -m pytest`.

Tests listed as `XFAIL` describe known bugs, each with its issue number. When you fix one, the run fails until you remove its `known_bug` marker in `tests/test_known_bugs.py`.

Every pull request runs the tests on both databases and checks that the Docker image builds.

## Credits

Inspiration for this project was taken from [lowcarbdev/sbv](https://github.com/lowcarbdev/sbv).
