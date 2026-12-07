# sign-lang

## Production: nest

Production is the Docker Compose stack in `deploy/home`, on the home server (`root@nest`, checkout at `/opt/isl/src`, data in `/opt/isl/data`). Do not deploy this project to Railway; the Railway files left in the repo are from the old setup.

- Deploy, only when asked:

  ```fish
  ssh root@nest /opt/isl/src/deploy/home/deploy.sh
  ```

  It pulls the checked-out branch, rebuilds, runs `alembic upgrade head` in `api`, and checks `/health`, `/app/health` and the audio models. Push the branch first. `SKIP_PULL=1` deploys the files as they are.
- Settings: `deploy/home/.env` on nest; `.env.example` lists them.
- Push notifications need `/opt/isl/data/api/firebase-service-account.json` on nest. Without it push is off and everything else works.
- Logs: `ssh root@nest 'cd /opt/isl/src/deploy/home && docker compose logs --tail 100 api'` (or `isl`, `frontend`).
- Public hosts: API `https://islb.pigeon.aster0.dev`, console `https://isl.pigeon.aster0.dev`.

## Backend checks

`cd backend && uv run pytest && uv run ruff check app tests`

`0001_initial` creates every table from the current models, so a new migration must skip what a fresh database already has (see `0010_device_tokens.py`).

## Seeding the database

- Seed script: `backend/app/seed.py`. It is safe to re-run: it adds missing demo accounts and leaves existing data alone. Demo emails and passwords are in `DEMO_PASSWORDS` / `DEMO_STAFF` in that file (e.g. `admin@example.com`).
- Local: `cd backend && uv run python -m app.seed` (SQLite at `backend/incident.db`).
- Nest: deploys only run `alembic upgrade head`, never the seed. The SQLite DB is on the `/data` volume, so run the seed inside the container:

  ```fish
  ssh root@nest 'cd /opt/isl/src/deploy/home && docker compose exec -T api python -m app.seed'
  ```

  This writes to the production DB, so ask before running it.
- Check whether nest is seeded: a demo login should return 200, not 401.

  ```fish
  curl -s -o /dev/null -w "%{http_code}\n" -X POST https://islb.pigeon.aster0.dev/api/v1/auth/officers/login -H 'content-type: application/json' -d '{"email":"admin@example.com","password":"AdminPass!234"}'
  ```
