"""Leaderboard maths. Kept separate and pure so it is easy to test and change.

Rules (v1):
- A submission earns round(points * passed_tests / total_tests) (partial credit).
- For each problem a person's score is their BEST submission score,
  minus wrong_attempt_penalty for every submission made before that best one,
  minus the cost of any hints they unlocked, never below 0.
- A team's score on a problem is the best score among its members.
- Rank by total score (high first). Tie-break: whoever reached their final score EARLIER
  (the time of their last score-improving submission) ranks higher.
"""
from collections import defaultdict

from .models import HintUnlock, Registration, Submission


def build_leaderboard(contest, before=None, include_reg_ids=False):
    regs = list(
        Registration.objects.filter(contest=contest, disqualified=False)
        .exclude(payment_status=Registration.Pay.PENDING)
        .select_related("user", "team")
    )
    reg_by_id = {r.id: r for r in regs}
    problems = list(contest.problems.all())
    problem_points = {p.id: p.points for p in problems}

    subs = Submission.objects.filter(registration__in=regs, status=Submission.Status.DONE).order_by("created_at", "id")
    if before is not None:
        subs = subs.filter(created_at__lt=before)

    hint_cost = defaultdict(int)  # (reg_id, problem_id) -> points spent
    for hu in HintUnlock.objects.filter(registration__in=regs).select_related("hint"):
        hint_cost[(hu.registration_id, hu.hint.problem_id)] += hu.hint.cost_points

    # per (reg, problem): list of (score, created_at) in time order
    history = defaultdict(list)
    for s in subs:
        history[(s.registration_id, s.problem_id)].append(s)

    def net_for(reg_id, problem_id):
        items = history.get((reg_id, problem_id), [])
        if not items:
            return 0, None, False
        best = max(i.score for i in items)
        if best <= 0:
            return 0, None, False
        first_best_index = next(idx for idx, i in enumerate(items) if i.score == best)
        wrong_before = first_best_index  # submissions made before the best one
        net = best - contest.wrong_attempt_penalty * wrong_before - hint_cost.get((reg_id, problem_id), 0)
        net = max(0, net)
        full = best >= problem_points.get(problem_id, 0)
        return net, items[first_best_index].created_at, full

    entities = {}
    for r in regs:
        key = ("team", r.team_id) if r.team_id else ("user", r.user_id)
        e = entities.setdefault(
            key,
            {
                "name": r.team.name if r.team_id else (r.user.get_full_name() or r.user.username),
                "is_team": bool(r.team_id),
                "members": [],
                "regs": [],
            },
        )
        e["regs"].append(r)
        e["members"].append(r.user.get_full_name() or r.user.username)

    rows = []
    for e in entities.values():
        per_problem, total, last_time, solved = {}, 0, None, 0
        for p in problems:
            best_net, best_time, best_full = 0, None, False
            for r in e["regs"]:
                n, t, full = net_for(r.id, p.id)
                if n > best_net or (n == best_net and n > 0 and t and (best_time is None or t < best_time)):
                    best_net, best_time, best_full = n, t, full
            per_problem[str(p.id)] = {"score": best_net, "full": best_full}
            total += best_net
            if best_full:
                solved += 1
            if best_time and (last_time is None or best_time > last_time):
                last_time = best_time
        row = {
            "name": e["name"],
            "is_team": e["is_team"],
            "members": e["members"] if e["is_team"] else [],
            "track": "full" if all(r.track == Registration.Track.FULL for r in e["regs"]) else "lite",
            "prize_eligible": all(r.prize_eligible for r in e["regs"]),
            "total": total,
            "solved": solved,
            "last_improve": last_time,
            "problems": per_problem,
        }
        if include_reg_ids:
            row["_reg_ids"] = [r.id for r in e["regs"]]
        rows.append(row)

    rows.sort(key=lambda r: (-r["total"], r["last_improve"].timestamp() if r["last_improve"] else float("inf")))
    for i, r in enumerate(rows, start=1):
        r["rank"] = i
        r["last_improve"] = r["last_improve"].isoformat() if r["last_improve"] else None
    return rows
