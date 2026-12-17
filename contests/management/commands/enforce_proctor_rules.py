"""Sweep active registrations and apply the auto-DQ proctoring rules.

Vercel has no background workers, so enforcement is lazy (on each request)
PLUS this sweep for students whose browser has gone completely silent.
Run every minute via Vercel Cron / cron:

    python manage.py enforce_proctor_rules
"""
from django.core.management.base import BaseCommand
from django.utils import timezone

from contests.models import Registration
from contests.views import enforce_proctor_rules


class Command(BaseCommand):
    help = "Auto-disqualify entries whose stream stop / heartbeat gap exceeded the contest rules."

    def handle(self, *args, **opts):
        now = timezone.now()
        qs = (
            Registration.objects.filter(
                contest__status="published",
                contest__starts_at__lte=now,
                contest__ends_at__gte=now,
                track="full",
                payment_status__in=["paid", "waived"],
                disqualified=False,
            )
            .select_related("contest", "user")
        )
        checked = dq = 0
        for reg in qs.iterator():
            checked += 1
            if enforce_proctor_rules(reg):
                dq += 1
                self.stdout.write(f"auto-DQ: {reg.user.email} @ {reg.contest.slug}")
        self.stdout.write(self.style.SUCCESS(f"Checked {checked} active entries, disqualified {dq}."))
