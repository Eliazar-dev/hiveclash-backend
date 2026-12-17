"""Staff-only API powering the React admin panel. Mirrors the useful parts of
Django admin: contests, problems/test cases/hints, registrations, payments,
submissions, users, teams, and review flags."""
import json

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import storage
from .certificates import certificate_payload, issue_certificates
from .models import (
    Certificate,
    Contest,
    ProctorEvent,
    StaffRecordingView,
    Visit,
    Hint,
    Payment,
    Problem,
    RecordingChunk,
    Registration,
    Submission,
    Team,
    TestCase,
    default_languages,
)
from .scoring import build_leaderboard

User = get_user_model()


def err(message, code="error", http=400, **extra):
    return Response({"detail": message, "code": code, **extra}, status=http)


def dt(value):
    if not value:
        return None
    parsed = parse_datetime(value)
    return parsed


def contest_admin_payload(c):
    return {
        "id": c.id,
        "slug": c.slug,
        "title": c.title,
        "tagline": c.tagline,
        "description": c.description,
        "rules": c.rules,
        "status": c.status,
        "registration_opens_at": c.registration_opens_at.isoformat() if c.registration_opens_at else None,
        "registration_closes_at": c.registration_closes_at.isoformat(),
        "starts_at": c.starts_at.isoformat(),
        "ends_at": c.ends_at.isoformat(),
        "freeze_minutes": c.freeze_minutes,
        "results_released": c.results_released,
        "entry_fee_kes": str(c.entry_fee_kes),
        "prize_1": c.prize_1,
        "prize_2": c.prize_2,
        "prize_3": c.prize_3,
        "verification_meet_url": c.verification_meet_url,
        "allow_teams": c.allow_teams,
        "max_team_size": c.max_team_size,
        "max_participants": c.max_participants,
        "allowed_languages": c.allowed_languages,
        "require_proctoring": c.require_proctoring,
        "allow_lite_track": c.allow_lite_track,
        "wrong_attempt_penalty": c.wrong_attempt_penalty,
        "auto_dq_on_stream_stop": c.auto_dq_on_stream_stop,
        "stream_stop_grace_seconds": c.stream_stop_grace_seconds,
        "noise_detection": c.noise_detection,
        "noise_warnings_before_action": c.noise_warnings_before_action,
        "noise_sensitivity": c.noise_sensitivity,
        "phase": c.phase(),
        "registrations": c.registrations.count(),
        "problems": c.problems.count(),
        "created_at": c.created_at.isoformat(),
    }


def problem_admin_payload(p):
    return {
        "id": p.id,
        "order": p.order,
        "title": p.title,
        "statement": p.statement,
        "points": p.points,
        "cpu_time_limit": p.cpu_time_limit,
        "memory_limit_kb": p.memory_limit_kb,
        "editorial": p.editorial,
        "variant_enabled": p.variant_enabled,
        "tests": [
            {"id": t.id, "input_data": t.input_data, "expected_output": t.expected_output, "is_sample": t.is_sample, "order": t.order}
            for t in p.tests.all()
        ],
        "hints": [{"id": h.id, "text": h.text, "cost_points": h.cost_points, "order": h.order} for h in p.hints.all()],
    }


def reg_admin_payload(r):
    return {
        "uid": str(r.uid),
        "id": r.id,
        "contest_slug": r.contest.slug,
        "user": r.user.email,
        "user_id": r.user_id,
        "track": r.track,
        "payment_status": r.payment_status,
        "amount_kes": str(r.amount_kes),
        "verification_status": r.verification_status,
        "verification_notes": r.verification_notes,
        "disqualified": r.disqualified,
        "disqualified_reason": r.disqualified_reason,
        "proctor_consent": bool(r.proctor_consent_at),
        "rules_accepted": bool(r.rules_accepted_at),
        "proctor_setup_ok": bool(r.proctor_setup_ok_at),
        "noise_flagged": r.noise_flagged,
        "noise_warning_count": r.noise_warning_count,
        "stream_stopped_at": r.stream_stopped_at.isoformat() if r.stream_stopped_at else None,
        "appeal_note": r.appeal_note,
        "team": {"id": r.team_id, "name": r.team.name} if r.team else None,
        "chunks": r.chunks.count(),
        "created_at": r.created_at.isoformat(),
    }


