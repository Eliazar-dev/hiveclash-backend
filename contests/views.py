import json
import logging
import threading

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db import connection, transaction
from django.db.models import Count
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import mail, payments, storage
from .certificates import certificate_payload
from .judge import judge_tests
from .models import (
    Certificate,
    Contest,
    Visit,
    Hint,
    HintUnlock,
    Payment,
    Profile,
    ProctorEvent,
    Problem,
    RecordingChunk,
    Registration,
    Submission,
    Team,
)
from .scoring import build_leaderboard

log = logging.getLogger(__name__)
User = get_user_model()

MAX_SOURCE_CHARS = 64_000
PROCTOR_KINDS = {
    "setup_ok", "wrong_surface", "screen_stopped", "camera_stopped", "mic_stopped",
    "tab_hidden", "tab_visible", "window_blur", "window_focus", "fullscreen_exit",
    "paste", "multiple_faces", "no_face", "note",
    "session_started", "upload_backlog", "contest_paused", "contest_resumed",
    "fullscreen_change", "window_resize",
    "stream_stopped", "noise_warning", "noise_baseline", "display_change",
}

# Server-created only (never accepted from clients, but whitelisted for clarity):
# stream_restored, auto_disqualified.

# How stale the proctoring heartbeat may get before submissions are refused.
PROCTOR_STALE_SECONDS = 60
# A heartbeat gap beyond this during a running contest also disqualifies
# (streams may be fine but the client is gone — treat as abandoned entry).
PROCTOR_LOST_SECONDS = 90


def touch_proctor_activity(reg, restore=True):
    """Any sign of life from the proctoring client (event, chunk, heartbeat).
    Only explicit resume signals (setup_ok) should clear a pending stream
    stop — queued chunk uploads and stray events must not fake a restore."""
    now = timezone.now()
    if restore:
        restore_stream_if_needed(reg, now)
    reg.proctor_heartbeat_at = now
    reg.save(update_fields=["proctor_heartbeat_at", "stream_stopped_at"])


def restore_stream_if_needed(reg, now=None):
    """Clear stream_stopped_at on sign of life; log stream_restored with duration."""
    now = now or timezone.now()
    if reg.stream_stopped_at is None:
        return
    paused = (now - reg.stream_stopped_at).total_seconds()
    reg.stream_stopped_at = None
    reg.save(update_fields=["stream_stopped_at"])
    ProctorEvent.objects.create(
        registration=reg, kind="stream_restored",
        detail={"paused_seconds": round(paused, 1)},
    )


def auto_disqualify(reg, reason, kind="auto_disqualified"):
    reg.disqualified = True
    reg.disqualified_reason = reason[:240]
    reg.save(update_fields=["disqualified", "disqualified_reason"])
    ProctorEvent.objects.create(registration=reg, kind=kind, detail={"reason": reason})


def enforce_proctor_rules(reg, contest=None):
    """Lazy auto-DQ check (Vercel has no background threads). Called on the
    student's requests and by the scheduled sweep. Returns True if it DQ'd."""
    contest = contest or reg.contest
    if reg.disqualified or not contest.auto_dq_on_stream_stop:
        return False
    if contest.phase() != "running" or reg.track != Registration.Track.FULL:
        return False
    if reg.payment_status not in (Registration.Pay.PAID, Registration.Pay.WAIVED):
        return False
    now = timezone.now()
    grace = contest.stream_stop_grace_seconds
    if reg.stream_stopped_at is not None and (now - reg.stream_stopped_at).total_seconds() > grace:
        auto_disqualify(reg, f"Screen/camera/microphone sharing stopped for more than {grace} seconds")
        return True
    if reg.proctor_heartbeat_at is not None and (now - reg.proctor_heartbeat_at).total_seconds() > PROCTOR_LOST_SECONDS:
        auto_disqualify(reg, "No sign of life from the proctoring client for over 90 seconds")
        return True
    return False


def proctor_paused(reg, contest):
    """True when the full-track proctoring feed has gone silent mid-contest."""
    if not (contest.require_proctoring and reg.track == Registration.Track.FULL):
        return False
    if contest.phase() != "running":
        return False
    if enforce_proctor_rules(reg, contest):
        return True  # just DQ'd; require_competing will refuse anyway
    last = reg.proctor_heartbeat_at
    if last is None:
        return True
    return (timezone.now() - last).total_seconds() > PROCTOR_STALE_SECONDS


def err(message, code="error", http=400, **extra):
    return Response({"detail": message, "code": code, **extra}, status=http)


# ---------- helpers ----------
def visible_contests(user):
    qs = Contest.objects.all()
    if not (user and user.is_authenticated and user.is_staff):
        qs = qs.filter(status=Contest.Status.PUBLISHED)
    return qs


def get_contest(request, slug):
    return get_object_or_404(visible_contests(request.user), slug=slug)


