# Cardboard Chrome Extension

The Cardboard Chrome extension lets solvers add puzzles and update puzzle status, metas, answers, backsolved state, and notes directly from a puzzle tab or Google Sheet.

## Authentication & Security

- Uses **per-user API tokens** (`Authorization: Bearer cb_...`), hashed with SHA-256 on the server and expiring after 90 days by default (`EXTENSION_TOKEN_TTL_DAYS`).
- Uses a **PKCE-bound verification-code connect flow** (`/api/v1/auth/extension/start` -> `/accounts/extension-auth/<session_id>/` -> `/api/v1/auth/extension/exchange`): tokens never pass through webpage DOM or URLs, no extension IDs need to be hardcoded, and approving requires entering the 8-character code displayed in the extension popup.
- Requires only `activeTab`, `alarms`, and `storage` permissions (no `cookies` permission and no `externally_connectable`).
- Users can view and revoke active extension tokens at `/accounts/extension-tokens/`.

## Local Development (`localhost`)

1. Start Cardboard locally (e.g. `docker compose up --build` or `python manage.py runserver`) on `http://localhost:8000` (or `http://127.0.0.1:8000`).
2. Build the dev extension bundle:
   ```bash
   yarn extension:build:dev
   ```
3. In Chrome, open `chrome://extensions`, enable **Developer mode**, click **Load unpacked**, and select `chrome_extension/dist/dev`.
4. Click the extension icon, select **Local Dev (localhost:8000)** (or enter a custom `http://localhost:<port>` URL), click **Connect to Cardboard**, copy the 8-character verification code into the Cardboard approval tab, and click **Authorize Extension**.

## Production / Puzzle Hunt Packaging

Build the production bundle before zipping for the Chrome Web Store:

```bash
yarn extension:build:prod
```

Zip the contents of `chrome_extension/dist/prod/` (not `chrome_extension/cardboard/` directly). The production manifest strips `http://localhost/*` and `http://127.0.0.1/*` completely, keeping `https://cardboard.rocks/*` in `host_permissions` and `https://*/*` in `optional_host_permissions` for self-hosted Cardboard deployments.
