# <img src="logo.png" width="60" height="60" align="left" style="margin-right: 10px;" alt="Logo"> SMS Web Viewer
<br clear="left"/>

A modern, self-hosted web application that acts as a robust backend data pipeline and frontend interface for your [SMS Backup & Restore](https://play.google.com/store/apps/details?id=com.riteshsahu.SMSBackupRestore) XML files. It synchronizes with your Google Drive (or accepts manual uploads), parses your backups, and presents them in a beautiful, searchable, chat-like UI.

![SMS Web Viewer](https://img.shields.io/badge/Status-Active-success) ![Docker](https://img.shields.io/badge/Docker-Enabled-blue) ![FastAPI](https://img.shields.io/badge/Backend-FastAPI-009688)

## Quick Start

### Docker

First create the private key that signs logins and encrypts your Google Drive connection, and keep it in a file named `.env`. (No `openssl`? See [Signing Key](#signing-key).)
```bash
echo "SECRET_KEY=$(openssl rand -hex 32)" >> .env
```
Then run the latest version directly from the GitHub Container Registry:
```bash
docker run -d \
  -p 8000:8000 \
  --env-file .env \
  -v $(pwd)/data:/data \
  --name smsviewer \
  ghcr.io/cmacnichol/smswebviewer:latest
```
After a few seconds, your first password is in the log:
```bash
docker logs smsviewer
```
Open `http://localhost:8000`, log in as `admin` with that password, and choose your own. If only you use the app, on this computer, you can also [run it without login](#running-without-login).

This runs the web app only. You can upload backups and use **Sync Now**, but **scheduled syncs will not run**, whatever schedule you choose in Settings. They need a second container, the worker, which the Docker Compose setup below includes. To use **Sync Now**, also pass your Google credentials with `-e` (see [Environment Variables](#environment-variables)).

### Docker Compose

This runs the web app and the worker that carries out scheduled syncs. If you haven't yet, create the private key that signs logins and encrypts your Google Drive connection:
```bash
echo "SECRET_KEY=$(openssl rand -hex 32)" >> .env
```
Create a `docker-compose.yml` file in the same folder:
```yaml
services:
  smsviewer:
    image: ghcr.io/cmacnichol/smswebviewer:latest
    ports:
      - "8000:8000"
    volumes:
      - ./data:/data
    # ${...} values come from the .env file
    environment:
      AUTH_MODE: ${AUTH_MODE:-BASIC}
      ADMIN_PASSWORD: ${ADMIN_PASSWORD:-}
      TRUSTED_HOSTS: ${TRUSTED_HOSTS:-}
      TRUSTED_PROXIES: ${TRUSTED_PROXIES:-}
      # The worker below reuses these settings
      <<: &settings
        SECRET_KEY: ${SECRET_KEY:-}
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

Your first password is in the log, which `docker-compose logs smsviewer` shows. Open `http://localhost:8000`, log in as `admin`, and choose your own.

## Features

- **Automated Sync Pipeline** - A background worker automatically imports every new XML backup in your [Google Drive folder](#which-files-a-sync-imports). Schedule it daily, hourly, or run it manually. Schedules need the worker container, which the Docker Compose and Swarm setups include.
- **Dynamic OAuth Integration** - Securely connect your Google account via a standard OAuth2 flow right from the UI.
- **Fast, Deduplicated Ingestion** - Uses a normalized SQLite database to deduplicate messages and calls based on content hashes. Works seamlessly with multi-GB backups.
- **Global Full-Text Search** - Instantly search for keywords across all your contacts and conversations simultaneously. Clicking any search result instantly jumps you directly to its original context in the chat thread.
- **Group Conversations** - Each group is one conversation that lists its members by name or number, and shows who sent each message. The search in a conversation also finds the messages of a sender by their name. Searching the contacts for someone also finds the groups they are in. "Unknown Only" shows the groups in which nobody's name is known, and "Named Only" the others.
- **Call History** - The Calls tab of each contact says what happened with every call, for example whether you missed or rejected it. Numbers that only have calls are in the contact list too.
- **Manual XML Imports** - Easily upload XML files directly from the web interface if you don't want to use Google Drive sync.
- **Photos, Videos, and Audio** - Common types show right inside the conversation. Any other attachment, such as a contact card or a calendar item, downloads as a file and never opens as a page in the app, because a backup can contain files that other people sent you.
- **Export Capabilities** - [Export conversations](#exports) to CSV, JSON, or beautifully formatted PDFs.
- **Multi-User Management** - Support for multiple users with configurable permission levels, role-based access control, and password authentication (can be disabled via `AUTH_MODE=NONE`).
- **AI-Ready (MCP Enabled)** - Built with an integrated Model Context Protocol (FastMCP) server to expose your database to external AI agents securely. Generate personal [API tokens](#api-tokens) directly from the UI, which can only read messages and start a sync.
- **Full Privacy** - No telemetry. Operates entirely on your local machine using your own Google API credentials.
- **No Other Sites Needed** - Everything on the page comes from the app itself, so it also works without internet access, and opening it tells no other site about you. Only the descriptions of the web API for developers, at `/docs` and `/redoc`, load a library from jsDelivr, which your browser checks before it runs.
- **Continuous Improvement** - See the [CHANGELOG](CHANGELOG.md) for the latest features, security patches, and memory optimizations.

## Tech Stack

- **Backend**: Python 3.11 with FastAPI and SQLAlchemy
- **Frontend**: Vanilla Javascript, HTML5, and Bootstrap 5.3. The libraries are in `app/static/vendor`, where `SOURCES.txt` lists their versions and checksums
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

### Google Drive Connection

- **Connecting** works only in the browser and with the login that you started with, and only for 10 minutes. Open the app at the address that `OAUTH_REDIRECT_URI` starts with, because Google sends you back there. With the default, that is `http://localhost:8000`, not `http://127.0.0.1:8000`.
- **Your Google login is saved encrypted** with your [`SECRET_KEY`](#signing-key). The web app and the worker both need the same one. If a sync says that it can't read or use the connection, check the key of the container that ran it. If you have changed the key on purpose, connect again.
- **Disconnecting** deletes your Google login here, and then asks Google to withdraw the app's access. If Google can't be reached, the page says so, and you can do that yourself at [myaccount.google.com/connections](https://myaccount.google.com/connections). Google withdraws the access for the whole Google account. If other users of your install have connected the same one, they have to reconnect too. Their next sync tells them.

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
- `OAUTH_REDIRECT_URI` - The callback URI for Google OAuth. Must exactly match your GCP setting (default: `http://localhost:8000/api/auth/callback`). Open the app at the same address when you [connect Google Drive](#google-drive-connection).
- `DEFAULT_COUNTRY_CODE` - The two-letter ISO country code used for normalizing phone numbers (default: `US`). Set it before your first import, and give the web app and the worker the same value. If the value differs or changes later, messages you already have can be stored a second time under a different number.
- `TZ` - The time zone for sync schedules, such as `Europe/London` or `America/New_York` (default: `UTC`). Set it on the worker. With the default, "Daily at 2 AM" means 2 AM UTC.
- `ALLOW_PRIVATE_NOTIFICATION_ADDRESSES` - Set to `true` to let notifications go to services on your own network (default: `false`). Set it on both the web app and the worker. See [Notifications](#notifications).
- `LOG_LEVEL` - How much the web app and the worker write to their logs: `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`, from most to least (default: `INFO`). Set it on both. They won't start with any other value. `DEBUG` only adds what the worker's scheduler is doing. At every level, messages, passwords, tokens and notification addresses are left out, but phone numbers and user names are not. The only password that is ever shown is the random one for your [first login](#first-login).
- `AUTH_MODE` - How people log in: `BASIC` with a password, `OIDC` with an OpenID Connect service, or `NONE` for no login (default: `BASIC`). The web app won't start with any other value. Read [Running Without Login](#running-without-login) before you choose `NONE`.
- `SECRET_KEY` - The private key that signs logins and encrypts [Google Drive connections](#google-drive-connection). Set it on both the web app and the worker. Required, unless `AUTH_MODE` is `NONE` and you don't use Google Drive. See [Signing Key](#signing-key).
- `ADMIN_PASSWORD` - The first password of the user `admin`, at least 8 characters (default: a random one, shown in the log). See [First Login](#first-login).
- `TRUSTED_HOSTS` - The host names at which the app answers without login, separated by commas (default: `localhost,127.0.0.1,[::1]`). Only used if `AUTH_MODE` is `NONE`. See [Running Without Login](#running-without-login).
- `TRUSTED_PROXIES` - The addresses or networks of your reverse proxy, separated by commas (default: none). Set it if you use one. See [Reverse Proxy](#reverse-proxy).

### Signing Key

With login on, anyone who knows your `SECRET_KEY` can log in as any user. The app therefore won't start if the key is missing, shorter than 32 characters, or an example that was published with this project.

The key also encrypts the [Google Drive connections](#google-drive-connection) in the database. If you [run the app without login](#running-without-login), it starts without a key, but Google Drive doesn't work until you set one.

Create a key with:
```bash
openssl rand -hex 32
```
If you don't have `openssl`, Docker can create one:
```bash
docker run --rm python:3.11-slim python -c "import secrets; print(secrets.token_hex(32))"
```
Add `SECRET_KEY=<your key>` to your `.env` file, and check that both the web app and the worker in your `docker-compose.yml` are given it:
```yaml
      SECRET_KEY: ${SECRET_KEY:-}
```
Keep the same key from then on. If you change it, everyone has to log in again and reconnect Google Drive.

### First Login

A new install has one user, `admin`. When the web app starts for the first time, it makes a random password for `admin` and shows it once, in its log. To choose the first password yourself, set `ADMIN_PASSWORD` before that. It does nothing once `admin` has a password.

Either way, the app asks for a new password when you first log in with it. Until then, this user can't do anything else.

In versions before 2.0, the first password was always `admin`. If yours still is, log in with it once more. The app then asks for a new one, and your API tokens don't work until you have chosen it.

If you lost the first password before you could log in, make the app forget it. When it starts again, it makes a new one and shows it after a few seconds:
```bash
docker exec smsviewer python -c "import sqlite3; db = sqlite3.connect('/data/smsviewer.db'); db.execute('UPDATE users SET password_hash = NULL WHERE must_change_password'); db.commit()"
docker restart smsviewer
docker logs smsviewer
```
If you use the Docker Compose example above, write `docker-compose` instead of `docker` in these commands. With PostgreSQL, run the `UPDATE` statement in your database instead of the first command.

### Logging In and Out

A login lasts 7 days. **Logout** ends it before that. **Change Password** also ends your logins on all other devices, and **Logout Everywhere** ends all of them, including the one you are using. Your [API tokens](#api-tokens) keep working in each case. To stop one, revoke it.

Whoever fails to log in 20 times within 5 minutes has to wait until those 5 minutes are over. The page says how long that is. The app counts this for each address, so someone who tries to guess your password from elsewhere can't lock you out. After 50 failed logins to the same account from different addresses, each address gets only 3 tries instead of 20. Nobody who is already logged in is affected.

For this, the app has to see the addresses of your visitors. Sometimes they all seem to come from the same one, and then one person's failed logins make everyone else wait too, for up to 5 minutes at a time:

- Behind a reverse proxy, the app sees the address of the proxy until you set [`TRUSTED_PROXIES`](#reverse-proxy).
- With Docker Desktop, and with ports that Docker Swarm publishes in its usual way, even a proxy in a container only sees an address of Docker itself. In a Swarm, publishing the proxy's ports with `mode: host` avoids that.

Restarting the web app clears the counts. Each copy of the web app has its own, so the three copies in `docker-stack.yml` together allow up to three times as many tries.

### Reverse Proxy

A reverse proxy, such as Nginx, Caddy or Traefik, can make the app available over HTTPS. It tells the app the address of each visitor in the header `X-Forwarded-For`, and that they use HTTPS in `X-Forwarded-Proto`. Anyone can send these headers, so the app ignores them unless they come from an address in `TRUSTED_PROXIES`. If you don't set it:

- everyone shares one limit for [failed logins](#logging-in-and-out), and the log shows the proxy's address
- the login cookie isn't restricted to HTTPS
- logging in with `AUTH_MODE=OIDC` fails, because the app sends the login service an address with `http://`

This example runs Nginx next to the app. In your `docker-compose.yml`, remove `ports` from the web app, so that nobody can go around the proxy, and add the proxy with a fixed address. For that, the network needs a fixed range. Choose one that you don't use anywhere else:
```yaml
services:
  # ...
  proxy:
    image: nginx:alpine
    ports:
      - "443:443"
    volumes:
      - ./nginx.conf:/etc/nginx/conf.d/default.conf:ro
      - ./certificates:/certificates:ro
    depends_on:
      - smsviewer
    networks:
      default:
        ipv4_address: 172.30.80.10
    restart: unless-stopped

networks:
  default:
    ipam:
      config:
        - subnet: 172.30.80.0/24
```
Put the proxy's address in your `.env` file:
```bash
TRUSTED_PROXIES=172.30.80.10
```
If your `docker-compose.yml` is from an older version, also add this to the environment of the web app:
```yaml
      TRUSTED_PROXIES: ${TRUSTED_PROXIES:-}
```
And put this in `nginx.conf`:
```nginx
server {
    listen 443 ssl;
    server_name sms.example.com;
    ssl_certificate /certificates/fullchain.pem;
    ssl_certificate_key /certificates/privkey.pem;
    client_max_body_size 4100m; # a little more than MAX_UPLOAD_GB

    location / {
        proxy_pass http://smsviewer:8000;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```
Caddy and Traefik send both headers without any settings.

If you already have a proxy, open the app through it and look in the app's log. It names the address that the headers came from. Check that this is your proxy, and set `TRUSTED_PROXIES` to it. If the proxy runs on the same computer but outside Docker, that is the address of Docker's network, which other visitors can have too. Publish the app's port as `127.0.0.1:8000:8000` then, so that only this computer can reach it.

If there are several proxies in a row, list them all. Names don't work, only addresses such as `172.18.0.2` and networks such as `172.18.0.0/16`. Only list a network if no visitor can have an address in it, because the app believes whatever is sent from there. The app doesn't start if it can't read the list.

From then on, always open the app through the proxy. A browser that is logged in over HTTPS can't also log in without it at the same host name. With Google Drive, change `OAUTH_REDIRECT_URI` to the new address too.

The app tells browsers to run only its own scripts, and not to show it inside other sites, such as a dashboard that opens apps in a frame. Let the proxy pass on the headers `Content-Security-Policy`, `X-Frame-Options`, `X-Content-Type-Options` and `Referrer-Policy` as they are. If a proxy or a service such as Cloudflare adds its own scripts to pages, browsers refuse those. The app doesn't send `Strict-Transport-Security`, which makes browsers insist on HTTPS. Add it in the proxy if you want it.

### Running Without Login

With `AUTH_MODE=NONE`, **anyone who can reach the app can read and change everything in it**. Choose this only if you are the only one who uses the app, and only on the computer it runs on. If you also open it on your phone or another computer, or if others use this computer, keep login on.

Publish the port on `127.0.0.1` only, so that no other computer can reach the app:
```bash
docker run -d \
  -p 127.0.0.1:8000:8000 \
  -e AUTH_MODE=NONE \
  -v $(pwd)/data:/data \
  --name smsviewer \
  ghcr.io/cmacnichol/smswebviewer:latest
```
With Docker Compose, set `AUTH_MODE=NONE` in your `.env` file. In your `docker-compose.yml`, change the port to `"127.0.0.1:8000:8000"`, and check that the web app is given the setting:
```yaml
      AUTH_MODE: ${AUTH_MODE:-BASIC}
```

In this mode, the app refuses requests from other websites, because a page you open could otherwise read or change your messages. It also answers only at the host names in `TRUSTED_HOSTS`. If you use another name, for example because a reverse proxy in front of the app does the login, add that name to the list:
```bash
TRUSTED_HOSTS=localhost,127.0.0.1,[::1],sms.example.com
```
The proxy must pass on the `Host` header as the browser sent it, including the port. `TRUSTED_HOSTS` doesn't keep other people out, because a program can claim to use any name. Only the published address, the proxy or a firewall can.

To use Google Drive in this mode, set a private [`SECRET_KEY`](#signing-key) for the web app and the worker. The app encrypts your connection with it.

If you turn login on later, `admin` gets its first password then.

### Docker Secrets

Private settings can also come from [Docker secrets](https://docs.docker.com/engine/swarm/secrets/) named after them: `secret_key`, `admin_password`, `database_url`, `gcp_client_id`, `gcp_client_secret`, `oidc_client_id` and `oidc_client_secret`. If a setting is given both ways, the secret is used.

The app won't start if a secret can't be read. It runs as `appuser`, so if you mount your own files in `/run/secrets`, that user must be able to read them.

## Installation (Docker Compose)

The easiest way to run SMS Web Viewer locally is using Docker Compose.

```bash
cp .env.example .env
echo "SECRET_KEY=$(openssl rand -hex 32)" >> .env
docker-compose up -d --build
docker logs smsviewer
```
This starts the web app and the worker that runs scheduled syncs, and shows the log with your [first password](#first-login). The application will be available at `http://localhost:8000`. By default, it uses a local SQLite database stored in `./data/smsviewer.db`.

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

4. **Log in** as `admin` with your [first password](#first-login). Only one copy of the web app makes it, so look in the logs of all of them:
   ```bash
   docker service logs smsviewer_web 2>&1 | grep "First login"
   ```
   To choose it yourself, also create a secret named `admin_password` before you deploy, and add it to `docker-stack.yml` in the two places where `secret_key` is listed for the web app and at the end.

> **Note on External Databases**: The `docker-stack.yml` includes an optional PostgreSQL `db` service. If you are using a managed database (like AWS RDS), simply comment out the `db` service in `docker-stack.yml` and point your `database_url` secret to the external instance.

## Container Healthchecks

When running SMS Web Viewer in a production environment (like Docker Swarm), the following healthcheck strategies apply to the containers:

- **Background Worker (`worker`)**: Because this container does not run an HTTP server, it utilizes a custom file-based heartbeat. Every time the worker successfully completes its scheduling loop (every 60 seconds), it touches a file at `/tmp/worker_heartbeat`. The provided `docker-stack.yml` includes a built-in healthcheck that verifies this file has been updated within the last 2 minutes. If the process locks up, the container will automatically be marked as `unhealthy`.
- **Web API (`web`)**: The web container runs a FastAPI server on port 8000. The provided `docker-stack.yml` includes a built-in standard Docker HTTP healthcheck utilizing the `/health` endpoint to verify the application is successfully responding to web requests.
- **Database (`db`)**: The PostgreSQL container can be health-checked using its native `pg_isready` command (e.g., `pg_isready -U postgres -d smsviewer`).
- **Startup allowance (`start_period`)**: The web app and the worker can't pass their checks until the database is ready, and only one process prepares it at a time. The 10-minute allowance stops Docker from marking them `unhealthy` during a slow upgrade. It ends at the first successful check, so a normal start isn't any slower. If an upgrade ever needs longer, raise it for both services.

## Usage Instructions

1. Access the web interface at `http://localhost:8000` and log in.
2. Click the **Settings** gear icon in the top right.
3. Click **Connect Google Drive** and authorize the app within 10 minutes. (If you see an "unverified app" warning, click Advanced -> Go to SMS Web Viewer).
4. Once connected, reopen Settings and select your Sync Folder from the dropdown.
5. Choose your Background Sync Schedule (e.g., Every hour, Daily at 2AM).
6. Click **Save Settings** and then click **Sync Now** to run your first ingestion! It [imports every backup](#which-files-a-sync-imports) in the folder.

Senders that have a name or an email address instead of a number, such as `GOOGLE`, each have their own conversation under exactly that name, so `GOOGLE` and `Google` are two. Messages without a number or a name are together in one conversation called "No number", and so are calls from hidden numbers.

The contact list starts with the latest message. Next to each contact is the number of messages. Someone with only calls has the number of calls there, and is listed by the date of the last one.

In a group, messages are marked "Unknown sender" if the backup doesn't tell for certain who sent them.

Versions before 2.0 didn't store who sent a message in a group, nor contact cards, calendar items and other text files that came with a picture message. To add them to messages you already have, import the backup again. The next Google Drive sync does that by itself with your newest backup, even if it hasn't changed. If that one doesn't have all your messages, or if you upload your backups, upload them once more. No message is stored twice, and the page says how many missing senders and attachments were added.

### Which files a sync imports

A sync imports every backup in the folder that is new or has changed since the last sync, one after another, from the oldest to the newest. While it runs, the page says which one it is at.

- **Names:** A word in the file name has to begin with `sms` or `calls`, as in `sms-20240315120000.xml`. Subfolders aren't read.
- **Other files** with such a name, for example a document, are skipped, and the page names them next to the result of the sync. That includes backups that are compressed or encrypted. If your backup app makes those, turn that off in its settings.
- **The first sync of a folder** imports all backups in it, because each can have messages that the others don't have. It starts with the newest, so you soon see your latest messages. If you keep many large backups, the rest can take hours. To avoid that, first move old backups that you don't need to another folder.
- **Changing the folder** in Settings imports the backups in the new one. If you change it back, only those that were added in the meantime are imported.
- **If one backup can't be imported**, for example because it is damaged, the others still are. The page and the alert name it, and every sync downloads it again and tries once more until that works. If the file is damaged, delete it from the folder and make a new backup on your phone.

Versions before 2.0 only read the newest backup of messages and the newest one of calls at each sync. After an upgrade, the backups up to your last sync count as imported, so the whole folder isn't downloaded again. If each of your backups has only the messages since the one before, some may never have been imported. Upload those files to add them. No message is stored twice.

### Pauses and interruptions

Scheduled syncs are paused while Google Drive isn't connected, because your Google login expired or because you disconnected it. Once you reconnect, they go on with the same schedule and folder.

Each user has one import at a time, which is either a sync or an upload. While it runs, the page shows how far it is, **Sync Now** and **Upload XML** tell you to wait, and a scheduled sync skips its turn. Others can go on using the app, and import their own backups.

If the app or the worker is restarted or updated during a sync, the page says that the sync was interrupted. Click **Sync Now** or wait for the next scheduled sync, which goes on with the backup that wasn't finished. If it happens during an upload, upload the file again. In both cases, the messages that were already saved stay, and nothing is missed or stored twice.

## Exports

The **Export** menu above a conversation saves the whole conversation, without the calls.

**CSV** is for spreadsheets. In every region, a double-click opens it in Excel with one value in each cell. That takes a special format: although its name ends in `.csv`, the file has tabs between the values, and its text is UTF-16 with a byte order mark. This Python script reads it:
```python
import csv

with open("conversation.csv", encoding="utf-16", newline="") as file:
    for row in csv.DictReader(file, delimiter="\t"):
        print(row["Date"], row["Type"], row["Message"])
```
- `Type` is `Received`, `Sent`, `Draft`, `Failed`, `Not sent` (the message was still waiting to be sent) or `Unknown status`.
- Text that a spreadsheet could run as a formula, including any phone number that starts with `+`, has an apostrophe (`'`) in front.
- A message with more than 32,757 characters doesn't fit into one cell. The rest of it is in more columns at the end of the row, which have no name.
- For a group, `Name` has the name or number of every member and `Phone` has their numbers, in the same order and with commas in between. An additional column after `Message`, `Sender`, has the name or number of whoever sent the message. It is `Unknown sender` if the backup doesn't tell, and empty for messages that you didn't receive.

**JSON** is for other programs. Each message has these fields:
- `timestamp` is the exact time in UTC, in ISO 8601 format with milliseconds, such as `2024-03-15T12:00:00.000Z`. It is `null` if the backup has an impossible date.
- `date` is the time as your phone wrote it, in its own time zone and language.
- `type` is Android's number: 1 for received, 2 for sent, 3 for a draft, 4 for waiting to be sent, 5 for failed, and 6 for a text in the queue.
- `name`, `phone`, `source` (`sms` or `mms`) and `body`, which is the text.
- For a group, `name` has the names or numbers of all members, and `phone` has their numbers with `~` in between. Two additional fields are `members`, which lists the `address` and `name` of each, and `sender`, which has those of whoever sent the message. A name is `null` if it isn't known. The whole `sender` is `null` if the backup doesn't tell, and for messages that you didn't receive.

**PDF** is for reading and printing. Its font only has the letters of Western European languages, so emoji and other letters are replaced by `[?]`. The other formats keep them.

**Media (ZIP)** has the photos, videos and other attachments, including contact cards and calendar items.

## Notifications

You can configure the application to send notifications when a sync adds something new, and when a sync fails or your Google login expires. Each user has their own settings. SMS Web Viewer utilizes the [Apprise](https://github.com/caronc/apprise) library, which supports almost 100 different notification services including Discord, Telegram, Pushover, Slack, and more.

1. Open the **Settings** modal in the UI.
2. Enter your Apprise URL(s) in the **Notifications** section (e.g., `discord://webhook_id/webhook_token`). Separate multiple URLs with commas, spaces or new lines.
3. Toggle whether you want alerts on Sync Success, Sync Failure, or both.
4. Click **Test Notification** to verify your configuration. If an address doesn't work, you are told which one and why.

With **Notify on Sync Failure** on, you get one alert when your Google login expires, and one when syncs start to fail for another reason, or when a backup can't be imported. There are no more alerts until a sync has succeeded or fails for a different reason. Disconnecting Google Drive yourself sends no alert, and neither does a sync that was interrupted by a restart.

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

If you [run the app without login](#running-without-login), anyone who can reach the web API can do everything, with or without a token. Only MCP asks for one.

## Testing the MCP Server

This application includes a built-in Model Context Protocol (MCP) server. An AI assistant needs an [API token](#api-tokens) to use it. The token decides whose messages the assistant can read.

### 1. Local Connection (Same Machine)
If your AI assistant is running on the same machine as your Docker container, it can start the MCP server itself with `docker exec`.

Add the following to your MCP settings file (e.g., `claude_desktop_config.json`), with your token in the `env` block. Then restart the assistant.
```json
{
  "mcpServers": {
    "sms-viewer": {
      "command": "docker",
      "args": [
        "exec",
        "-i",
        "-u",
        "appuser",
        "-e",
        "MCP_API_TOKEN",
        "smsviewer",
        "python",
        "-m",
        "app.mcp"
      ],
      "env": {
        "MCP_API_TOKEN": "mcp_YOUR_TOKEN_HERE"
      }
    }
  }
}
```

`smsviewer` is the name of the container. If yours has another name, as with Docker Swarm, `docker ps` shows it.

If the assistant can't connect, look in its log for the MCP server. If something is wrong with the token, it says what, and how to fix it.

### 2. Remote Network Connection (via SSH)
If you are hosting SMS Web Viewer on a separate local network server (e.g., a NAS or a Raspberry Pi) and want to connect your local AI assistant to it, you can bridge the `stdio` connection over SSH. Note: You must have passwordless SSH keys configured between your local machine and the server, and your user on the server must be allowed to run `docker`. Connect once by hand first, to confirm that it is the right server.

SSH doesn't pass on an `env` block, so the token goes in a file on the server:

1. On the server, create a file named `smsviewer-mcp.env` in your home folder, with this line:
   ```
   MCP_API_TOKEN=mcp_YOUR_TOKEN_HERE
   ```
2. Make sure that no other user can read it:
   ```bash
   chmod 600 smsviewer-mcp.env
   ```
3. On your local machine, add the following to your MCP settings file. Then restart the assistant.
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
           "-u",
           "appuser",
           "--env-file",
           "smsviewer-mcp.env",
           "smsviewer",
           "python",
           "-m",
           "app.mcp"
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

If you [run the app without login](#running-without-login), it only answers at this address if you add `192.168.1.100` to `TRUSTED_HOSTS`.

The web API and MCP accept the same tokens. A token is refused once it expires, is revoked, or its user is deleted. MCP messages sent with it are refused at once, and its open connections end within about 5 seconds, also those over `docker exec` and SSH. A connection accepts messages only with the token that opened it.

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
- `query_contacts`: Look up contacts by name, phone number or email address. Also finds the groups that someone is in.
- `get_recent_active_contacts`: List the contacts with the most recent messages, or calls if they have no messages.
- `search_messages`: Perform a full-text search across all messages.
- `get_conversation_context`: Retrieve recent messages with a specific number.
- `get_messages_by_date_range`: Retrieve the messages with a specific number between two dates.
- `get_conversation_text`: Retrieve raw chat logs specifically formatted for LLM summarization.
- `get_media_attachment`: Open a picture from a message.
- `get_communication_frequency`: Get monthly message volume statistics.
- `get_call_stats`: Summarize the calls with a specific number (durations, and how many were missed, rejected and so on).
- `get_database_stats`: Count the stored messages and calls, and show how the last sync went.
- `trigger_background_sync`: Start a sync with Google Drive.

These tools also work with groups, and list the members of each. Those that return messages say who sent each one, if the backup tells.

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

A test for a known bug has a `pytest.mark.xfail` marker with the issue number, and is listed as `XFAIL`. When you fix the bug, the run fails until you remove the marker.

Every pull request runs the tests on both databases, and checks that the Docker image builds and that no installed package has a known security advisory. Advisories that don't apply to this app are listed in `.github/workflows/tests.yml`, each with the reason.

## Credits

Inspiration for this project was taken from [lowcarbdev/sbv](https://github.com/lowcarbdev/sbv).
