# VibeML Studio (MVP)

Subscription web app on top of the existing engines — training is **not**
reimplemented here:

- Engine: `../model-train-agent` (`vsptrainagents`) — `RemoteTrainingJob`,
  dataset clean/audit/group-safe split, planner, eval gate, LoRA merge + GGUF.
- CLI/SDK (`../vibeml`, BYO-key flow) is untouched.

Stdlib-only Python (no pip installs needed for the mock path), SQLite, one
static frontend. The Studio UI (`../Vibe-ML-Studio`) is a React/Vite app that
needs its own servers; per the brief ("otherwise build a clean minimal web
app. Do not depend on it running") this MVP ships a dependency-free page with
the same dark-card look instead of wiring that app in.

## Run locally

```bash
cp .env.example .env          # fill in keys later; mock mode needs none
python3 -m vibeml_hosted      # http://127.0.0.1:8000
python3 scripts/mock_e2e.py   # dry-run end-to-end, zero GPU spend
python3 -m pytest tests -q    # auth / upload limits / credits / job flow / HF token
```

Set `VIBEML_RUNNER=real` + `JARVIS_LABS_API_TOKEN` (pooled key, server env
only) to run on real JarvisLabs GPUs via `RemoteTrainingJob`.

## Environment variables

| Variable | Purpose |
|---|---|
| `JARVIS_LABS_API_TOKEN` | Pooled GPU key. Server-side only, never sent to the browser. |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`, `LLM_PROVIDER` | OpenAI-compatible agent-guidance provider (`auto` → mock when no key). |
| `HF_TOKEN`, `HF_ORG_NAMESPACE` | Org fallback token for `vibeml-users/<model>` publishing. Empty ⇒ download-only default. |
| `DATABASE_URL` | `sqlite:///...` for the MVP (Postgres is the documented prod swap). |
| `VIBEML_SECRET_KEY` | Encrypts user HF tokens at rest; change per deployment. |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`, `GOOGLE_PROVIDER` | Google sign-in (OAuth2 code flow). `auto` uses real Google when keys are set, else a **local mock account chooser** (no network, `mock:<email>` codes — never sends a placeholder client_id to Google, which would fail with `401 invalid_client`). Redirect URI default is derived from the request Host. To enable real Google: create a Web OAuth client in Google Cloud Console with redirect URI `http://127.0.0.1:8000/api/auth/google/callback`, put ID+secret in `.env`, restart. |
| `VSP_ENGINE_PATH` | Checkout of `model-train-agent` (default `../model-train-agent`). |
| `VIBEML_RUNNER` | `mock` (default, dry-run) or `real`. |
| `INR_PER_USD`, `CREDIT_MARKUP`, `LLM_USD_PER_1K_TOKENS`, `STARTER_GRANT_CENTS`, `MAX_UPLOAD_MB`, `JOB_TIMEOUT_SEC` | Metering knobs (see below). |

## Architecture

```text
Browser (static/index.html+app.js, poll every 3s)
  |  cookie / Bearer auth, JSON
vibeml_hosted/app.py  ThreadingHTTPServer API
  |-- auth (pbkdf2 passwords, hashed session tokens, SQLite)
  |-- datasets: upload (.jsonl/.json/.csv/.tsv) -> engine convert->clean/audit/split (group-safe, overlap=0)
  |             -> optional LLM guidance (server key) -> plan (GPU+cost)
  |-- jobs: confirm -> credit hold -> queue
  v
vibeml_hosted/worker.py  single serialized worker thread
  |-- engine.run_training_job(view: mock=FakeTransport / real=JarvisTransport)
  |     -> vsptrainagents RemoteTrainingJob (stage->install->spawn->poll->auto-pause)
  |        markers: TRAIN_START / TRAIN_EPOCH / EVAL_GATE / TRAIN_SUCCESS|FAILED
  |-- settle credits, store metrics.json receipt, retention-delete dataset
  v
artifacts/<job>/  merged model + GGUF + metrics.json
  download: authenticated ownership-checked GET (prod: signed object-storage URL)
```

## How credits are metered

1 credit-cent = $0.01. Signup grants the $5 starter pool (500c, `grant` row).

- **GPU**: `cents = ceil( minutes/60 × GPU_INR_PER_HOUR × CREDIT_MARKUP / INR_PER_USD × 100 )`
  using the planner's own list prices (A30 ₹38.88/hr). Worked example at
  defaults (₹83.5/$, ×1.4 markup): 60 min on A30 = 38.88/83.5×1.4 = $0.652 → **66c**.
  A hold for the *estimated* cost is placed at confirm; at settle the actual
  GPU minutes (runner timestamps; mock mode simulates `MOCK_GPU_MINUTES`)
  are charged and the difference refunded (`gpu_settlement` ledger row).
- **LLM**: guidance tokens (provider `usage`, else estimated) ×
  `LLM_USD_PER_1K_TOKENS`, charged at guidance time (`llm_charge` row).
- Every movement is a `credit_ledger` row `(user, job, gpu_minutes,
  llm_tokens, cost)` in the same transaction as the balance update.
  `GET /api/credits` shows the ledger; each job carries a cost receipt.
- **Fair-use caps (starter, no unlimited GPU)**: 50 MB / 20k samples per
  upload, 120 GPU-min per job, 10 epochs, 1 concurrent job. Jobs that would
  exceed balance or caps are rejected before any GPU is provisioned.

## Security notes

- Provider/JarvisLabs keys live only in server env; responses never include them.
- User HF tokens: asked **only at the publish step**, validated, encrypted at
  rest (`VIBEML_SECRET_KEY`-derived authenticated cipher), used for that one
  push, and deleted afterwards. No token ⇒ download (default) or, if
  configured, publish under `vibeml-users/<model>` for later transfer.
- Real mode refuses to adopt a running instance (pooled isolation): each job
  provisions its own instance and auto-pauses only what it created. One
  serialized worker enforces this in the MVP.
- Dataset files are deleted after the job when the user's retention toggle is
  on (default); audit/split reports and `metrics.json` remain as receipts.

## Deliberate MVP limits / prod swaps

SQLite → Postgres; in-process thread → real queue; local artifact dir →
object storage + signed URLs; stdlib token cipher → KMS/Fernet; single
worker → per-job instance pool with explicit (non-adopting) provisioning.
