# Free Fire Like API

Asynchronous FastAPI service for Free Fire player profile queries and high-throughput like dispatch, engineered with modular single-file OB configuration, adaptive AIMD rate control, keep-alive connection pooling, and dual-mode `cron-job.org` token refresh.

---

## Architecture

```mermaid
flowchart TD
    Cron["cron-job.org / Operator"] --> Routes["FastAPI Router (api/routes.py)"]
    Client["API Client"] --> Routes
    Routes --> Auth["Constant-Time Auth (api/security.py)"]
    Auth --> Coord["Single-Flight RefreshCoordinator"]
    Auth --> Disp["Keep-Alive LikeDispatcher"]

    OB["config/ob_profile.json + .env"] --> Settings["SettingsManager (config/settings.py)"]
    Settings --> Crypto["core/crypto.py"]
    Settings --> Proto["core/protocol.py + core/wire_proto.py"]
    Settings --> Coord
    Settings --> Disp

    Coord --> Rate["AIMD + TokenBucket (core/rate_control.py)"]
    Coord --> GAuth["GarenaAuthClient (core/auth_client.py)"]
    Coord --> Store["TokenStore (core/token_store.py)"]
    Disp --> Rate
    Disp --> Store
    Disp --> Notif["Non-Blocking Notifier (core/notifier.py)"]
    Coord --> Notif
```

### Cluster Routing

| Cluster | Regions | Notes |
| :--- | :--- | :--- |
| `GLOBAL_BP` | `BD`, `PK`, `SG`, `ME`, `ID`, `VN`, `TH`, `TW`, `EU`, `RU`, `GLOBAL` | Shared backend cluster — any `BD`/`PK`/`SG`/etc. account can like any target in this cluster |
| `IND` | `IND`, `INDIA` | Isolated cluster — requires `IND` sender accounts |
| `AMERICAS` | `BR`, `US`, `NA`, `SAC` | Isolated cluster — requires `BR`/`US`/`NA`/`SAC` sender accounts |

---

## Setup & Running

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and set `API_KEY` (and optional Telegram credentials).
3. Place sender accounts in `data/accounts.json` (or configure comma-separated files in `ACCOUNTS_FILES`).
4. Start the server:
   ```bash
   python app.py
   ```
   Or via uvicorn directly:
   ```bash
   uvicorn app:app --host 0.0.0.0 --port 8000 --workers 1
   ```

---

## OB Update Runbook (Single-File Maintenance)

After every Free Fire OB update, **do not modify core Python modules**. Update only [config/ob_profile.json](config/ob_profile.json):

1. Update `ob_version`, `app_version`, `client_version_code`, and header versions (`unity_version`, `like_unity_version`, `msdk_version`, `ga_sv`).
2. Update `clusters.*.login_url`, `clusters.*.gateway_url`, or `endpoints.*` if Garena rotated hostnames.
3. Update `crypto.aes_key_utf8`, `crypto.aes_iv_utf8`, or `fingerprint.*` if keys/signatures changed.
4. Hot-reload without restarting:
   ```bash
   curl -X POST "http://localhost:8000/api/v1/admin/reload" -H "X-API-Key: $API_KEY"
   ```
   Every OB field can also be overridden via environment variables (see `.env.example`).

---

## Configuring `cron-job.org` (Zero 30s Timeouts)

Two refresh modes are supported on `GET /api/v1/cron/refresh`:

- **Background mode (default — recommended for always-on hosts)**:
  - URL: `GET /api/v1/cron/refresh?key=<API_KEY>` (schedule every 4–6 hours).
  - Returns HTTP **`202 Accepted` in `<50ms`**, runs single-flight AIMD-paced refresh with 429 retries and recovery pass in the background, saves atomically to disk, and sends a Telegram summary on completion.
  - Check live progress or last error breakdown at `GET /api/v1/cron/refresh/status?key=<API_KEY>`.
- **Synchronous incremental mode (`<25s` hard budget)**:
  - URL: `GET /api/v1/cron/refresh?mode=sync&budget=24&key=<API_KEY>` (schedule every 30–60 minutes).
  - Prioritizes missing, expired, and soon-expiring tokens (skipping fresh tokens with >2h TTL), stops cleanly before 24s, persists progress atomically, and returns HTTP `200 OK` with `remaining_due`.

Standalone CLI refresh:
```bash
python refresh_tokens.py
python refresh_tokens.py --force --include-quarantined
```

---

## API Endpoints Reference

| Endpoint | Method | Auth | Description |
| :--- | :--- | :--- | :--- |
| `/` | `GET` | Public | Service status and active `ob_version` |
| `/health` | `GET` | Public | Health check and active token count |
| `/api/v1/like` | `GET` | Required | Dispatches likes (`uid`, `region`, optional `count`) |
| `/api/v1/profile` | `GET` | Required | Queries player profile with rotating token failover |
| `/api/v1/tokens/status` | `GET` | Required | Pool health, per-cluster counts, refresh, notifier & last dispatch telemetry |
| `/api/v1/tokens/failures` | `GET` | Required | Non-active/quarantined account audit list (UID, status, fail count, reason) |
| `/api/v1/cron/refresh` | `GET` | Required | Triggers token refresh (`mode=background\|sync`, `budget`, `force`, `include_quarantined`) |
| `/api/v1/cron/refresh/status` | `GET` | Required | Current/last refresh job progress and error breakdown |
| `/api/v1/cron/ping` | `GET` | Required | Authenticated health and expiry summary |
| `/api/v1/admin/reload` | `POST` | Required | Hot-reloads `config/ob_profile.json`, `.env`, and accounts |
| `/like`, `/refresh` | `GET` | Required | Authenticated legacy aliases (`X-API-Key`, `?key=`, or `?api_key=`) |

## License

MIT License — see [LICENSE](LICENSE).
