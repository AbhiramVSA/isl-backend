#!/usr/bin/env bash
# Deploys the stack. Run on nest as root, from anywhere:
#   /opt/isl/src/deploy/home/deploy.sh
# SKIP_PULL=1 deploys the files as they are (e.g. after an rsync).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

[[ -f .env ]] || { echo "Missing $PWD/.env (copy .env.example)" >&2; exit 1; }

# wait_for <seconds> <what> <command...>: retries until the command works.
wait_for() {
  local limit=$1 what=$2 deadline
  shift 2
  deadline=$((SECONDS + limit))
  until "$@" >/dev/null 2>&1; do
    if ((SECONDS >= deadline)); then
      echo "$what is not answering after ${limit}s" >&2
      docker compose ps >&2
      return 1
    fi
    sleep 3
  done
  echo "ok: $what"
}

if [[ "${SKIP_PULL:-0}" != 1 ]]; then
  git pull --ff-only
fi

docker compose up -d --build

api="http://$(docker compose port api 8000)"
isl=(docker compose exec -T isl curl -fsS --max-time 5)

# The API migrates itself before it starts serving, so wait for it: two migrations at once
# would fight over the SQLite file. Running it again afterwards confirms it is at head.
wait_for 120 "API /health" curl -fsS --max-time 5 "$api/health"
docker compose exec -T api alembic upgrade head
docker compose exec -T api alembic current

# The first start downloads several GB of models.
wait_for 900 "sign recognition /api/health" "${isl[@]}" http://127.0.0.1:8000/api/health

audio_health() {
  # Unknown paths answer with the web page, so look for the status field.
  grep -Eq '"status": ?"(ready|cold|degraded)"' <<<"$("${isl[@]}" http://127.0.0.1:8000/api/audio/health)"
}
wait_for 60 "audio /api/audio/health" audio_health

# /app/health answers 200 even when no sign model is loaded, so read the field.
app_health() {
  grep -Eq '"model_loaded": ?true' <<<"$(curl -fsS --max-time 10 "$api/app/health")"
}
wait_for 60 "API /app/health (sign model loaded)" app_health

echo "audio: $("${isl[@]}" http://127.0.0.1:8000/api/audio/health)"
docker compose ps
