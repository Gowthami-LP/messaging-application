# Messaging Application

A FastAPI messaging backend with a static HTML/CSS/JavaScript frontend, MongoDB persistence, WebSocket delivery, media uploads, and configurable thread/process workers.

## Project layout

```text
backend/
  app/                FastAPI application, routes, schemas, services, and database code
  tests/
    unit/             Isolated service, route, and utility tests
    integration/      API workflows and database-backed tests
  scripts/            Optional backend command-line utilities
  Dockerfile          Backend container build
  requirements*.txt   Runtime and development dependencies
frontend/             Browser client served by FastAPI at /ui/
docs/                 Project documentation and supplied PDF documents
uploads/              Local upload storage (contents are ignored by Git)
.github/workflows/    CI quality and security checks
```

## Run locally

1. Copy `.env.example` to `.env` and set a private `JWT_SECRET_KEY`.
2. Start MongoDB locally on `localhost:27017`.
3. Install and start the API:

   ```powershell
   python -m venv venv
   .\venv\Scripts\Activate.ps1
   pip install -r backend/requirements.txt
   uvicorn --app-dir backend app.main:app --reload
   ```

4. Open <http://localhost:8000/ui/>. The OpenAPI page is at <http://localhost:8000/docs>.

## Sign in with a passkey

Sign in normally once, open **Account**, and choose **Add passkey**. Your browser
will ask you to create or select a passkey using a device unlock method (such as
Windows Hello, Touch ID, a security key, or a passkey manager). The authenticator
creates and keeps the private key; PulseChat stores only its public key. Next time,
choose **Sign in with a passkey** on the login screen to sign in without typing
your password.

Passkeys require a secure browser context: HTTPS in deployment, or `localhost`
for local development. Configure `PASSKEY_RP_ID` to the host/domain (for example
`chat.example.com`) and `PASSKEY_ORIGIN` to the exact browser origin including
scheme and port (for example `https://chat.example.com`). For local development,
the defaults are `localhost` and `http://localhost:8000`; when using
`http://127.0.0.1:8000`, set `PASSKEY_RP_ID=127.0.0.1` and
`PASSKEY_ORIGIN=http://127.0.0.1:8000`.

For an optional WebSocket terminal client, install the development requirements and run:

```powershell
Push-Location backend
pip install -r requirements-dev.txt
Pop-Location
python backend/scripts/ws_client.py --receiver <recipient-mongodb-id>
```

## Profile, safety, presence, and calling APIs

All routes below require `Authorization: Bearer <token>` unless noted.

| Method and path | Purpose |
| --- | --- |
| `PATCH /users/me/profile` | Update the current user's username (`{"username":"..."}`). |
| `PATCH /users/me/settings` | Update read receipts and notification preference. |
| `GET /users/{user_id}/presence` | Get the authenticated user's online/offline state. |
| `GET /users/me/blocked` | List blocked users. |
| `POST /users/{user_id}/block` / `DELETE /users/{user_id}/block` | Block or unblock a user. |
| `POST /users/report` | Submit a user report (`user_id`, `reason`). |
| `POST /calls/signal` | Send an authenticated WebRTC call signal (`to`, `type`, and offer/answer/candidate as needed). |
| `POST /groups` / `GET /groups` | Create a group (`name`, `member_ids`) or list the current user's groups. |
| `POST /groups/{group_id}/members` | Let a group member add users (`user_ids`). |
| `GET /groups/{group_id}/messages` / `POST /groups/{group_id}/messages` | Load or send group chat messages. New group messages are delivered over `/ws`. |

Call signals are delivered to the recipient over the authenticated `/ws` connection. Audio media travels peer to peer using WebRTC; signaling does not relay the audio stream.

## Test and quality checks

```powershell
Push-Location backend
pip install -r requirements-dev.txt
ruff check .
ruff format --check .
bandit -r app
pip-audit -r requirements.txt
Pop-Location

pytest -c backend/pytest.ini -v
pytest -c backend/pytest.ini backend/tests/unit -v
pytest -c backend/pytest.ini backend/tests/integration -v
```

The GitHub Actions workflow also runs Gitleaks, Trivy filesystem and image scans, and a Docker image build.
