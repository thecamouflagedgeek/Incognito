# Run INCOGNITO locally

The local demo runs two development servers: the FastAPI backend on port `8000` and the Vite dashboard on port `5173`.
Use Python 3.12+ and Node.js 20+. Run the backend and dashboard in separate terminals from the repository root.

## 1. Start the backend

Create the environment and install dependencies once:

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements.txt
```

In the first terminal, start the backend:

```bash
cd backend
CHAIN_MODE=offline STUB_ADMIN_KEY=adm ../.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

On Windows PowerShell, from the repository root:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
cd backend
$env:CHAIN_MODE = "offline"
$env:STUB_ADMIN_KEY = "adm"
..\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000
```

The API is ready at http://127.0.0.1:8000; check http://127.0.0.1:8000/health or open
http://127.0.0.1:8000/docs.

## 2. Start the dashboard

In a second terminal, from the repository root:

```bash
cd web
npm install
VITE_API_BASE_URL=http://127.0.0.1:8000 npm run dev -- --host 127.0.0.1 --port 5173
```

On Windows PowerShell:

```powershell
cd web
npm install
$env:VITE_API_BASE_URL = "http://127.0.0.1:8000"
npm run dev -- --host 127.0.0.1 --port 5173
```

Open http://127.0.0.1:5173. The dashboard reads from the backend; keep both terminals running. `npm install` is only
needed the first time (or after frontend dependencies change). To use browser-only mock data instead, start Vite with
`VITE_FORCE_MOCK=true npm run dev` (PowerShell: `$env:VITE_FORCE_MOCK = "true"` first).

## Offline demo notes

Offline mode is for local development with synthetic demo data. It does not verify proofs cryptographically and is not
a demonstration of anonymity. Data is held in memory and resets when the backend restarts. The backend's `adm` stub
admin key is for local development only; never use it in a deployed environment.

To keep offline data across restarts on macOS/Linux, generate an encryption key once from the repository root:

```bash
mkdir -p "$HOME/.incognito"
.venv/bin/python -c "import secrets,base64;print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())" > "$HOME/.incognito/stub.key"
```

Then start the backend with the persistent state settings (from `backend/`):

```bash
CHAIN_MODE=offline STUB_ADMIN_KEY=adm \
STUB_STATE_PATH="$HOME/.incognito/stub_state.json" \
ENCRYPTION_KEY="$(cat "$HOME/.incognito/stub.key")" \
../.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Keep the key private and backed up; losing it makes the saved state unreadable. Live mode requires the appropriate
backend secrets and database/chain configuration; do not use it for this quick local setup.

Useful frontend checks, run from `web/`: `npm run build` and `npm run lint`.
