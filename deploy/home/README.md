# Equal — Home Server (`nest`) Deployment Guide

Production runs on `root@nest` under `/opt/isl/src/deploy/home` with Docker Compose.
Ports bind to the NetBird address (`TS_IP`), and `hawk` terminates public TLS and forwards LiveKit media.

## 1. Environment setup

Copy `.env.example` to `.env` next to `compose.yml` and fill in secrets:

```bash
cp .env.example .env
```

Key variables:
- `TS_IP` — nest's NetBird IP (`100.126.222.47`)
- `DATA_DIR` — host persistence root (`/opt/isl/data`)
- `SECRET_KEY`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`
- `GOOGLE_MAPS_SERVER_KEY`, `PUBLIC_GOOGLE_MAPS_BROWSER_KEY`
- `NVIDIA_NIM_API_KEY` — optional server-side LLM proxy key
- `FCM_ENABLED=true`, `FCM_PROJECT_ID` — Firebase Cloud Messaging v1 push notifications
- `AUDIO_ANALYSIS_ENABLED=true`, `AUDIO_SCREAM_THRESHOLD`, `AUDIO_FEAR_THRESHOLD`, `AUDIO_DISTRESS_THRESHOLD`

## 2. Configure FCM on Nest

1. In Firebase Console → **Project settings → Service accounts → Generate new private key**, download the JSON key.
2. Copy it to `/opt/isl/data/api/firebase-service-account.json` on `nest` (`chmod 640`, readable by the container's `app` user).
3. Ensure `FCM_ENABLED=true` is set in `.env` (`compose.yml` mounts `${DATA_DIR}/api:/data` and sets `FCM_SERVICE_ACCOUNT_FILE=/data/firebase-service-account.json`).
4. In the mobile app (`isl-app`), place the matching `google-services.json` at `isl-app/androidApp/google-services.json` before building the release APK.

Without the service account file, FCM degrades cleanly to a no-op and all other features continue working.

## 3. Voice & Sign Models Cache

`compose.yml` mounts persistent host volumes into the `isl` container:
- `${DATA_DIR}/models:/app/models` — ISL sign recognition checkpoints
- `${DATA_DIR}/hf-cache:/root/.cache/huggingface` — Hugging Face audio models (AST, wav2vec2 emotion, Whisper small)

`ISL_AUDIO_PRELOAD=true` warms up the audio models in the background on container start without blocking `/api/health`.

## 4. Deploy / Update

Run on `nest` as root from any directory:

```bash
/opt/isl/src/deploy/home/deploy.sh
```

Or deploy without `git pull` (e.g. after `rsync`):

```bash
SKIP_PULL=1 /opt/isl/src/deploy/home/deploy.sh
```

`deploy.sh` pulls latest code, rebuilds/restarts containers, waits for `/health`, verifies `alembic upgrade head` (through `0011_system_settings`), and checks sign + audio model readiness.

## 5. Post-Deploy Smoke Checks

```bash
# API + DB health
curl -fsS https://islb.aster0.dev/health

# Mobile app pre-flight (sign model loaded)
curl -fsS https://islb.aster0.dev/app/health

# Officer system health (DB, recognition, FCM, storage, LiveKit)
curl -fsS -H "Authorization: Bearer $OFFICER_TOKEN" \
  https://islb.aster0.dev/api/v1/officer/system/health

# Live voice detection pipeline smoke test
curl -fsS -H "Authorization: Bearer $OFFICER_TOKEN" \
  -F "file=@sample.m4a" \
  https://islb.aster0.dev/api/v1/officer/voice/test
```

## 6. Seed Demo Accounts (Optional, First Setup Only)

```bash
cd /opt/isl/src/deploy/home
docker compose exec -T api python -m app.seed
```