def team_payload(team):
    if not team:
        return None
    members = [m.user.get_full_name() or m.user.username for m in team.members.select_related("user")]
    return {"id": team.id, "name": team.name, "invite_code": team.invite_code, "members": members}


def reg_payload(reg):
    if not reg:
        return None
    return {
        "uid": str(reg.uid),
        "track": reg.track,
        "payment_status": reg.payment_status,
        "amount_kes": str(reg.amount_kes),
        "prize_eligible": reg.prize_eligible,
        "can_compete": reg.can_compete,
        "proctor_consent": bool(reg.proctor_consent_at),
        "proctor_setup_ok": bool(reg.proctor_setup_ok_at),
        "verification_status": reg.verification_status,
        "disqualified": reg.disqualified,
        "disqualified_reason": reg.disqualified_reason,
        "appeal_note": reg.appeal_note,
        "team": team_payload(reg.team),
    }


def contest_payload(contest, user=None, full=False):
    now = timezone.now()
    data = {
        "slug": contest.slug,
        "title": contest.title,
        "tagline": contest.tagline,
        "phase": contest.phase(now),
        "starts_at": contest.starts_at,
        "ends_at": contest.ends_at,
        "registration_closes_at": contest.registration_closes_at,
        "registration_opens_at": contest.registration_opens_at,
        "registration_open": contest.registration_open(now),
        "entry_fee_kes": str(contest.entry_fee_kes),
        "prizes": {"first": contest.prize_1, "second": contest.prize_2, "third": contest.prize_3},
        "allow_teams": contest.allow_teams,
        "max_team_size": contest.max_team_size,
        "allow_lite_track": contest.allow_lite_track,
        "require_proctoring": contest.require_proctoring,
        "languages": contest.allowed_languages,
        "freeze_minutes": contest.freeze_minutes,
        "results_released": contest.results_released,
        "proctor_rules": {
            "auto_dq_on_stream_stop": contest.auto_dq_on_stream_stop,
            "stream_stop_grace_seconds": contest.stream_stop_grace_seconds,
            "noise_detection": contest.noise_detection,
            "noise_warnings_before_action": contest.noise_warnings_before_action,
            "noise_sensitivity": contest.noise_sensitivity,
        },
        "participants": contest.registrations.exclude(payment_status=Registration.Pay.PENDING).count(),
        "server_time": now,
    }
    if full:
        data.update({"description": contest.description, "rules": contest.rules})
        reg = None
        if user and user.is_authenticated:
            reg = contest.registrations.filter(user=user).select_related("team").first()
        data["my_registration"] = reg_payload(reg)
        data["finalist"] = None
        if reg and contest.phase() == "ended":
            # Top-5 prize-eligible leaderboard rows get the verification step
            # (Google Meet link + Kahoot check run by staff).
            for row in build_leaderboard(contest, include_reg_ids=True)[:5]:
                ids = row.pop("_reg_ids", [])
                if reg.id in ids and row["prize_eligible"]:
                    data["finalist"] = {
                        "rank": row["rank"],
                        "name": row["name"],
                        "meet_url": contest.verification_meet_url or None,
                        "verification_status": reg.verification_status,
                    }
                    break
    return data


def get_registration(request, contest):
    return Registration.objects.filter(contest=contest, user=request.user).select_related("team").first()


def require_competing(request, contest, need_running=True):
    reg = get_registration(request, contest)
    if not reg:
        raise PermissionDenied({"detail": "You are not registered for this contest.", "code": "not_registered"})
    if reg.disqualified:
        raise PermissionDenied({"detail": "This entry was disqualified.", "code": "disqualified"})
    if not reg.can_compete:
        raise PermissionDenied({"detail": "Payment is not confirmed yet.", "code": "payment_required"})
    if need_running and contest.phase() != "running":
        raise PermissionDenied({"detail": "The contest is not running.", "code": "not_running"})
    if contest.require_proctoring and reg.track == Registration.Track.FULL and not reg.proctor_setup_ok_at:
        raise PermissionDenied({"detail": "Finish the screen, camera and microphone check first.", "code": "proctor_setup_required"})
    return reg


def problem_payload(problem, reg, show_editorial):
    best = 0
    for s in Submission.objects.filter(registration=reg, problem=problem, status=Submission.Status.DONE):
        best = max(best, s.score)
    unlocked_ids = set(HintUnlock.objects.filter(registration=reg, hint__problem=problem).values_list("hint_id", flat=True))
    hints = []
    for h in problem.hints.all():
        item = {"id": h.id, "cost_points": h.cost_points, "unlocked": h.id in unlocked_ids}
        if h.id in unlocked_ids:
            item["text"] = h.text
        hints.append(item)
    data = {
        "id": problem.id,
        "order": problem.order,
        "title": problem.title,
        "statement": problem.statement,
        "points": problem.points,
        "cpu_time_limit": problem.cpu_time_limit,
        "samples": [{"input": t.input_data, "expected": t.expected_output} for t in problem.tests.all() if t.is_sample],
        "hints": hints,
        "my_best_score": best,
    }
    if show_editorial:
        data["editorial"] = problem.editorial
    return data


