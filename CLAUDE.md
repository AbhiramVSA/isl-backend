# sign-lang

## Seeding the database

- Seed script: `backend/app/seed.py`. It is safe to re-run: it adds missing demo accounts and leaves existing data alone. Demo emails and passwords are in `DEMO_PASSWORDS` / `DEMO_STAFF` in that file (e.g. `admin@example.com`).
- Local: `cd backend && uv run python -m app.seed` (SQLite at `backend/incident.db`).
- Railway: deploys only run `alembic upgrade head`, never the seed. The `api` service (project `isl`) keeps its SQLite DB on the `/data` volume, so run the seed inside the container:

  ```fish
  railway ssh --project 6c9ef6c6-da0f-4c67-a850-e3fa0c5c4461 --service api -- python -m app.seed
  ```

  This writes to the production DB, so ask before running it.
- Check whether Railway is seeded: a demo login should return 200, not 401.

  ```fish
  curl -s -o /dev/null -w "%{http_code}\n" -X POST https://islb.aster0.dev/api/v1/auth/officers/login -H 'content-type: application/json' -d '{"email":"admin@example.com","password":"AdminPass!234"}'
  ```
