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
Tests: `DJANGO_DEBUG=1 python manage.py test contests` (15 tests, judge is mocked).

## Admin (everything editable)
Entry fee, prizes 1/2/3, languages, times, freeze minutes, team size, tracks, proctoring on/off, problems, test cases, hints. Admin actions: mark top 5 as pending live verification, verify passed/failed, disqualify.

## Environment
See `.env.example`. Key ones: `DJANGO_SECRET_KEY`, `DATABASE_URL` (Neon), `ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS`, `JUDGE0_URL`, `JUDGE0_AUTH_TOKEN`, `JUDGE_MODE` (sync or thread), `PAYSTACK_SECRET_KEY`, `PAYSTACK_CALLBACK_URL`.

## Payments
Paystack, amounts in the smallest unit (KES 250 → 25000). Webhook: `POST /api/payments/webhook/paystack/`, signature checked (HMAC-SHA512) and the amount is verified. With DEBUG on and no Paystack key, a simulated payment endpoint is available for testing. Check in your Paystack dashboard which channels (card, M-Pesa) are enabled for your account.

## Deploy
Run on a normal server or container host (Render, Railway, a VPS) with gunicorn: `gunicorn config.wsgi`. Do **not** use Vercel serverless for this API: judging and recording uploads are long requests. Judge0 runs on its own server (see contest-judge).

## Proctoring recordings
Currently chunks are stored through Django's default file storage (`MAX_CHUNK_BYTES` caps size). For the real event move to S3-compatible storage (see DEVIN_PROMPT.md).
