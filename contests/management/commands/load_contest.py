"""Load a whole contest (settings, problems, hints, test cases) from a JSON file.

Put this file in contests/management/commands/load_contest.py

Usage:
  python manage.py load_contest hiveclash-python-cup.json --starts "2027-01-10 14:00" --hours 3 [--publish] [--replace]

--starts is Nairobi time. Registration closes 30 minutes before the start unless --reg-closes-minutes-before is given.
The contest is created as a DRAFT unless --publish is used. Entry fee, prizes and everything else stay editable in the admin.
"""
import json
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from contests.models import Contest, Hint, Problem, TestCase

CONTEST_FIELDS = ["title", "slug", "tagline", "description", "rules", "allow_teams", "max_team_size",
                  "max_participants", "allowed_languages", "require_proctoring", "allow_lite_track",
                  "freeze_minutes", "wrong_attempt_penalty", "prize_1", "prize_2", "prize_3"]


class Command(BaseCommand):
    help = "Create a contest with its problems and tests from a JSON file."

    def add_arguments(self, p):
        p.add_argument("file")
        p.add_argument("--starts", required=True, help='Start time in Nairobi time, "YYYY-MM-DD HH:MM"')
        p.add_argument("--hours", type=float, default=3.0)
        p.add_argument("--reg-closes-minutes-before", type=int, default=30)
        p.add_argument("--publish", action="store_true")
        p.add_argument("--replace", action="store_true", help="Delete an existing contest with the same slug first")

    @transaction.atomic
    def handle(self, *a, **o):
        with open(o["file"], encoding="utf-8") as f:
            data = json.load(f)
        tz = ZoneInfo("Africa/Nairobi")
        try:
            starts = datetime.strptime(o["starts"], "%Y-%m-%d %H:%M").replace(tzinfo=tz)
        except ValueError:
            raise CommandError('--starts must look like "2027-01-10 14:00"')
        ends = starts + timedelta(hours=o["hours"])
        slug = data["slug"]
        if Contest.objects.filter(slug=slug).exists():
            if not o["replace"]:
                raise CommandError(f"A contest with slug '{slug}' already exists. Use --replace to delete and recreate it.")
            Contest.objects.filter(slug=slug).delete()
        for pr in data["problems"]:
            if not any(t["is_sample"] for t in pr["tests"]) or not any(not t["is_sample"] for t in pr["tests"]):
                raise CommandError(f"Problem '{pr['title']}' needs at least one sample and one hidden test.")
        c = Contest.objects.create(
            **{k: data[k] for k in CONTEST_FIELDS if k in data},
            entry_fee_kes=Decimal(str(data.get("entry_fee_kes", "500.00"))),
            status="published" if o["publish"] else "draft",
            registration_opens_at=None,
            registration_closes_at=starts - timedelta(minutes=o["reg_closes_minutes_before"]),
            starts_at=starts, ends_at=ends,
        )
        n_tests = 0
        for i, pr in enumerate(data["problems"], start=1):
            p = Problem.objects.create(contest=c, order=i, title=pr["title"], statement=pr["statement"], points=pr["points"],
                                       cpu_time_limit=pr.get("cpu_time_limit", 2.0), memory_limit_kb=pr.get("memory_limit_kb", 256000),
                                       editorial=pr.get("editorial", ""))
            for j, t in enumerate(pr["tests"], start=1):
                TestCase.objects.create(problem=p, input_data=t["input_data"], expected_output=t["expected_output"], is_sample=t["is_sample"], order=j)
                n_tests += 1
            for j, (text, cost) in enumerate(pr.get("hints", []), start=1):
                Hint.objects.create(problem=p, text=text, cost_points=cost, order=j)
        self.stdout.write(self.style.SUCCESS(
            f"Created '{c.title}' ({c.status}): {len(data['problems'])} problems, {n_tests} tests. Starts {starts:%Y-%m-%d %H:%M} EAT, ends {ends:%H:%M}."))
