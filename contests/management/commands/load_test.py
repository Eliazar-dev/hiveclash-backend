"""Load test: enqueue N judging tasks at once and report how long they take.

Creates throwaway users + paid lite registrations + submissions directly in the
DB (bypasses HTTP throttles — this measures the judging pipeline, not the API),
enqueues them exactly like SubmitView does, then polls until all are DONE.

Usage:
    python manage.py load_test --contest demo-cup --count 50
Requires JUDGE_MODE=queue and a running `manage.py qcluster`.
"""
import time

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from contests.models import Contest, Problem, Registration, Submission

User = get_user_model()


class Command(BaseCommand):
    help = "Enqueue N submissions at once and time the judging queue."

    def add_arguments(self, parser):
        parser.add_argument("--contest", default="demo-cup")
        parser.add_argument("--count", type=int, default=50)
        parser.add_argument("--problem", type=int, default=None, help="Problem id (default: first)")
        parser.add_argument("--language", type=int, default=71)

    def handle(self, *args, **opts):
        from contests.views import judge_submission  # noqa: F401  (ensures app ready)

        contest = Contest.objects.filter(slug=opts["contest"]).first()
        if not contest:
            raise CommandError(f"Contest {opts['contest']} not found")
        problem = contest.problems.order_by("order").first() if opts["problem"] is None else contest.problems.get(id=opts["problem"])
        n = opts["count"]

        stamp = timezone.now().strftime("%H%M%S")
        regs = []
        for i in range(n):
            u = User.objects.create_user(username=f"load{stamp}-{i}@test.local", email=f"load{stamp}-{i}@test.local", password="x" * 12)
            regs.append(Registration.objects.create(contest=contest, user=u, track="lite", payment_status="paid", amount_kes=0))

        # Correct solution for "Double it" / generic: print(double of first int)
        source = "import sys\nn = int(sys.stdin.readline())\nprint(n * 2)\n"
        subs = [
            Submission.objects.create(registration=r, problem=problem, language_id=opts["language"], source_code=source)
            for r in regs
        ]

        from django_q.tasks import async_task

        t0 = time.monotonic()
        for s in subs:
            async_task("contests.tasks.judge_submission_task", s.id)
        enqueue_s = time.monotonic() - t0

        ids = [s.id for s in subs]
        done = pending = 0
        while True:
            done = Submission.objects.filter(id__in=ids, status=Submission.Status.DONE).count()
            pending = Submission.objects.filter(id__in=ids, status__in=[Submission.Status.PENDING, Submission.Status.RUNNING]).count()
            if done + Submission.objects.filter(id__in=ids, status=Submission.Status.ERROR).count() >= n or pending == 0:
                break
            if time.monotonic() - t0 > 300:
                break
            time.sleep(1)
        total_s = time.monotonic() - t0
        verdicts = {}
        for v in Submission.objects.filter(id__in=ids).values_list("verdict", flat=True):
            verdicts[v] = verdicts.get(v, 0) + 1

        self.stdout.write(self.style.SUCCESS(
            f"{n} submissions on problem {problem.id} ({problem.title}), lang {opts['language']}\n"
            f"  enqueued in {enqueue_s:.2f}s, all finished in {total_s:.1f}s\n"
            f"  verdicts: {verdicts}"
        ))
        if total_s > 30:
            self.stdout.write(self.style.WARNING("Took over 30s — check qcluster workers / Judge0."))
