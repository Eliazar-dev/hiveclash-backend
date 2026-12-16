# Techive Contests: backend (Django + DRF)

## Run locally
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # set DJANGO_DEBUG=1 for local work
python manage.py migrate
python manage.py createsuperuser
python manage.py seed_demo      # creates "demo-cup" with 2 problems
python manage.py runserver
```
Tests: `DJANGO_DEBUG=1 python manage.py test contests` (16 tests, judge is mocked).

## Judging modes (`JUDGE_MODE`)
- `sync` (dev default): judged inside the request. Simplest for local work.
- `thread`: judged in a background thread after the 202 response.
- `queue`: judged by django-q2. Run `python manage.py qcluster` next to `runserver`
  (uses the Django ORM as broker — no Redis needed). Tune workers with `Q_WORKERS`.

Load test the judging pipeline: `python manage.py load_test --contest demo-cup --count 50`
(creates throwaway users/submissions and times the queue; needs `JUDGE_MODE=queue` + qcluster).

## Admin (everything editable)
Entry fee, prizes 1/2/3, languages, times, freeze minutes, team size, tracks, proctoring on/off, problems, test cases, hints. Admin actions: mark top 5 as pending live verification, verify passed/failed, disqualify.

## Environment
See `.env.example`. Key ones: `DJANGO_SECRET_KEY`, `DATABASE_URL` (Neon), `ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS`, `JUDGE0_URL`, `JUDGE0_AUTH_TOKEN`, `JUDGE_MODE` (sync or thread), `PAYSTACK_SECRET_KEY`, `PAYSTACK_CALLBACK_URL`.

## Payments
Paystack, amounts in the smallest unit (KES 250 → 25000). Webhook: `POST /api/payments/webhook/paystack/`, signature checked (HMAC-SHA512) and the amount is verified. With DEBUG on and no Paystack key, a simulated payment endpoint is available for testing. Check in your Paystack dashboard which channels (card, M-Pesa) are enabled for your account.

## Deploy on Vercel + Neon (same pattern as the main Techive API)

1. Push this folder to its own GitHub repo, then **Add New > Project** in Vercel (framework preset: Other).
2. Environment variables (Production):

| Name | Value |
|---|---|
| `DJANGO_SECRET_KEY` | long random string |
| `DATABASE_URL` | Neon **pooled** connection string (`-pooler` host) |
| `ALLOWED_HOSTS` | `.vercel.app` plus your API domain |
| `CORS_ALLOWED_ORIGINS` | frontend URL, e.g. `https://contest.techiveitsolution.co.ke` |
| `CSRF_TRUSTED_ORIGINS` | API URL |
| `JUDGE0_URL` / `JUDGE0_AUTH_TOKEN` | your Judge0 VPS (see contest-judge) |
| `JUDGE_MODE` | leave unset — Vercel forces `sync` automatically |
| `PAYSTACK_SECRET_KEY` / `PAYSTACK_CALLBACK_URL` | Paystack keys |
| `R2_ACCOUNT_ID` / `R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` / `R2_BUCKET_NAME` | Cloudflare R2 bucket for recordings |

3. Migrations are **not** run on deploy — run once from your machine:
   `DATABASE_URL='postgresql://...pooler...' python manage.py migrate`
   (repeat after releases that add migrations). Create the admin with `createsuperuser` the same way.
4. `JUDGE_MODE` is forced to `sync` on Vercel: judging runs inside the request against Judge0 (`wait=true`, one batch call per submission). `thread`/`queue` modes only work on a normal host. Judge0 timeouts return a "judge busy, retry" verdict, never a 500.
5. Recordings: with the `R2_*` vars set, `POST .../proctor/chunks/presign/` returns a presigned PUT URL; the browser uploads straight to the private R2 bucket, then `POST .../proctor/chunks/` registers it. Reviewers get 5-minute signed GET URLs at `GET /api/staff/contests/<slug>/chunks/<id>/`. Schedule `python manage.py delete_old_recordings --days 30` daily for retention. Set the bucket CORS to allow PUT from your frontend origin.
6. Load test before the event: `python manage.py load_test --contest <slug> --count 50` (needs `JUDGE_MODE=queue` + `qcluster` on a normal host; on Vercel use `JUDGE_MODE=sync` and a script that POSTs 50 submissions — the queue command measures the judging pipeline either way).

## Deploy (normal host / container)
Run on a normal server or container host (Render, Railway, a VPS) with gunicorn: `gunicorn config.wsgi`. Do **not** use Vercel serverless for judging-heavy load unless Judge0 is fast enough — sync mode blocks each request for the judging duration (function limit is 60 s in `vercel.json`). Judge0 runs on its own server (see contest-judge).

## Proctoring recordings
Currently chunks are stored through Django's default file storage (`MAX_CHUNK_BYTES` caps size). For the real event move to S3-compatible storage (see DEVIN_PROMPT.md).

## Dev judge (no Judge0)
With `JUDGE0_URL` empty and `DJANGO_DEBUG=1`, submissions in Python (id 71) and JavaScript (id 63) are executed locally in a subprocess — fine for demos, NOT a sandbox. All other languages report `judge_error` until Judge0 is configured. When Judge0 is set, all test cases of a submission go in ONE `/submissions/batch` call.