def payment_payload(p):
    return {
        "id": p.id,
        "reference": p.reference,
        "user": p.registration.user.email,
        "contest": p.registration.contest.slug,
        "amount_kes": str(p.amount_kes),
        "status": p.status,
        "created_at": p.created_at.isoformat(),
    }


def submission_admin_payload(s):
    return {
        "id": s.id,
        "user": s.registration.user.email,
        "problem": s.problem.title,
        "problem_id": s.problem_id,
        "language_id": s.language_id,
        "status": s.status,
        "verdict": s.verdict,
        "passed": s.passed,
        "total": s.total,
        "score": s.score,
        "created_at": s.created_at.isoformat(),
    }


def team_payload(t):
    return {
        "id": t.id,
        "name": t.name,
        "invite_code": t.invite_code,
        "contest": t.contest.slug,
        "captain": t.captain.email,
        "members": [m.user.email for m in t.members.select_related("user")],
        "created_at": t.created_at.isoformat(),
    }


class StaffStats(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        now = timezone.now()
        contests = Contest.objects.all()
        regs = Registration.objects.all()
        return Response({
            "contests_total": contests.count(),
            "contests_live": contests.filter(status=Contest.Status.PUBLISHED, starts_at__lte=now, ends_at__gte=now).count(),
            "users_total": User.objects.count(),
            "registrations_total": regs.count(),
            "registrations_paid": regs.filter(payment_status=Registration.Pay.PAID).count(),
            "registrations_pending_pay": regs.filter(payment_status=Registration.Pay.PENDING).count(),
            "verifications_pending": regs.filter(verification_status=Registration.Verify.PENDING).count(),
            "submissions_total": Submission.objects.count(),
            "revenue_kes": str(regs.filter(payment_status=Registration.Pay.PAID).aggregate(t=Sum("amount_kes"))["t"] or 0),
            "visits_30d": Visit.objects.filter(created_at__gte=now - timezone.timedelta(days=30)).count(),
            "unique_visitors_30d": Visit.objects.filter(created_at__gte=now - timezone.timedelta(days=30)).values("visitor_key").distinct().count(),
            "visits_today": Visit.objects.filter(created_at__gte=now.replace(hour=0, minute=0, second=0, microsecond=0)).count(),
        })


class StaffContests(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        return Response([contest_admin_payload(c) for c in Contest.objects.prefetch_related("problems", "registrations").order_by("-starts_at")])

    def post(self, request):
        d = request.data
        slug = (d.get("slug") or "").strip()
        title = (d.get("title") or "").strip()
        if not slug or not title:
            return err("slug and title required.", "invalid")
        if Contest.objects.filter(slug=slug).exists():
            return err("Slug already used.", "exists", 409)
        starts = dt(d.get("starts_at"))
        ends = dt(d.get("ends_at"))
        closes = dt(d.get("registration_closes_at"))
        if not starts or not ends or not closes:
            return err("starts_at, ends_at and registration_closes_at required.", "invalid")
        c = Contest.objects.create(
            slug=slug, title=title,
            tagline=d.get("tagline", ""), description=d.get("description", ""), rules=d.get("rules", ""),
            status=d.get("status", Contest.Status.DRAFT),
            registration_opens_at=dt(d.get("registration_opens_at")),
            registration_closes_at=closes, starts_at=starts, ends_at=ends,
            freeze_minutes=int(d.get("freeze_minutes", 15)),
            results_released=bool(d.get("results_released", False)),
            entry_fee_kes=d.get("entry_fee_kes", "0"),
            prize_1=d.get("prize_1", ""), prize_2=d.get("prize_2", ""), prize_3=d.get("prize_3", ""),
            allow_teams=d.get("allow_teams", True), max_team_size=int(d.get("max_team_size", 3)),
            max_participants=int(d.get("max_participants", 100)),
            allowed_languages=d.get("allowed_languages") or default_languages(),
            require_proctoring=d.get("require_proctoring", True),
            allow_lite_track=d.get("allow_lite_track", True),
            wrong_attempt_penalty=int(d.get("wrong_attempt_penalty", 0)),
            auto_dq_on_stream_stop=d.get("auto_dq_on_stream_stop", True),
            stream_stop_grace_seconds=int(d.get("stream_stop_grace_seconds", 30)),
            noise_detection=d.get("noise_detection", "warn_and_flag"),
            noise_warnings_before_action=int(d.get("noise_warnings_before_action", 3)),
            noise_sensitivity=d.get("noise_sensitivity", "medium"),
        )
        return Response(contest_admin_payload(c), status=201)


class StaffContestDetail(APIView):
    permission_classes = [IsAdminUser]

    def get_object(self, slug):
        return get_object_or_404(Contest, slug=slug)

    def get(self, request, slug):
        c = self.get_object(slug)
        return Response({**contest_admin_payload(c), "problems": [problem_admin_payload(p) for p in c.problems.prefetch_related("tests", "hints")]})

    def patch(self, request, slug):
        c = self.get_object(slug)
        d = request.data
        fields = {}
        for k in ("title", "slug", "tagline", "description", "rules", "prize_1", "prize_2", "prize_3", "verification_meet_url"):
            if k in d:
                fields[k] = d[k]
        if "status" in d and d["status"] in dict(Contest.Status.choices):
            fields["status"] = d["status"]
        for k in ("registration_opens_at", "registration_closes_at", "starts_at", "ends_at"):
            if k in d:
                fields[k] = dt(d[k])
        for k in ("freeze_minutes", "max_team_size", "max_participants", "wrong_attempt_penalty"):
            if k in d:
                fields[k] = int(d[k])
        for k in ("allow_teams", "allow_lite_track", "require_proctoring", "results_released", "auto_dq_on_stream_stop"):
            if k in d:
                fields[k] = bool(d[k])
        for k in ("stream_stop_grace_seconds", "noise_warnings_before_action"):
            if k in d:
                fields[k] = int(d[k])
        for k in ("noise_detection", "noise_sensitivity"):
            if k in d and d[k] in dict(Contest.NOISE_CHOICES if k == "noise_detection" else Contest.NOISE_SENS):
                fields[k] = d[k]
        if "entry_fee_kes" in d:
            fields["entry_fee_kes"] = d["entry_fee_kes"]
        if "allowed_languages" in d and isinstance(d["allowed_languages"], list):
            fields["allowed_languages"] = d["allowed_languages"]
        for k, v in fields.items():
            setattr(c, k, v)
        c.save()
        return Response(contest_admin_payload(c))

    def delete(self, request, slug):
        self.get_object(slug).delete()
        return Response(status=204)


class StaffProblems(APIView):
    """Create a problem with nested test cases and hints in one shot."""
    permission_classes = [IsAdminUser]

    def post(self, request, slug):
        contest = get_object_or_404(Contest, slug=slug)
        d = request.data
        if not d.get("title"):
            return err("title required.", "invalid")
        with transaction.atomic():
            p = Problem.objects.create(
                contest=contest,
                order=int(d.get("order", contest.problems.count() + 1)),
                title=d["title"], statement=d.get("statement", ""),
                points=int(d.get("points", 100)),
                cpu_time_limit=float(d.get("cpu_time_limit", 2.0)),
                memory_limit_kb=int(d.get("memory_limit_kb", 256000)),
                editorial=d.get("editorial", ""),
                variant_enabled=bool(d.get("variant_enabled", False)),
            )
            _replace_children(p, d)
        return Response(problem_admin_payload(p), status=201)


def _replace_children(problem, d):
    """Replace test cases and hints if the payload includes them."""
    if "tests" in d:
        problem.tests.all().delete()
        for i, t in enumerate(d["tests"] or [], start=1):
            TestCase.objects.create(
                problem=problem,
                order=int(t.get("order", i)),
                input_data=t.get("input_data", ""),
                expected_output=t.get("expected_output", ""),
                is_sample=bool(t.get("is_sample", False)),
            )
    if "hints" in d:
        problem.hints.all().delete()
        for i, h in enumerate(d["hints"] or [], start=1):
            Hint.objects.create(problem=problem, order=int(h.get("order", i)), text=h.get("text", ""), cost_points=int(h.get("cost_points", 10)))


class StaffProblemDetail(APIView):
    permission_classes = [IsAdminUser]

    def get_object(self, pid):
        return get_object_or_404(Problem, id=pid)

    def patch(self, request, pid):
        p = self.get_object(pid)
        d = request.data
        for k in ("order", "points", "memory_limit_kb"):
            if k in d:
                setattr(p, k, int(d[k]))
        for k in ("cpu_time_limit",):
            if k in d:
                setattr(p, k, float(d[k]))
        for k in ("title", "statement", "editorial"):
            if k in d:
                setattr(p, k, d[k])
        if "variant_enabled" in d:
            p.variant_enabled = bool(d["variant_enabled"])
        p.save()
        with transaction.atomic():
            _replace_children(p, d)
        return Response(problem_admin_payload(p))

    def delete(self, request, pid):
        self.get_object(pid).delete()
        return Response(status=204)


class StaffRegistrations(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        qs = Registration.objects.select_related("user", "contest", "team")
        contest = request.query_params.get("contest")
        if contest:
            qs = qs.filter(contest__slug=contest)
        return Response([reg_admin_payload(r) for r in qs.order_by("-created_at")[:500]])


class StaffRegistrationAction(APIView):
    """PATCH body: any of {verification_status, verification_notes, disqualified,
    disqualified_reason, payment_status} — mirrors the admin actions."""
    permission_classes = [IsAdminUser]

    def patch(self, request, uid):
        reg = get_object_or_404(Registration.objects.select_related("user", "contest", "team"), uid=uid)
        d = request.data
        if "verification_status" in d and d["verification_status"] in dict(Registration.Verify.choices):
            reg.verification_status = d["verification_status"]
        if "verification_notes" in d:
            reg.verification_notes = d["verification_notes"]
        if "disqualified" in d:
            # Reversing an auto-DQ requires a note explaining why.
            if not d["disqualified"] and reg.disqualified and not (d.get("note") or "").strip():
                return err("A note is required to reverse a disqualification.", "note_required")
            reg.disqualified = bool(d["disqualified"])
            if d.get("note"):
                reg.verification_notes = (reg.verification_notes + "\n" if reg.verification_notes else "") + f"[{timezone.now():%Y-%m-%d %H:%M}] {d['note']}"
        if "disqualified_reason" in d:
            reg.disqualified_reason = d["disqualified_reason"]
        if "payment_status" in d and d["payment_status"] in dict(Registration.Pay.choices):
            reg.payment_status = d["payment_status"]
        reg.save()
        return Response(reg_admin_payload(reg))


class StaffRegistrationChunks(APIView):
    """List recording chunks for one registration (staff review playback)."""
    permission_classes = [IsAdminUser]

    def get(self, request, uid):
        reg = get_object_or_404(Registration.objects.select_related("user", "contest"), uid=uid)
        return Response([{
            "id": c.id, "kind": c.kind, "session": c.session, "seq": c.seq,
            "duration_ms": c.duration_ms,
            "size_bytes": c.size_bytes, "created_at": c.created_at.isoformat(),
        } for c in reg.chunks.all()])


class StaffUsers(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        qs = User.objects.all().order_by("-date_joined")
        email = request.query_params.get("q")
        if email:
            qs = qs.filter(email__icontains=email)
        return Response([{
            "id": u.id, "email": u.email, "full_name": u.get_full_name() or u.username,
            "is_staff": u.is_staff, "is_active": u.is_active,
            "registrations": u.registrations.count(),
            "date_joined": u.date_joined.isoformat() if u.date_joined else None,
        } for u in qs[:500]])


class StaffSubmissions(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        qs = Submission.objects.select_related("registration__user", "problem", "registration__contest")
        contest = request.query_params.get("contest")
        if contest:
            qs = qs.filter(registration__contest__slug=contest)
        verdict = request.query_params.get("verdict")
        if verdict:
            qs = qs.filter(verdict=verdict)
        return Response([submission_admin_payload(s) for s in qs.order_by("-created_at")[:500]])


class StaffPayments(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        qs = Payment.objects.select_related("registration__user", "registration__contest")
        status_filter = request.query_params.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter)
        return Response([payment_payload(p) for p in qs.order_by("-created_at")[:500]])


class StaffTeams(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        qs = Team.objects.select_related("contest", "captain").prefetch_related("members__user")
        contest = request.query_params.get("contest")
        if contest:
            qs = qs.filter(contest__slug=contest)
        return Response([team_payload(t) for t in qs.order_by("-created_at")[:500]])


# ---------- phase 4: certificates, similarity, finalists ----------
class StaffCertificates(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request, slug):
        contest = get_object_or_404(Contest, slug=slug)
        return Response([certificate_payload(c) for c in contest.certificates.select_related("registration__user").order_by("rank", "issued_at")])

    def post(self, request, slug):
        contest = get_object_or_404(Contest, slug=slug)
        top = min(int(request.data.get("top", 3) or 3), 50)
        certs = issue_certificates(contest, top=top)
        return Response({"issued": len(certs), "certificates": [certificate_payload(c) for c in certs]}, status=201)


def _normalize_source(src):
    import re

    src = re.sub(r"//[^\n]*", "", src)
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    src = re.sub(r"#[^\n]*", "", src)
    return re.sub(r"\s+", " ", src).strip().lower()


class StaffSimilarity(APIView):
    """Flag pairs of contestants whose best submissions look copied.
    GET /api/staff/contests/<slug>/similarity/?threshold=0.85"""
    permission_classes = [IsAdminUser]

    def get(self, request, slug):
        import difflib

        contest = get_object_or_404(Contest, slug=slug)
        threshold = float(request.query_params.get("threshold", 0.85))
        regs = list(
            Registration.objects.filter(contest=contest, disqualified=False)
            .exclude(payment_status=Registration.Pay.PENDING)
            .select_related("user")[:100]
        )
        # best DONE submission per (reg, problem)
        subs = (
            Submission.objects.filter(registration__in=regs, status=Submission.Status.DONE, score__gt=0)
            .order_by("registration_id", "problem_id", "-score", "created_at")
        )
        best = {}
        for s in subs:
            best.setdefault((s.registration_id, s.problem_id), s)
        by_problem = {}
        for (rid, pid), s in best.items():
            by_problem.setdefault(pid, {})[rid] = s

        pairs = {}
        for pid, entries in by_problem.items():
            items = [(rid, _normalize_source(s.source_code)) for rid, s in entries.items() if len(s.source_code) > 40]
            for i in range(len(items)):
                for j in range(i + 1, len(items)):
                    a, b = items[i], items[j]
                    if a[0] == b[0]:
                        continue
                    sm = difflib.SequenceMatcher(None, a[1], b[1], autojunk=False)
                    if sm.real_quick_ratio() < threshold or sm.quick_ratio() < threshold:
                        continue
                    ratio = sm.ratio()
                    if ratio >= threshold:
                        key = tuple(sorted((a[0], b[0])))
                        pairs.setdefault(key, {"ratio": 0, "problems": []})
                        if ratio > pairs[key]["ratio"]:
                            pairs[key]["ratio"] = round(ratio, 3)
                        problem = Problem.objects.filter(id=pid).first()
                        pairs[key]["problems"].append(problem.title if problem else f"#{pid}")

        reg_map = {r.id: r for r in regs}
        out = []
        for (ra, rb), info in sorted(pairs.items(), key=lambda kv: -kv[1]["ratio"]):
            out.append({
                "user_a": reg_map[ra].user.email,
                "user_b": reg_map[rb].user.email,
                "ratio": info["ratio"],
                "problems": sorted(set(info["problems"])),
            })
        return Response({"pairs": out, "registrations_checked": len(regs)})


class StaffFinalists(APIView):
    """Top leaderboard rows with their verification status for the live check."""
    permission_classes = [IsAdminUser]

    def get(self, request, slug):
        contest = get_object_or_404(Contest, slug=slug)
        top = min(int(request.query_params.get("top", 10) or 10), 50)
        rows = [r for r in build_leaderboard(contest, include_reg_ids=True)][:top]
        reg_ids = []
        row_reg_ids = {}
        for row in rows:
            ids = row.pop("_reg_ids", [])
            row_reg_ids[row["rank"]] = ids
            reg_ids.extend(ids)
        regs = {r.id: r for r in Registration.objects.filter(id__in=reg_ids).select_related("user", "team")}
        out = []
        for row in rows:
            row_regs = [regs[i] for i in row_reg_ids.get(row["rank"], []) if i in regs]
            out.append({
                **row,
                "registrations": [
                    {
                        "uid": str(r.uid),
                        "user": r.user.email,
                        "track": r.track,
                        "verification_status": r.verification_status,
                        "verification_notes": r.verification_notes,
                        "disqualified": r.disqualified,
                    }
                    for r in row_regs
                ],
            })
        return Response({"rows": out})


# ---------- proctoring review ----------
FLAG_KINDS = {
    "wrong_surface", "screen_stopped", "camera_stopped", "mic_stopped",
    "tab_hidden", "paste", "multiple_faces", "no_face", "upload_backlog",
    "noise_warning", "auto_disqualified",
}
PAUSE_KINDS = {"contest_paused", "contest_resumed"}


def paused_seconds(reg):
    """Total time the contest was locked, from contest_paused/resumed event pairs."""
    total = 0.0
    open_at = None
    for ev in reg.proctor_events.filter(kind__in=PAUSE_KINDS).order_by("created_at"):
        if ev.kind == "contest_paused" and open_at is None:
            open_at = ev.created_at
        elif ev.kind == "contest_resumed" and open_at is not None:
            total += (ev.created_at - open_at).total_seconds()
            open_at = None
    # an unclosed pause runs until the contest ended or now
    if open_at is not None:
        end = reg.contest.ends_at if reg.contest.ends_at > open_at else open_at
        total += max(0.0, (end - open_at).total_seconds())
    return round(total)


def flag_counts(reg):
    counts = dict(reg.proctor_events.filter(kind__in=FLAG_KINDS).values_list("kind").annotate(n=Count("id")))
    return sum(counts.values()), counts


def chunk_url(chunk):
    """Short-lived playback URL for one chunk (signed GET on R2, local URL otherwise)."""
    name = chunk.file.name
    if settings.USE_R2:
        return storage.presign_get(name, expires=3600)
    try:
        return chunk.file.url
    except Exception:
        return ""


def review_timeline(reg):
    """t0 = wall-clock start of the recording timeline (first chunk's start)."""
    first = reg.chunks.order_by("created_at").first()
    if not first:
        return reg.proctor_setup_ok_at or reg.created_at
    start = first.created_at - timezone.timedelta(milliseconds=first.duration_ms or 60000)
    return min(start, reg.proctor_setup_ok_at or start)


def ms_between(later, earlier):
    return max(0, int((later - earlier).total_seconds() * 1000))


class StaffContestReview(APIView):
    """Review list: registrations sorted by leaderboard rank with proctoring stats.
    GET /api/staff/contests/<slug>/review/?top=20&flagged=1"""
    permission_classes = [IsAdminUser]

    def get(self, request, slug):
        contest = get_object_or_404(Contest, slug=slug)
        top = min(int(request.query_params.get("top", 0) or 0), 200)
        flagged_only = request.query_params.get("flagged") == "1"

        rows = build_leaderboard(contest, include_reg_ids=True)
        rank_of = {}
        score_of = {}
        for row in rows:
            for rid in row.pop("_reg_ids", []):
                rank_of[rid] = row["rank"]
                score_of[rid] = row.get("total", 0)

        regs = list(
            contest.registrations.select_related("user", "team")
            .prefetch_related("proctor_events")
            .order_by("-created_at")[:500]
        )
        out = []
        for reg in regs:
            nflags, flag_detail = flag_counts(reg)
            if flagged_only and nflags == 0:
                continue
            out.append({
                "uid": str(reg.uid),
                "user": reg.user.email,
                "full_name": reg.user.get_full_name() or "",
                "track": reg.track,
                "team": reg.team.name if reg.team else None,
                "rank": rank_of.get(reg.id),
                "score": score_of.get(reg.id, 0),
                "payment_status": reg.payment_status,
                "paused_seconds": paused_seconds(reg),
                "flag_count": nflags,
                "flag_kinds": flag_detail,
                "noise_flagged": reg.noise_flagged,
                "noise_warning_count": reg.noise_warning_count,
                "appeal_note": reg.appeal_note,
                "chunks": reg.chunks.count(),
                "verification_status": reg.verification_status,
                "disqualified": reg.disqualified,
                "created_at": reg.created_at.isoformat(),
            })
        # leaderboard order first (ranked), unranked at the end
        out.sort(key=lambda r: (r["rank"] is None, r["rank"] or 0))
        if top:
            out = out[:top]
        return Response({"rows": out, "total": len(regs)})


class StaffRegistrationReview(APIView):
    """Everything a reviewer needs for one entry: synced recording segments,
    event timeline, submissions, pause totals. Every open is audit-logged."""
    permission_classes = [IsAdminUser]

    def get(self, request, uid):
        reg = get_object_or_404(
            Registration.objects.select_related("user", "contest", "team"), uid=uid
        )
        StaffRecordingView.objects.create(staff_user=request.user, registration=reg)

        t0 = review_timeline(reg)
        chunks = []
        for c in reg.chunks.order_by("kind", "session", "seq"):
            # wall-clock start ≈ upload time minus how long the segment ran
            seg_start = c.created_at - timezone.timedelta(milliseconds=c.duration_ms or 60000)
            chunks.append({
                "id": c.id, "kind": c.kind, "session": c.session, "seq": c.seq,
                "duration_ms": c.duration_ms, "size_bytes": c.size_bytes,
                "start_ms": ms_between(seg_start, t0),
                "url": chunk_url(c),
            })
        events = [{
            "kind": e.kind,
            "at": e.created_at.isoformat(),
            "offset_ms": ms_between(e.created_at, t0),
            "detail": e.detail,
        } for e in reg.proctor_events.order_by("created_at")]
        subs = [{
            "id": s.id, "problem": s.problem.title, "problem_id": s.problem_id,
            "verdict": s.verdict, "score": s.score, "passed": s.passed, "total": s.total,
            "status": s.status, "created_at": s.created_at.isoformat(),
            "offset_ms": ms_between(s.created_at, t0),
        } for s in reg.submissions.select_related("problem").order_by("created_at")]
        nflags, flag_detail = flag_counts(reg)
        return Response({
            "uid": str(reg.uid),
            "user": reg.user.email,
            "full_name": reg.user.get_full_name() or reg.user.username,
            "track": reg.track,
            "team": reg.team.name if reg.team else None,
            "contest": {"slug": reg.contest.slug, "title": reg.contest.title},
            "payment_status": reg.payment_status,
            "verification_status": reg.verification_status,
            "verification_notes": reg.verification_notes,
            "disqualified": reg.disqualified,
            "disqualified_reason": reg.disqualified_reason,
            "t0": t0.isoformat(),
            "paused_seconds": paused_seconds(reg),
            "flag_count": nflags,
            "flag_kinds": flag_detail,
            "noise_flagged": reg.noise_flagged,
            "noise_warning_count": reg.noise_warning_count,
            "noise_baseline_db": reg.noise_baseline_db,
            "stream_stopped_at": reg.stream_stopped_at.isoformat() if reg.stream_stopped_at else None,
            "appeal_note": reg.appeal_note,
            "chunks": chunks,
            "events": events,
            "submissions": subs,
        })


class StaffVisits(APIView):
    """Recent page views for the admin dashboard."""
    permission_classes = [IsAdminUser]

    def get(self, request):
        qs = Visit.objects.select_related("user").order_by("-created_at")[:300]
        return Response([{
            "path": v.path,
            "user": v.user.email if v.user else None,
            "created_at": v.created_at.isoformat(),
        } for v in qs])
