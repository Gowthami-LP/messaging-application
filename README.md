# Messaging Application

A FastAPI messaging backend with a static HTML/CSS/JavaScript frontend, MongoDB persistence, WebSocket delivery, media uploads, and configurable thread/process workers.

## Project layout

```text
app/                  FastAPI application, routes, schemas, services, and database code
frontend/             Browser client served by FastAPI at /ui/
tests/                API, service, and feature tests
scripts/              Optional command-line utilities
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
   pip install -r requirements.txt
   uvicorn app.main:app --reload
   ```

4. Open <http://127.0.0.1:8000/ui/>. The OpenAPI page is at <http://127.0.0.1:8000/docs>.

For an optional WebSocket terminal client, install the development requirements and run:

```powershell
pip install -r requirements-dev.txt
python scripts/ws_client.py --receiver <recipient-mongodb-id>
```

## Test and quality checks

```powershell
pip install -r requirements-dev.txt
pytest -v
ruff check .
ruff format --check .
bandit -r app
pip-audit -r requirements.txt
```

The GitHub Actions workflow also runs Gitleaks, Trivy filesystem and image scans, and a Docker image build.