# ---------- auth ----------
OTP_TTL_MINUTES = 15
OTP_MAX_ATTEMPTS = 5


def issue_otp(profile):
    import hashlib
    import secrets

    code = f"{secrets.randbelow(1_000_000):06d}"
    profile.otp_code_hash = hashlib.sha256(f"{profile.user_id}:{code}".encode()).hexdigest()
    profile.otp_expires_at = timezone.now() + timezone.timedelta(minutes=OTP_TTL_MINUTES)
    profile.otp_attempts = 0
    profile.save(update_fields=["otp_code_hash", "otp_expires_at", "otp_attempts"])
    return code


def auth_payload(user):
    from rest_framework_simplejwt.tokens import RefreshToken

    refresh = RefreshToken.for_user(user)
    profile, _ = Profile.objects.get_or_create(user=user)
    return {
        "access": str(refresh.access_token),
        "refresh": str(refresh),
        "user": user_payload(user, profile),
    }


def user_payload(user, profile=None):
    if profile is None:
        profile, _ = Profile.objects.get_or_create(user=user)
    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.get_full_name() or user.username,
        "is_staff": user.is_staff,
        "avatar_url": profile.avatar_url,
        "email_verified": profile.email_verified_at is not None,
    }


class RegisterAccount(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth"

    def post(self, request):
        d = request.data
        email = (d.get("email") or "").strip().lower()
        password = d.get("password") or ""
        full_name = (d.get("full_name") or "").strip()
        if "@" not in email or not full_name:
            return err("Full name and a valid email are required.", "invalid")
        if User.objects.filter(username=email).exists():
            return err("An account with this email already exists.", "exists")
        try:
            validate_password(password)
        except ValidationError as e:
            return err(" ".join(e.messages), "weak_password")
        first, _, last = full_name.partition(" ")
        user = User.objects.create_user(username=email, email=email, password=password, first_name=first, last_name=last)
        profile = Profile.objects.create(user=user)
        try:
            mail.send_otp_email(email, issue_otp(profile))
            mail.send_welcome_email(user)
        except Exception:
            log.exception("welcome/otp email failed for %s", email)
        return Response({"id": user.id, "email": user.email}, status=201)


class GoogleLogin(APIView):
    """Verify a Google Identity Services ID token and log the user in."""
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth"

    def post(self, request):
        from google.auth.transport import requests as google_requests
        from google.oauth2 import id_token as google_id_token

        credential = (request.data.get("credential") or "").strip()
        if not credential:
            return err("Missing Google credential.", "invalid")
        try:
            info = google_id_token.verify_oauth2_token(
                credential,
                google_requests.Request(),
                settings.GOOGLE_CLIENT_ID or None,
            )
        except ValueError:
            return err("Google sign-in failed. Please try again.", "google_invalid")
        if info.get("email_verified") is not True:
            return err("Your Google email is not verified.", "email_unverified")
        email = info["email"].lower()
        user = User.objects.filter(email__iexact=email).first() or User.objects.filter(username=email).first()
        if user is None:
            name = info.get("name") or email.split("@")[0]
            first, _, last = name.partition(" ")
            user = User.objects.create_user(
                username=email, email=email,
                first_name=first, last_name=last,
            )
            user.set_unusable_password()
            user.save()
            try:
                mail.send_welcome_email(user)
            except Exception:
                log.exception("welcome email failed for google user %s", email)
        profile, _ = Profile.objects.get_or_create(user=user)
        if info.get("picture") and profile.avatar_url != info["picture"]:
            profile.avatar_url = info["picture"]
        if profile.email_verified_at is None:
            profile.email_verified_at = timezone.now()
        profile.save()
        return Response(auth_payload(user))


class VerifyOTP(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth"

    def post(self, request):
        import hashlib

        code = "".join(ch for ch in str(request.data.get("code") or "") if ch.isdigit())
        profile = Profile.objects.filter(user=request.user).first()
        if not profile or not profile.otp_code_hash:
            return err("No verification code was sent. Request a new one.", "no_code", 400)
        if profile.otp_attempts >= OTP_MAX_ATTEMPTS:
            return err("Too many attempts. Request a new code.", "too_many_attempts", 429)
        if profile.otp_expires_at and profile.otp_expires_at < timezone.now():
            return err("That code has expired. Request a new one.", "expired")
        expected = hashlib.sha256(f"{request.user.id}:{code}".encode()).hexdigest()
        if code != "" and expected == profile.otp_code_hash:
            profile.otp_code_hash = ""
            profile.otp_expires_at = None
            profile.otp_attempts = 0
            profile.email_verified_at = timezone.now()
            profile.save()
            return Response(user_payload(request.user, profile))
        profile.otp_attempts += 1
        profile.save(update_fields=["otp_attempts"])
        return err("Incorrect code. Try again.", "bad_code")


class ResendOTP(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth"

    def post(self, request):
        profile, _ = Profile.objects.get_or_create(user=request.user)
        if profile.email_verified_at is not None:
            return Response({"detail": "Email already verified."})
        try:
            mail.send_otp_email(request.user.email, issue_otp(profile))
        except Exception:
            log.exception("otp resend failed for %s", request.user.email)
            return err("Could not send the email right now. Try again later.", "email_failed", 502)
        return Response({"detail": "Code sent."})


class ProfileView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(user_payload(request.user))

    def patch(self, request):
        u = request.user
        first = (request.data.get("first_name") or "").strip()
        last = (request.data.get("last_name") or "").strip()
        if first or last:
            u.first_name = first or u.first_name
            u.last_name = last or u.last_name
            u.save(update_fields=["first_name", "last_name"])
        profile = Profile.objects.get(user=u)
        avatar = (request.data.get("avatar_url") or "").strip()
        if avatar:
            profile.avatar_url = avatar[:500]
            profile.save(update_fields=["avatar_url"])
        return Response(user_payload(u, profile))


class Me(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(user_payload(request.user))


# ---------- contests ----------
class ContestList(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        return Response([contest_payload(c) for c in visible_contests(request.user)])


class ContestDetail(APIView):
    permission_classes = [AllowAny]

    def get(self, request, slug):
        return Response(contest_payload(get_contest(request, slug), request.user, full=True))


class ContestRegisterView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, slug):
        contest = get_contest(request, slug)
        d = request.data
        if not contest.registration_open():
            return err("Registration is closed.", "registration_closed")
        if Registration.objects.filter(contest=contest, user=request.user).exists():
            return err("You are already registered.", "already_registered", 409)
        if contest.registrations.count() >= contest.max_participants:
            return err("This contest is full.", "full")
        track = d.get("track", "full")
        if track not in ("full", "lite") or (track == "lite" and not contest.allow_lite_track):
            return err("Invalid track.", "invalid_track")
        if not d.get("accept_rules"):
            return err("You must accept the rules.", "rules_required")
        if track == "full" and contest.require_proctoring and not d.get("proctor_consent"):
            return err("Consent to screen, camera and microphone recording is required for the full track.", "consent_required")

        team = None
        mode = d.get("team_mode", "solo")
        if mode != "solo":
            if not contest.allow_teams:
                return err("Teams are not allowed in this contest.", "no_teams")
            if mode == "create":
                name = (d.get("team_name") or "").strip()
                if not name:
                    return err("Team name required.", "team_name")
                if Team.objects.filter(contest=contest, name__iexact=name).exists():
                    return err("That team name is taken.", "team_name_taken")
                team = Team.objects.create(contest=contest, name=name, captain=request.user)
            elif mode == "join":
                code = (d.get("invite_code") or "").strip().upper()
                team = Team.objects.filter(contest=contest, invite_code=code).first()
                if not team:
                    return err("Invite code not found.", "bad_invite")
                if team.members.count() >= contest.max_team_size:
                    return err("That team is full.", "team_full")
            else:
                return err("Invalid team mode.", "invalid")

        now = timezone.now()
        fee = contest.entry_fee_kes
        reg = Registration.objects.create(
            contest=contest,
            user=request.user,
            team=team,
            track=track,
            amount_kes=fee,
            payment_status=Registration.Pay.WAIVED if fee <= 0 else Registration.Pay.PENDING,
            rules_accepted_at=now,
            proctor_consent_at=now if d.get("proctor_consent") else None,
            verification_status=Registration.Verify.NOT_REQUIRED,
        )
        out = {"registration": reg_payload(reg)}
        paid = fee <= 0
        if fee > 0:
            try:
                out["payment"] = payments.start_payment(reg, request.user.email)
            except Exception:
                log.exception("Could not start payment")
                out["payment_error"] = "Could not start payment. Use 'Pay now' on the contest page to retry."
        try:
            mail.send_registration_email(request.user, contest, track, paid=paid)
        except Exception:
            log.exception("registration email failed for %s", request.user.email)
        return Response(out, status=201)


class ContestPayView(APIView):
    """Re-start payment for a registration that is still pending."""
    permission_classes = [IsAuthenticated]

    def post(self, request, slug):
        contest = get_contest(request, slug)
        reg = get_registration(request, contest)
        if not reg:
            return err("Not registered.", "not_registered", 404)
        if reg.payment_status != Registration.Pay.PENDING:
            return err("Nothing to pay.", "no_payment_needed")
        try:
            return Response(payments.start_payment(reg, request.user.email))
        except Exception:
            log.exception("Could not start payment")
            return err("Could not start payment, try again.", "payment_error", 502)


class ContestMe(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, slug):
        contest = get_contest(request, slug)
        certs = [
            certificate_payload(c)
            for c in Certificate.objects.filter(
                contest=contest, registration__user=request.user
            ).select_related("contest")
        ]
        return Response({"registration": reg_payload(get_registration(request, contest)), "certificates": certs})


class TrackVisit(APIView):
    """Fire-and-forget page-view beacon. Anonymous; stores a hashed visitor key."""
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "anon"

    def post(self, request):
        import hashlib

        path = (request.data.get("path") or "/")[:300]
        if not path.startswith("/"):
            return err("Bad path.", "invalid")
        # Prefer the anonymous visitor-id cookie set by the frontend; fall back
        # to a hash of IP + user agent so we never store the raw IP.
        vid = "".join(ch for ch in str(request.data.get("vid") or "") if ch.isalnum() or ch == "-")[:64]
        if vid:
            key = vid
        else:
            ip = request.META.get("HTTP_X_FORWARDED_FOR", request.META.get("REMOTE_ADDR", ""))
            ip = ip.split(",")[0].strip()
            ua = request.META.get("HTTP_USER_AGENT", "")[:200]
            key = hashlib.sha256(f"{ip}|{ua}".encode()).hexdigest()[:32]
        Visit.objects.create(
            path=path,
            visitor_key=key,
            user=request.user if request.user.is_authenticated else None,
        )
        return Response({"ok": True}, status=201)


class CertificateVerify(APIView):
    """Public verification: GET /api/certificates/<code>/ returns the cert details."""
    permission_classes = [AllowAny]

    def get(self, request, code):
        cert = Certificate.objects.filter(code=code).select_related("contest").first()
        if not cert:
            return err("Certificate not found.", "not_found", 404)
        return Response({"valid": True, **certificate_payload(cert)})


class CertificateImage(APIView):
    permission_classes = [AllowAny]

    def get(self, request, code):
        from django.http import FileResponse

        cert = Certificate.objects.filter(code=code).first()
        if not cert or not cert.image_path:
            return err("Not found.", "not_found", 404)
        try:
            f = default_storage.open(cert.image_path, "rb")
        except Exception:
            return err("Image unavailable.", "not_found", 404)
        return FileResponse(f, content_type="image/png")


class ContestAppealView(APIView):
    """A disqualified student can leave an appeal note for staff."""
    permission_classes = [IsAuthenticated]

    def post(self, request, slug):
        contest = get_contest(request, slug)
        reg = get_registration(request, contest)
        if not reg:
            return err("Not registered.", "not_registered", 404)
        note = (request.data.get("note") or "").strip()[:2000]
        if not note:
            return err("Write your appeal first.", "empty")
        reg.appeal_note = note
        reg.save(update_fields=["appeal_note"])
        return Response({"ok": True})


class PaymentVerify(APIView):
    """Frontend calls this after redirect from Paystack. The webhook is the main confirmation."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        ref = request.query_params.get("reference", "")
        pay = Payment.objects.filter(reference=ref, registration__user=request.user).select_related("registration").first()
        if not pay:
            return err("Unknown reference.", "unknown", 404)
        if pay.status != "success" and settings.PAYSTACK_SECRET_KEY:
            try:
                if payments.verify_with_paystack(ref):
                    payments.mark_paid(ref)
            except Exception:
                log.exception("verify failed")
        pay.refresh_from_db()
        pay.registration.refresh_from_db()
        return Response({
            "status": pay.status,
            "payment_status": pay.registration.payment_status,
            "contest": pay.registration.contest.slug,
        })


class PaymentSimulate(APIView):
    """DEV ONLY: confirms a simulated payment. Disabled when DEBUG is off or a Paystack key is set."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not settings.DEBUG or settings.PAYSTACK_SECRET_KEY:
            return err("Not available.", "forbidden", 403)
        ref = request.data.get("reference", "")
        if not Payment.objects.filter(reference=ref, registration__user=request.user).exists():
            return err("Unknown reference.", "unknown", 404)
        payments.mark_paid(ref, {"simulated": True})
        return Response({"ok": True})


class PaystackWebhook(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = []

    def post(self, request):
        raw = request.body
        if not payments.valid_webhook_signature(raw, request.headers.get("x-paystack-signature", "")):
            return Response(status=401)
        try:
            event = json.loads(raw)
        except ValueError:
            return Response(status=400)
        if event.get("event") == "charge.success":
            data = event.get("data", {})
            ref = data.get("reference", "")
            pay = Payment.objects.filter(reference=ref).first()
            if pay and int(data.get("amount", -1)) == int(pay.amount_kes * 100):
                payments.mark_paid(ref, event)
        return Response({"ok": True})


# ---------- problems & judging ----------
class ProblemList(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, slug):
        contest = get_contest(request, slug)
        phase = contest.phase()
        if phase == "upcoming" and not request.user.is_staff:
            return err("Problems appear when the contest starts.", "not_started", 403)
        reg = require_competing(request, contest, need_running=False)
        show_editorial = phase == "ended" and contest.results_released
        return Response({
            "problems": [problem_payload(p, reg, show_editorial) for p in contest.problems.prefetch_related("tests", "hints")],
            "phase": phase,
            "server_time": timezone.now(),
        })


def judge_submission(submission_id):
    from .models import Submission as S

    try:
        sub = S.objects.select_related("problem").get(id=submission_id)
        sub.status = S.Status.RUNNING
        sub.save(update_fields=["status"])
        tests = list(sub.problem.tests.all())
        verdict, passed, results = judge_tests(sub.source_code, sub.language_id, tests, sub.problem.cpu_time_limit, sub.problem.memory_limit_kb)
        total = len(tests)
        sub.verdict, sub.passed, sub.total, sub.results = verdict, passed, total, results
        sub.score = round(sub.problem.points * passed / total) if total else 0
        sub.status = S.Status.ERROR if verdict == "judge_error" else S.Status.DONE
        sub.save()
    except Exception:
        log.exception("judging failed")
        S.objects.filter(id=submission_id).update(status=S.Status.ERROR, verdict="judge_error")
    finally:
        if settings.JUDGE_MODE in ("thread", "queue"):
            connection.close()


def submission_payload(s):
    return {
        "id": s.id, "problem": s.problem_id, "language_id": s.language_id, "status": s.status,
        "verdict": s.verdict, "passed": s.passed, "total": s.total, "score": s.score,
        "created_at": s.created_at,
    }


def check_language(contest, language_id):
    return any(l.get("id") == language_id for l in contest.allowed_languages)


class SubmitView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "submit"

    def post(self, request, slug, pid):
        contest = get_contest(request, slug)
        reg = require_competing(request, contest)
        if proctor_paused(reg, contest):
            return err("Proctoring paused — restore screen sharing to continue.", "proctor_paused", 403)
        problem = get_object_or_404(Problem, id=pid, contest=contest)
        try:
            language_id = int(request.data.get("language_id"))
        except (TypeError, ValueError):
            return err("language_id required.", "invalid")
        source = request.data.get("source_code") or ""
        if not check_language(contest, language_id):
            return err("That language is not allowed in this contest.", "bad_language")
        if not source.strip() or len(source) > MAX_SOURCE_CHARS:
            return err("Code is empty or too long.", "bad_source")
        sub = Submission.objects.create(registration=reg, problem=problem, language_id=language_id, source_code=source)
        if settings.JUDGE_MODE == "sync":
            judge_submission(sub.id)
            sub.refresh_from_db()
        elif settings.JUDGE_MODE == "queue":
            from django_q.tasks import async_task

            async_task("contests.tasks.judge_submission_task", sub.id)
        else:
            threading.Thread(target=judge_submission, args=(sub.id,), daemon=True).start()
        return Response(submission_payload(sub), status=202)


class RunSamplesView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "run"

    def post(self, request, slug, pid):
        contest = get_contest(request, slug)
        reg = require_competing(request, contest)
        if proctor_paused(reg, contest):
            return err("Proctoring paused — restore screen sharing to continue.", "proctor_paused", 403)
        problem = get_object_or_404(Problem, id=pid, contest=contest)
        try:
            language_id = int(request.data.get("language_id"))
        except (TypeError, ValueError):
            return err("language_id required.", "invalid")
        source = request.data.get("source_code") or ""
        if not check_language(contest, language_id) or not source.strip() or len(source) > MAX_SOURCE_CHARS:
            return err("Bad language or code.", "invalid")
        tests = list(problem.tests.filter(is_sample=True))
        verdict, passed, results = judge_tests(source, language_id, tests, problem.cpu_time_limit, problem.memory_limit_kb)
        return Response({"verdict": verdict, "passed": passed, "total": len(tests), "results": results})


class MySubmissions(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, slug):
        contest = get_contest(request, slug)
        reg = get_registration(request, contest)
        if not reg:
            return Response([])
        qs = Submission.objects.filter(registration=reg).order_by("-created_at")[:100]
        return Response([submission_payload(s) for s in qs])


class SubmissionDetail(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, slug, sid):
        contest = get_contest(request, slug)
        reg = get_registration(request, contest)
        sub = get_object_or_404(Submission, id=sid, registration=reg)
        d = submission_payload(sub)
        d["results"] = sub.results
        return Response(d)


class HintUnlockView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, slug, pid, hid):
        contest = get_contest(request, slug)
        reg = require_competing(request, contest)
        if proctor_paused(reg, contest):
            return err("Proctoring paused — restore screen sharing to continue.", "proctor_paused", 403)
        hint = get_object_or_404(Hint, id=hid, problem_id=pid, problem__contest=contest)
        HintUnlock.objects.get_or_create(registration=reg, hint=hint)
        return Response({"id": hint.id, "text": hint.text, "cost_points": hint.cost_points})


# ---------- leaderboard ----------
class LeaderboardView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, slug):
        contest = get_contest(request, slug)
        now = timezone.now()
        phase = contest.phase(now)
        is_staff = request.user.is_authenticated and request.user.is_staff
        frozen, before = False, None
        if not is_staff:
            if phase == "running" and now >= contest.freeze_at:
                frozen, before = True, contest.freeze_at
            elif phase == "ended" and not contest.results_released:
                frozen, before = True, contest.freeze_at
        rows = [] if phase == "upcoming" else build_leaderboard(contest, before=before)
        if request.query_params.get("eligible") == "1":
            rows = [r for r in rows if r["prize_eligible"]]
            for i, r in enumerate(rows, start=1):
                r["rank"] = i
        return Response({
            "frozen": frozen,
            "phase": phase,
            "results_released": contest.results_released,
            "problems": [{"id": p.id, "title": p.title, "points": p.points} for p in contest.problems.all()],
            "rows": rows,
            "server_time": now,
        })


# ---------- proctoring ----------
class ProctorEventView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "proctor"

    def post(self, request, slug):
        contest = get_contest(request, slug)
        reg = get_registration(request, contest)
        if not reg or not reg.can_compete:
            return err("Not registered or not paid.", "not_registered", 403)
        kind = request.data.get("kind", "")
        if kind not in PROCTOR_KINDS:
            return err("Unknown event kind.", "invalid")
        detail = request.data.get("detail") or {}
        if not isinstance(detail, dict) or len(json.dumps(detail)) > 4000:
            return err("Bad detail.", "invalid")
        client_time = parse_datetime(request.data.get("client_time") or "") if request.data.get("client_time") else None
        if kind == "setup_ok":
            # The browser reports displaySurface; only a full monitor share counts.
            if detail.get("display_surface") != "monitor" or not (detail.get("camera") and detail.get("microphone")):
                ProctorEvent.objects.create(registration=reg, kind="wrong_surface", detail=detail, client_time=client_time)
                return err("Share your ENTIRE screen and allow camera and microphone.", "setup_failed")
            reg.proctor_setup_ok_at = timezone.now()
            reg.proctor_heartbeat_at = timezone.now()
            reg.save(update_fields=["proctor_setup_ok_at", "proctor_heartbeat_at"])
            restore_stream_if_needed(reg)
        elif kind == "stream_stopped":
            # A stream ended: start the server-side grace clock. Do NOT touch
            # activity here — that would instantly count as a restore.
            if reg.stream_stopped_at is None:
                reg.stream_stopped_at = timezone.now()
                reg.save(update_fields=["stream_stopped_at"])
        elif kind == "noise_warning":
            touch_proctor_activity(reg, restore=False)
            _handle_noise_warning(reg, contest, detail)
        elif kind == "noise_baseline":
            try:
                reg.noise_baseline_db = float(detail.get("db"))
                reg.save(update_fields=["noise_baseline_db"])
            except (TypeError, ValueError):
                pass
            touch_proctor_activity(reg, restore=False)
        else:
            touch_proctor_activity(reg, restore=False)
        ProctorEvent.objects.create(registration=reg, kind=kind, detail=detail, client_time=client_time)
        enforce_proctor_rules(reg, contest)
        return Response({"ok": True}, status=201)


def _handle_noise_warning(reg, contest, detail):
    """Count loud-noise warnings for solo full-track entries only.
    Team entries are exempt (teammates talk). Loudness alone never auto-DQs
    unless the contest explicitly sets warn_flag_and_dq — staff review decides."""
    if contest.noise_detection == "off":
        return
    if reg.track != Registration.Track.FULL or reg.team_id is not None:
        return
    reg.noise_warning_count += 1
    update = ["noise_warning_count"]
    if reg.noise_warning_count >= contest.noise_warnings_before_action and not reg.noise_flagged:
        reg.noise_flagged = True
        update.append("noise_flagged")
    reg.save(update_fields=update)
    if reg.noise_flagged and contest.noise_detection == "warn_flag_and_dq":
        auto_disqualify(reg, "Repeated loud-noise warnings during the contest")


class ProctorHeartbeatView(APIView):
    """Lightweight sign-of-life from the proctoring client (every ~15 s).
    Keeps submissions open; goes stale after PROCTOR_STALE_SECONDS."""
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "proctor"

    def post(self, request, slug):
        contest = get_contest(request, slug)
        reg = get_registration(request, contest)
        if not reg or not reg.can_compete:
            return err("Not registered or not paid.", "not_registered", 403)
        if reg.track == Registration.Track.FULL:
            touch_proctor_activity(reg, restore=False)
            enforce_proctor_rules(reg, contest)
        return Response({"ok": True})


def _proctor_registration(request, slug):
    """Shared guard for chunk upload endpoints: registered, paid, full track."""
    contest = get_contest(request, slug)
    reg = get_registration(request, contest)
    if not reg or not reg.can_compete:
        raise PermissionDenied({"detail": "Not registered or not paid.", "code": "not_registered"})
    if reg.track != Registration.Track.FULL:
        raise PermissionDenied({"detail": "Recording is only for the full track.", "code": "invalid"})
    return contest, reg


class ProctorChunkPresignView(APIView):
    """Returns a presigned PUT URL so the browser uploads the chunk straight to R2.

    404 'presign_unavailable' when R2 is not configured — the client then falls
    back to posting the chunk through Django (local dev / small deploys).
    """
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "proctor"

    def post(self, request, slug):
        contest, reg = _proctor_registration(request, slug)
        if not settings.USE_R2:
            return err("Direct-to-storage uploads are not configured.", "presign_unavailable", 404)
        kind = request.data.get("kind")
        try:
            seq = int(request.data.get("seq"))
        except (TypeError, ValueError):
            return err("seq required.", "invalid")
        content_type = request.data.get("content_type") or "video/webm"
        if kind not in ("screen", "camera") or content_type not in ("video/webm", "video/mp4"):
            return err("kind and a supported content_type required.", "invalid")
        session = str(request.data.get("session") or "")[:40]
        touch_proctor_activity(reg, restore=False)
        key = storage.chunk_key(contest.slug, reg.uid, kind, seq, session=session)
        return Response({
            "upload_url": storage.presign_put(key, content_type),
            "key": key,
            "content_type": content_type,
            "expires_in": 300,
        })


class RecordingChunkView(APIView):
    """Registers a recording chunk. Two modes:
    - JSON {kind, seq, key}: chunk was already PUT to R2 via the presigned URL.
    - multipart {kind, seq, file}: chunk uploaded through Django (dev/fallback).
    """
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "proctor"

    def post(self, request, slug):
        contest, reg = _proctor_registration(request, slug)
        kind = request.data.get("kind")
        try:
            seq = int(request.data.get("seq"))
        except (TypeError, ValueError):
            return err("seq required.", "invalid")
        if kind not in ("screen", "camera"):
            return err("kind and file required.", "invalid")
        session = str(request.data.get("session") or "")[:40]
        try:
            duration_ms = int(request.data.get("duration_ms"))
        except (TypeError, ValueError):
            duration_ms = None
        touch_proctor_activity(reg, restore=False)
        enforce_proctor_rules(reg, contest)

        key = request.data.get("key")
        if key:
            if not settings.USE_R2:
                return err("Object storage is not configured.", "storage_unavailable", 400)
            prefix = f"proctor/{contest.slug}/{reg.uid}/"
            if not key.startswith(prefix) or ".." in key:
                return err("Bad key.", "invalid")
            size = storage.head_size(key)
            if size is None:
                return err("Upload not found — PUT the file to the presigned URL first.", "missing_object", 409)
            chunk, created = RecordingChunk.objects.get_or_create(
                registration=reg, kind=kind, session=session, seq=seq,
                defaults={"file": key, "size_bytes": size, "duration_ms": duration_ms},
            )
            return Response({"ok": True, "duplicate": not created}, status=201 if created else 200)

        f = request.FILES.get("file")
        if not f:
            return err("kind and file required.", "invalid")
        if f.size > settings.MAX_CHUNK_BYTES:
            return err("Chunk too large.", "too_large", 413)
        chunk, created = RecordingChunk.objects.get_or_create(
            registration=reg, kind=kind, session=session, seq=seq,
            defaults={"file": f, "size_bytes": f.size, "duration_ms": duration_ms},
        )
        return Response({"ok": True, "duplicate": not created}, status=201 if created else 200)


class StaffChunkUrlView(APIView):
    """Staff-only: short-lived URL to review one recording chunk (signed GET on R2)."""
    permission_classes = [IsAdminUser]

    def get(self, request, slug, cid):
        contest = get_object_or_404(Contest, slug=slug)
        chunk = get_object_or_404(RecordingChunk, id=cid, registration__contest=contest)
        if settings.USE_R2:
            return Response({"url": storage.presign_get(chunk.file.name), "expires_in": 300})
        return Response({"url": chunk.file.url, "expires_in": None})


# ---------- staff review ----------
class StaffFlagsView(APIView):
    """Quick overview for reviewers: who has flags, how many recording chunks, verification status."""
    permission_classes = [IsAdminUser]

    def get(self, request, slug):
        contest = get_object_or_404(Contest, slug=slug)
        out = []
        for reg in contest.registrations.select_related("user"):
            kinds = dict(reg.proctor_events.values_list("kind").annotate(n=Count("id")))
            out.append({
                "registration": str(reg.uid),
                "user": reg.user.email,
                "track": reg.track,
                "payment_status": reg.payment_status,
                "events": kinds,
                "chunks": reg.chunks.count(),
                "verification_status": reg.verification_status,
                "disqualified": reg.disqualified,
            })
        out.sort(key=lambda r: -sum(v for k, v in r["events"].items() if k not in ("setup_ok", "tab_visible", "window_focus")))
        return Response(out)
