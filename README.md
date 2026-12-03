# EDH Tracker

A mobile-first Commander life and game tracker. The frontend is a React/Vite PWA; the API is Flask with Neon Postgres.

## Backend setup

Install the backend dependencies and start the local API:

```sh
uv sync
uv run python main.py
```

The API listens on port `8000`. Python `3.12` is selected by `.python-version`. The project is an application, not an installable Python package.

### Test locally against a Neon branch

To keep the hosted Render app on production, run both the API and frontend locally.
In a PowerShell terminal, paste the **pooled** connection string for the test branch
when prompted, then start the API:

```powershell
$secureUrl = Read-Host "Pooled connection string for the test branch" -AsSecureString
$env:DATABASE_URL = [System.Net.NetworkCredential]::new("", $secureUrl).Password
$env:WRITE_PASSCODE = "local-dev"
uv run python main.py
```

In a second terminal from the repo directory, point Vite at that local API and start
the frontend:

```powershell
"VITE_API_BASE=http://127.0.0.1:8000" | Set-Content .env.local
npm run dev
```

Open the localhost URL Vite prints. On the first write, enter `local-dev` as the
passcode. `.env.local` is git-ignored. This changes only the local frontend and API;
the Render service continues to use its existing `DATABASE_URL`.

The Render deployment still installs from `requirements.txt`; keep its runtime dependencies aligned with `pyproject.toml`. CI checks the uv lockfile with `uv sync --locked`.

## Historical Sheets backfill

The one-time importer has extra dependencies that are excluded from a normal sync:

```sh
uv sync --extra backfill
uv run --extra backfill python scripts/backfill_postgres.py
```

The backfill truncates the application tables before importing. Do not run it against a database containing production data.

## Frontend setup

```sh
npm install
npm run dev
```

Use `npm run lint` and `npm run build` for the frontend checks.
