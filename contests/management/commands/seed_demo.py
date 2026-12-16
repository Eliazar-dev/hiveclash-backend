"""Creates a demo contest with two sample problems so you can click around in dev.
Usage: python manage.py seed_demo
"""
from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.utils import timezone

from contests.models import Contest, Hint, Problem, TestCase


class Command(BaseCommand):
    help = "Create a demo contest (starts in 2 minutes, runs for 3 hours)."

    def handle(self, *args, **opts):
        now = timezone.now()
        c, created = Contest.objects.get_or_create(
            slug="demo-cup",
            defaults=dict(
                title="Techive Demo Cup",
                tagline="A practice contest to test the system",
                description="Demo contest. Replace with your real event in the admin.",
                rules="1. Work alone unless you registered a team.\n2. No sharing code.\n3. Winners are verified in a short live call before prizes are paid.",
                status="published",
                registration_closes_at=now + timedelta(hours=2),
                starts_at=now + timedelta(minutes=2),
                ends_at=now + timedelta(hours=3),
                entry_fee_kes=Decimal("500.00"),
                prize_1="1st prize [edit in admin]", prize_2="2nd prize [edit in admin]", prize_3="3rd prize [edit in admin]",
                wrong_attempt_penalty=5,
            ),
        )
        if not created:
            self.stdout.write("demo-cup already exists.")
            return
        p1 = Problem.objects.create(contest=c, order=1, title="Double it", points=100, statement="Read an integer N and print N times 2.")
        for i, (a, e, s) in enumerate([(1, 2, True), (5, 10, False), (-4, -8, False), (0, 0, False)], start=1):
            TestCase.objects.create(problem=p1, input_data=f"{a}\n", expected_output=f"{e}\n", is_sample=s, order=i)
        Hint.objects.create(problem=p1, text="Use int(input()).", cost_points=10)
        p2 = Problem.objects.create(contest=c, order=2, title="Sum of a line", points=200, statement="The first line has N. The second line has N integers. Print their sum.")
        for i, (inp, e, s) in enumerate([("3\n1 2 3\n", "6\n", True), ("1\n-5\n", "-5\n", False), ("4\n100 200 300 400\n", "1000\n", False)], start=1):
            TestCase.objects.create(problem=p2, input_data=inp, expected_output=e, is_sample=s, order=i)
        self.stdout.write(self.style.SUCCESS("Created demo-cup with 2 problems."))
