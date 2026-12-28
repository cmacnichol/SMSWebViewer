# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.0.0-rc.1] - 2026-12-28

This is a release candidate, for trying out version 2.0.0 before it is final. To get it, use the image tag `2.0.0-rc.1` for both the web app and the worker. The tags `latest`, `1` and `1.3` stay at 1.3.4.

This version turns login on by default and changes the database. Most installs need a new setting before it starts, so read the upgrade steps first.

### Upgrading from 1.x

1. **Decide whether people have to log in.** Earlier versions let everyone in unless you set `AUTH_MODE`. Now login is on unless you turn it off.
   - **With login (recommended):** Set `AUTH_MODE=BASIC`, and give the web app and the worker the same private `SECRET_KEY`, which signs logins and encrypts Google Drive connections. Create one with `openssl rand -hex 32`. The app doesn't start if the key is missing, shorter than 32 characters, or an example that was published with this project.
   - **Without login:** Set `AUTH_MODE=NONE`. Choose this only if you alone use the app, on the computer it runs on, and publish its port as `127.0.0.1:8000:8000`. The app now answers only at `localhost`, `127.0.0.1` and `[::1]`. To use another name or address, add it to `TRUSTED_HOSTS`. If you use Google Drive, set a private `SECRET_KEY` as well. The [README](README.md#running-without-login) explains the risks.
2. **Stop the web app and the worker, then back up the database.** With SQLite, copy the whole `data` folder. With PostgreSQL, use `pg_dump`. Earlier versions can't open an upgraded database, so you need this backup if you want to go back.
3. **Update your Compose file** if you wrote your own. The [README](README.md#docker-compose) has a complete example.
   - Pass `AUTH_MODE` and `SECRET_KEY` on to the web app, and also `TRUSTED_HOSTS` if you turn login off.
   - Pass the same `SECRET_KEY` on to the worker. Scheduled syncs don't work without it.
   - Use the image `ghcr.io/cmacnichol/smswebviewer:2.0.0-rc.1` for the web app and the worker. The example in the README ends in `latest`, which is still 1.3.4, and the README of earlier versions had a wrong name.
   - Add the `worker` service if it is missing. Without it, scheduled syncs don't run.
   - Give the web app and the worker the same `DEFAULT_COUNTRY_CODE`. If they differ, messages can be stored twice.
   - Set `start_period: 10m` in both health checks, so that Docker allows for a slow database upgrade.
   - If the app is behind a reverse proxy, pass `TRUSTED_PROXIES` on to the web app, and set it to the proxy's address. The [README](README.md#reverse-proxy) explains how. Without it, everyone shares one limit for failed logins, and the app doesn't know that visitors use HTTPS.
   - If you send notifications to a service on your own network, such as ntfy or Gotify, set `ALLOW_PRIVATE_NOTIFICATION_ADDRESSES=true` for both. This includes Tailscale addresses.
4. **Check your secrets if you use Docker Swarm.** The app now reads them, and a secret wins over an environment variable. It therefore uses the database in your `database_url` secret, which earlier versions ignored.
5. **Start the new version** and open its start address, such as `http://localhost:8000`. If the top of the page still says v1.3.4, reload it.
6. **If login is on and the password of `admin` is still `admin`, log in straight away.** The app asks for a new password, and until you choose one, anyone who can reach the app could do so first. This user's API tokens don't work until then. Afterwards, check the lists of users and API tokens, and remove any you don't recognize.

If you already used login, everyone has to log in once more after the upgrade.

What you may notice afterwards:

- **Scripts that use an API token** get error 403 if they do more than read messages or start a sync. To upload backups or manage the app, they have to [log in with a password](README.md#api-tokens) instead. Existing tokens otherwise work as before, and those without an expiry date still have none.
- **Senders with a name**, such as `GOOGLE`, or with an email address move to conversations of their own, also those you imported before. Scripts and AI assistants find them under that name, for example `BANK24` instead of `24`.
- **Group conversations** are rebuilt, also those you imported before. Scripts and AI assistants find a group under the numbers of its members with `~` in between, such as `+14155550101~+14155550102`, instead of one long number.
- **Who sent each group message** can only come from a backup, and so can contact cards, calendar items and other text files. The next Google Drive sync adds them to the messages you already have, from your newest backup. If you upload your backups, upload the latest one again. No message is stored twice.
- **Google Drive syncs import every new backup** in the folder, not only the newest. Backups up to your last sync before the upgrade count as imported. If each of your backups only has the messages since the one before, earlier versions may have missed some. Upload those files to add them.
- **Google Drive** stays connected, but syncs stop until the web app and the worker have the same private `SECRET_KEY`. The page says so. If you change the key later, everyone has to reconnect.
- **Dashboards** can't show the app in a frame any more, and browsers refuse scripts that a proxy or a service such as Cloudflare adds to its page.
- **Scripts that read CSV exports** need a change, because the files have a [new format](README.md#exports): tabs between the values, and UTF-16 text.
- **Scripts that read the contact list** (`/api/contacts`) also get numbers that only have calls. Their `last_message_date` is `null`, and the new fields `call_count` and `last_call_date` tell about the calls.
- **Scripts that send JSON** have to say so with the header `Content-Type: application/json`.
- **AI assistants that start the MCP server with `docker exec`**, also over SSH, need a [new command and an API token](README.md#testing-the-mcp-server).
- **Alerts may start arriving** for notification addresses you saved earlier, because earlier versions couldn't send any. Alerts for failed syncs are on by default.
- **Outside the US**, the next scheduled sync may add some messages a second time. Earlier versions stored numbers from scheduled syncs under US rules.
- **With several users**, the next Google Drive sync downloads the newest backup again, to add messages that were skipped because another user already had them. Each user's copy takes its own space, and AI tokens that cover all users count every copy.

### Known problems

This is not new in this version:

- **OIDC login** (`AUTH_MODE=OIDC`) doesn't work ([#38](https://github.com/cmacnichol/SMSWebViewer/issues/38)). Use `BASIC`.

### Added

- **Import progress:** The page shows how far an upload or sync is. If a restart or update cuts one short, the page says so, and you can safely repeat it.
- **Senders with a name or an email address** each have their own conversation. Before, their name was lost, and most of them shared one that couldn't be opened. Messages without any number are together under "No number".
- **Group conversations** list their members by name or number, and are the same conversation whatever order a backup has them in. Each message shows who sent it, or "Unknown sender" if the backup doesn't tell. Searching the contacts for someone also finds their groups. Exports, search results and AI assistants name the members and senders too.
- **Numbers that only have calls** are in the contact list and open to their calls. The search, the filters, the total in Settings and AI assistants include them too.
- **Contact cards, calendar items and other text files** in picture messages can be downloaded, and are part of the media export. Before, only the word "null" was left of them.
- **Drafts, failed and unsent messages** are marked in conversations and search results. CSV and PDF exports and AI assistants name them too, instead of calling them sent.
- **Logout Everywhere** in the menu ends all your logins, on every device.
- **Docker secrets:** Private settings can come from Docker secrets, as `docker-stack.yml` always intended.
- **API tokens** can expire. A new one lasts 90 days unless you choose another lifetime, and the list shows when each expires.
- **Settings:** `ADMIN_PASSWORD` sets the first password of a new install, `TRUSTED_HOSTS` the addresses of an install without login, and `TRUSTED_PROXIES` the addresses of your reverse proxy. `MAX_UPLOAD_GB` sets the largest upload (default 4). `LOG_LEVEL` now covers both the web app and the worker, and they don't start if its value is invalid. The Compose files also pass on `TZ`, the time zone for sync schedules, and `docker-stack.yml` passes on `OAUTH_REDIRECT_URI`.
- **Accessibility:** Contacts and search results can be opened with the keyboard, and buttons and fields have labels for screen readers.

### Changed

- **Login is on by default.** A new install shows a random first password once, in the log of the web app. You choose your own when you first log in.
- **API tokens** can only read messages, calls and statistics, export conversations, and start a sync, even if they belong to an admin.
- **The pages about the API** (`/docs`, `/redoc` and `/openapi.json`) need a login.
- **Several users can import the same backup.** Each gets a complete copy. Before, a message that one user had was skipped for everyone else.
- **Large imports** no longer slow the app down, and memory use no longer grows with the size of the backup. Each user has one import at a time.
- **Google Drive syncs** import all new and changed backups in the folder, from the oldest to the newest, and show which one they are at. The first sync of a folder imports all backups in it, which can take hours if there are many large ones. Files that aren't XML backups are skipped, and the page names them.
- **Damaged backups:** Messages before the damaged part are now kept, and the page says how many were added. A damaged backup in Google Drive no longer keeps the others from being imported. The page and the alert name it, and the next sync tries it again.
- **Scheduled syncs pause** while Google Drive is disconnected, and go on with the same schedule once you reconnect.
- **Connecting Google Drive** has to be finished within 10 minutes, and in the browser you started with. Open the app at the address that `OAUTH_REDIRECT_URI` starts with. If something goes wrong, the page explains it.
- **Disconnecting Google Drive** also asks Google to withdraw the app's access. Others who connected the same Google account then have to reconnect.
- **The page loads everything from the app itself**, so it also works without internet access. Only `/docs` and `/redoc` still load a library from another site, which the browser checks before it runs.
- **Failure alerts** are sent once for each problem, not after every failed sync.
- **Attachments** other than common photos, videos and audio, including PDFs, now download instead of opening in the browser. The media ZIP uses the right file extensions.
- **CSV exports** open in Excel with one value in each cell in every region, and show emoji and accents correctly. Text that starts with `=`, `+`, `-` or `@` has an apostrophe in front, including phone numbers such as `'+14155550101`. Scripts that read these files have to remove it.
- **JSON exports** have a new field, `timestamp`, with the exact time in UTC.
- **Removed settings:** `SYNC_SCHEDULE` and `RUN_MIGRATIONS` no longer do anything. You can leave them in your files.

### Fixed

- **Backups with emoji written as two codes** can be imported. Before, one such emoji made the whole file unreadable. Upload the backup again, or let the next Google Drive sync try it.
- **Notifications** are sent. If an address doesn't work, the test button says which one and why.
- **API tokens** can be created from the web page again.
- **Global search** shows its results on phones.
- **Conversations:** Messages keep their line breaks, dark mode covers every dialog, and one readable date label shows while you scroll. Switching contacts quickly always shows the right conversation.
- **Calls** that went to voicemail, or were rejected, blocked or answered on another device, say so. Before, they were shown as incoming. Every call has a visible icon, and calls from hidden numbers are together under "No number".
- **Date labels** show the year.
- **The list of users** is sorted by name.
- **PDF exports** contain every line of long messages. Emoji, and letters that the PDF's font doesn't have, appear as `[?]`.
- **AI assistants** can search for text that is only digits, such as part of a phone number. Starting the MCP server with `docker exec` works again.
- **Your place is kept** in conversations and lists when a sync or upload finishes.
- **Overlapping imports** no longer store attachments twice, and an interrupted import can be repeated without duplicates or gaps.
- **Pictures** in a message keep their order on PostgreSQL.
- **Starting up:** The web app and the worker can start at the same time. Databases created before version 1.2.0 are upgraded completely.
- **Deleting a user** with thousands of picture messages takes seconds instead of minutes.
- **Unreadable backups** show their real error in the log.
- **After an update**, browsers show the new page. Before, they could keep the old one until you reloaded it.

### Security

- **Logins** are signed only with a key that is private to your install.
- **Google Drive connections** can only be completed by the person who started them, and are saved encrypted. Copies of the database from before the upgrade contain the earlier login without encryption. To make that useless, disconnect Google Drive after the upgrade and connect it again.
- **Logging out** also ends the login on the server, and changing your password ends your logins on all other devices.
- **Failed logins** are limited: after 20 within 5 minutes, an address has to wait. Nobody who is logged in is affected, and nobody can lock you out from another address.
- **Behind a reverse proxy**, the app believes the visitor's address and HTTPS only from proxies in `TRUSTED_PROXIES`. Over HTTPS, the browser never sends the login cookie without encryption.
- **Default passwords** are gone. An account that still has the old one can only choose a new password.
- **Without login**, the app answers only at addresses you trust, and refuses requests from other websites.
- **Text** from backups, accounts and servers is always shown exactly as written.
- **Browsers** run only the app's own scripts, and no other site can show the app in a frame.
- **Attachments** never open as a page in the app.
- **API tokens** follow the same rules for AI assistants (MCP) and the web API. Expired tokens are refused, and revoking a token also ends its open connections within about 5 seconds.
- **Uploads** are checked for login and size before anything is stored. Other requests are limited to 64 KB.
- **Notifications** to private and local network addresses are refused unless you allow them.
- **Logs** no longer contain message text, searches, Google login codes or notification addresses. Phone numbers and user names can still appear.
- **The packages** that the app is built on, including the PDF library, are up to date, and every change to this project is checked against known security advisories.

## [1.3.4] - 2026-06-08

### Added
- **OAuth Re-Authentication**: Added a manual "Disconnect" button to the UI to sever Google Drive links.
- **Expiration Handling**: Background sync now gracefully handles expired or revoked Google OAuth tokens. It automatically clears the tokens from the database, halts the sync without crashing, and sends an Apprise notification alert to re-authenticate.
- **Custom OAuth Logo**: Generated and included a custom 120x120 app logo for the Google Cloud Consent screen.
- **GitHub Link**: Added a subtle link to the GitHub repository in the application footer.

### Changed
- **Responsive Toolbars**: Re-engineered the application header, sync status bar, and chat toolbars to wrap gracefully on smaller mobile screens.

### Fixed
- **Documentation**: Expanded the `README.md` to explicitly detail how to bypass the "Verification Required" warning when publishing the OAuth Consent Screen to permanently prevent 7-day token expirations.

## [1.3.3] - 2026-06-06

### Added
- **Configurable Log Levels:** Added backend support for the `LOG_LEVEL` environment variable. You can now set `LOG_LEVEL=DEBUG` in your Docker configuration for verbose backend logging.

### Fixed
- **Global Search Deep-Linking Bug:** Fixed a Javascript variable scoping bug that prevented the chat window from rendering enough historical messages to reach deep search results, causing the scroll-to-message feature to fail silently on older messages.
- **Frontend Debugging:** Added frontend `console.debug` statements to track search-jump failures.

## [1.3.2] - 2026-06-06

### Fixed
- **Global Search Jump Bug (PostgreSQL):** Fixed an issue where clicking a global search result on PostgreSQL databases would fail to jump to the message or jump to the wrong message. This was caused by overlapping auto-incrementing IDs between the SMS and MMS tables. The UI now uses a composite ID (`source-id`) to uniquely identify and target messages.

## [1.3.1] - 2026-06-06

### Changed
- **Global Search UI & Context Navigation:** The global search results now display the phone number next to contact names for better clarity with unsaved numbers. Clicking on a search result now intelligently jumps the chat window directly to that specific message in the conversation thread and highlights it, providing instant context.

## [1.3.0] - 2026-06-03

### Added
- **Multi-Provider Notifications:** Integrated the Apprise framework to deliver robust background notifications whenever a Google Drive sync succeeds or fails. Supports Discord, Telegram, Pushover, Slack, and almost 100 other services.
- **Notification Settings UI:** Added a new Notifications configuration pane in the Settings modal, allowing users to define their webhook URLs, toggle success/failure alerts, and send live test notifications directly from the browser.

## [1.2.2] - 2026-06-01

### Added
- **Version Badge:** Added a visible version number badge to the top right of the navigation header that adapts seamlessly to both light and dark modes.

### Fixed
- **PostgreSQL Strict Enforcement Fixes:** Added aggressive data sanitization to the XML parser to prevent PostgreSQL DBAPI crashes caused by corrupted or unbounded Android backup data:
  - Strips NULL bytes (`\x00`) from all parsed strings to prevent `DataError: invalid byte sequence`.
  - Clamps all `SmallInteger` fields (`type`, `msg_box`, `read`, `status`, `presentation`) to safe Postgres bounds (-32768 to 32767).
  - Clamps all standard `Integer` fields (`duration`, `sub_id`) to safe Postgres bounds (-2147483648 to 2147483647).

## [1.2.1] - 2026-06-01

### Added
- **Audit Logging:** Added comprehensive server-side audit logs to track successful/failed authentication attempts, manual XML uploads, data exports (CSV/JSON/ZIP), API token creation/revocation, user deletion, and MCP client SSE connections.

### Fixed
- **PostgreSQL Sync Crash:** Fixed a `StringDataRightTruncationError` that occurred exclusively on PostgreSQL databases when a user's phone locale generated a `readable_date` string longer than the schema's 64-character limit. The string is now safely truncated during ingestion, allowing the sync pipeline to complete successfully.

## [1.2.0] - 2026-06-01

### Added
- **API Token Expiration:** Tokens now support explicit expiration dates (e.g., 30 days) for improved security.
- **Bulk Token Revocation:** Added UI and API support (`DELETE /api/user/tokens/all`) to immediately revoke all active tokens.
- **Client-Side Upload Validation:** The UI now warns you if an uploaded XML file exceeds the 4 GB limit before making a wasteful network request.

### Changed
- **XML Streaming Security:** Upgraded the XML ingestion pipeline to use the highly secure `DefusedXMLParser` directly integrated with Python's native `iterparse()`, protecting against advanced XXE and Billion Laughs bypasses without sacrificing streaming speed.
- **Media Exports (ZIP):** Completely rewrote the `export_media` endpoint to stream attachments from PostgreSQL directly to disk in batches, preventing Out-Of-Memory (OOM) crashes on large multi-gigabyte media exports.
- **Search Boundaries:** Enforced `min_length=1` and `max_length=500` limits for the `q` query parameter across global search and MCP search tools to prevent payload abuse.
- **Export Consistency:** CSV and JSON exports now successfully combine and sort both SMS and MMS messages together in a unified conversation log.

### Fixed
- Fixed an SQLite-specific `strftime` incompatibility in `get_communication_frequency` that caused the MCP tool to fail when using a PostgreSQL backend.
- Fixed a silent failure where the background scheduler cron expressions were not properly validated before saving to the database.
- Fixed an issue where the file upload endpoint didn't properly enforce the chunk size limit, resulting in 413 Payload Too Large HTTP exceptions explicitly.
- Fixed timezone comparison `TypeError` crashes during token authentication by ensuring all datetimes are UTC-aware.
