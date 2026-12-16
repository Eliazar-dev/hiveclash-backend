"""Delete proctoring recording chunks older than N days (default 30).

Run on a schedule (cron / Vercel Cron / host scheduler), e.g. daily:
    python manage.py delete_old_recordings --days 30
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from contests.models import RecordingChunk


class Command(BaseCommand):
    help = "Delete recording chunks older than --days (default 30)."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=30)

    def handle(self, *args, **opts):
        cutoff = timezone.now() - timedelta(days=opts["days"])
        qs = RecordingChunk.objects.filter(created_at__lt=cutoff)
        total, freed, failed = qs.count(), 0, 0
        for chunk in qs.iterator():
            try:
                freed += chunk.size_bytes or 0
                chunk.file.delete(save=False)
                chunk.delete()
            except Exception:
                failed += 1
        self.stdout.write(self.style.SUCCESS(
            f"Deleted {total - failed}/{total} chunks older than {opts['days']} days (~{freed / 1e6:.1f} MB), {failed} failures."
        ))
