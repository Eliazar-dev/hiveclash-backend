"""Paystack payments. With no PAYSTACK_SECRET_KEY set, a simulated flow is used (dev/tests only).

Paystack amounts are in the currency's smallest unit, so KES 500 is sent as 50000.
Check in your Paystack dashboard which payment channels (card, M-Pesa, etc.) are enabled for your account.
"""
import hashlib
import hmac
import logging
import uuid

import requests
from django.conf import settings
from django.db import transaction

from .models import Payment, Registration

log = logging.getLogger(__name__)
API = "https://api.paystack.co"


def _headers():
    return {"Authorization": f"Bearer {settings.PAYSTACK_SECRET_KEY}", "Content-Type": "application/json"}


def start_payment(registration, email):
    """Create a Payment row and return {reference, authorization_url, simulated}."""
    reference = f"TCH-{uuid.uuid4().hex[:14].upper()}"
    amount = registration.amount_kes
    Payment.objects.create(registration=registration, reference=reference, amount_kes=amount)
    if not settings.PAYSTACK_SECRET_KEY:
        return {"reference": reference, "authorization_url": f"{settings.PAYSTACK_CALLBACK_URL}?reference={reference}&simulated=1", "simulated": True}
    body = {
        "email": email,
        "amount": int(amount * 100),
        "currency": settings.PAYSTACK_CURRENCY,
        "reference": reference,
        "callback_url": settings.PAYSTACK_CALLBACK_URL,
        "metadata": {"registration": str(registration.uid), "contest": registration.contest.slug},
    }
    r = requests.post(f"{API}/transaction/initialize", json=body, headers=_headers(), timeout=20)
    r.raise_for_status()
    data = r.json()["data"]
    return {"reference": reference, "authorization_url": data["authorization_url"], "simulated": False}


@transaction.atomic
def mark_paid(reference, raw=None):
    """Idempotent. Returns the Registration, or None if the reference is unknown."""
    try:
        pay = Payment.objects.select_for_update().select_related("registration").get(reference=reference)
    except Payment.DoesNotExist:
        return None
    if pay.status != "success":
        pay.status = "success"
        pay.raw = raw or pay.raw
        pay.save(update_fields=["status", "raw"])
    reg = pay.registration
    just_paid = reg.payment_status == Registration.Pay.PENDING
    if just_paid:
        reg.payment_status = Registration.Pay.PAID
        reg.save(update_fields=["payment_status"])
    if just_paid:
        try:
            from . import mail

            mail.send_receipt_email(reg, pay)
        except Exception:
            log.exception("receipt email failed for %s", reg.user.email)
    return reg


def verify_with_paystack(reference):
    """Ask Paystack if a reference was paid, and the amount matches. Returns True/False."""
    r = requests.get(f"{API}/transaction/verify/{reference}", headers=_headers(), timeout=20)
    r.raise_for_status()
    data = r.json().get("data", {})
    try:
        pay = Payment.objects.get(reference=reference)
    except Payment.DoesNotExist:
        return False
    expected = int(pay.amount_kes * 100)
    return data.get("status") == "success" and int(data.get("amount", -1)) == expected


def valid_webhook_signature(raw_body: bytes, signature: str) -> bool:
    if not settings.PAYSTACK_SECRET_KEY or not signature:
        return False
    digest = hmac.new(settings.PAYSTACK_SECRET_KEY.encode(), raw_body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(digest, signature)
