import secrets
import uuid
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

User = settings.AUTH_USER_MODEL


def make_invite_code():
    return secrets.token_hex(4).upper()


def default_languages():
    # Judge0 CE language ids. Verify against your Judge0 server: GET {JUDGE0_URL}/languages
    return [
        {"id": 71, "name": "Python 3"},
        {"id": 63, "name": "JavaScript (Node.js)"},
        {"id": 54, "name": "C++ (GCC)"},
        {"id": 50, "name": "C (GCC)"},
        {"id": 62, "name": "Java"},
    ]


class Contest(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft (hidden)"
        PUBLISHED = "published", "Published"

    title = models.CharField(max_length=200)
    slug = models.SlugField(unique=True)
    tagline = models.CharField(max_length=240, blank=True)
    description = models.TextField(blank=True)
    rules = models.TextField(blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)

    registration_opens_at = models.DateTimeField(null=True, blank=True)
    registration_closes_at = models.DateTimeField()
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    freeze_minutes = models.PositiveIntegerField(default=15, help_text="Leaderboard freezes this many minutes before the end.")
    results_released = models.BooleanField(default=False, help_text="Tick to unfreeze and show the final leaderboard to everyone.")

    # Money: ALL editable in the admin. 500 is only a placeholder default.
    entry_fee_kes = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("500.00"), help_text="Per person. 0 = free.")
    prize_1 = models.CharField(max_length=120, blank=True, help_text="e.g. KES 20,000 + laptop bag")
    prize_2 = models.CharField(max_length=120, blank=True)
    prize_3 = models.CharField(max_length=120, blank=True)
    verification_meet_url = models.URLField(max_length=300, blank=True, help_text="Google Meet link shown only to the top-5 finalists after the contest ends.")

    allow_teams = models.BooleanField(default=True)
    max_team_size = models.PositiveIntegerField(default=3)
    max_participants = models.PositiveIntegerField(default=100, help_text="Cap on registrations (paid or pending).")
    allowed_languages = models.JSONField(default=default_languages, help_text='List like [{"id": 71, "name": "Python 3"}]')

    require_proctoring = models.BooleanField(default=True, help_text="Full track must share screen, camera and microphone.")
    allow_lite_track = models.BooleanField(default=True, help_text="Phone/lite track: can compete but is not prize eligible.")
    wrong_attempt_penalty = models.PositiveIntegerField(default=0, help_text="Points removed from a problem per wrong submission after the first. 0 = none.")

    # Proctoring enforcement rules (editable per contest)
    auto_dq_on_stream_stop = models.BooleanField(default=True, help_text="Disqualify a full-track entry if screen/camera/mic stays off past the grace period.")
    stream_stop_grace_seconds = models.PositiveIntegerField(default=30, help_text="Seconds a student has to restore sharing before auto-disqualification.")
    NOISE_CHOICES = [("off", "Off"), ("warn_and_flag", "Warn and flag"), ("warn_flag_and_dq", "Warn, flag and disqualify")]
    noise_detection = models.CharField(max_length=20, choices=NOISE_CHOICES, default="warn_and_flag", help_text="Loudness alone cannot prove cheating — staff review decides.")
    noise_warnings_before_action = models.PositiveIntegerField(default=3, help_text="Noise warnings before the entry is flagged (and DQ'd if the mode says so).")
    NOISE_SENS = [("low", "Low (+20 dB)"), ("medium", "Medium (+15 dB)"), ("high", "High (+10 dB)")]
    noise_sensitivity = models.CharField(max_length=8, choices=NOISE_SENS, default="medium")

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-starts_at"]

    def __str__(self):
        return self.title

    @property
    def freeze_at(self):
        return self.ends_at - timedelta(minutes=self.freeze_minutes)

    def phase(self, now=None):
        now = now or timezone.now()
        if now < self.starts_at:
            return "upcoming"
        if now <= self.ends_at:
            return "running"
        return "ended"

    def registration_open(self, now=None):
        now = now or timezone.now()
        if self.registration_opens_at and now < self.registration_opens_at:
            return False
        return now <= self.registration_closes_at and now <= self.ends_at


class Problem(models.Model):
    contest = models.ForeignKey(Contest, on_delete=models.CASCADE, related_name="problems")
    order = models.PositiveIntegerField(default=1)
    title = models.CharField(max_length=200)
    statement = models.TextField(help_text="Markdown supported by the frontend.")
    points = models.PositiveIntegerField(default=100)
    cpu_time_limit = models.FloatField(default=2.0, help_text="Seconds per test.")
    memory_limit_kb = models.PositiveIntegerField(default=256000)
    editorial = models.TextField(blank=True, help_text="Shown only after results are released.")
    # Phase 2 placeholder: per-participant variants (different numbers per user, from a seed).
    variant_enabled = models.BooleanField(default=False)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return f"{self.contest.slug}: {self.title}"


class TestCase(models.Model):
    problem = models.ForeignKey(Problem, on_delete=models.CASCADE, related_name="tests")
    input_data = models.TextField(blank=True)
    expected_output = models.TextField()
    is_sample = models.BooleanField(default=False, help_text="Sample tests are visible and used by the Run button.")
    order = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["order", "id"]


class Hint(models.Model):
    problem = models.ForeignKey(Problem, on_delete=models.CASCADE, related_name="hints")
    text = models.TextField()
    cost_points = models.PositiveIntegerField(default=10)
    order = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["order", "id"]


class Team(models.Model):
    contest = models.ForeignKey(Contest, on_delete=models.CASCADE, related_name="teams")
    name = models.CharField(max_length=80)
    captain = models.ForeignKey(User, on_delete=models.PROTECT, related_name="captained_teams")
    invite_code = models.CharField(max_length=12, unique=True, default=make_invite_code)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("contest", "name")]

    def __str__(self):
        return f"{self.name} ({self.contest.slug})"


class Registration(models.Model):
    class Track(models.TextChoices):
        FULL = "full", "Full (laptop, proctored, prize eligible)"
        LITE = "lite", "Lite (phone, not prize eligible)"

    class Pay(models.TextChoices):
        PENDING = "pending", "Pending"
        PAID = "paid", "Paid"
        WAIVED = "waived", "Waived"

    class Verify(models.TextChoices):
        NOT_REQUIRED = "not_required", "Not required"
        PENDING = "pending", "Pending live check"
        PASSED = "passed", "Passed"
        FAILED = "failed", "Failed"

    uid = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    contest = models.ForeignKey(Contest, on_delete=models.CASCADE, related_name="registrations")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="registrations")
    team = models.ForeignKey(Team, null=True, blank=True, on_delete=models.SET_NULL, related_name="members")
    track = models.CharField(max_length=8, choices=Track.choices, default=Track.FULL)
    payment_status = models.CharField(max_length=10, choices=Pay.choices, default=Pay.PENDING)
    amount_kes = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    proctor_consent_at = models.DateTimeField(null=True, blank=True)
    rules_accepted_at = models.DateTimeField(null=True, blank=True)
    proctor_setup_ok_at = models.DateTimeField(null=True, blank=True)
    proctor_heartbeat_at = models.DateTimeField(null=True, blank=True, help_text="Last sign of life from the proctoring client; submissions are refused if stale.")
    stream_stopped_at = models.DateTimeField(null=True, blank=True, help_text="When screen/camera/mic last ended; cleared on restore. Drives auto-DQ.")
    noise_baseline_db = models.FloatField(null=True, blank=True, help_text="Room-tone calibration captured during setup.")
    noise_warning_count = models.PositiveIntegerField(default=0)
    noise_flagged = models.BooleanField(default=False, help_text="Too many loud-noise warnings; shown to reviewers.")
    appeal_note = models.TextField(blank=True, help_text="Student's appeal after an auto-disqualification; shown to staff.")

    verification_status = models.CharField(max_length=14, choices=Verify.choices, default=Verify.NOT_REQUIRED)
    verification_notes = models.TextField(blank=True)
    disqualified = models.BooleanField(default=False)
    disqualified_reason = models.CharField(max_length=240, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("contest", "user")]

    def __str__(self):
        return f"{self.user} @ {self.contest.slug}"

    @property
    def can_compete(self):
        return self.payment_status in (self.Pay.PAID, self.Pay.WAIVED) and not self.disqualified

    @property
    def prize_eligible(self):
        return self.track == self.Track.FULL and not self.disqualified


class Payment(models.Model):
    registration = models.ForeignKey(Registration, on_delete=models.CASCADE, related_name="payments")
    provider = models.CharField(max_length=20, default="paystack")
    reference = models.CharField(max_length=80, unique=True)
    amount_kes = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=12, default="pending")  # pending | success | failed
    raw = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Submission(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        DONE = "done", "Done"
        ERROR = "error", "Judge error"

    registration = models.ForeignKey(Registration, on_delete=models.CASCADE, related_name="submissions")
    problem = models.ForeignKey(Problem, on_delete=models.CASCADE, related_name="submissions")
    language_id = models.PositiveIntegerField()
    source_code = models.TextField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    verdict = models.CharField(max_length=24, blank=True)  # accepted | partial | wrong_answer | compile_error | runtime_error | time_limit | judge_error
    passed = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField(default=0)
    score = models.PositiveIntegerField(default=0)
    results = models.JSONField(default=list, blank=True)  # per-test summary, hidden tests show no data
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class HintUnlock(models.Model):
    registration = models.ForeignKey(Registration, on_delete=models.CASCADE, related_name="hint_unlocks")
    hint = models.ForeignKey(Hint, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("registration", "hint")]


class ProctorEvent(models.Model):
    registration = models.ForeignKey(Registration, on_delete=models.CASCADE, related_name="proctor_events")
    kind = models.CharField(max_length=40)  # setup_ok, screen_stopped, camera_stopped, mic_stopped, tab_hidden, tab_visible, wrong_surface, ...
    detail = models.JSONField(default=dict, blank=True)
    client_time = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]


class RecordingChunk(models.Model):
    class Kind(models.TextChoices):
        SCREEN = "screen", "Screen"
        CAMERA = "camera", "Camera + microphone"

    registration = models.ForeignKey(Registration, on_delete=models.CASCADE, related_name="chunks")
    kind = models.CharField(max_length=8, choices=Kind.choices)
    session = models.CharField(max_length=40, blank=True, default="", help_text="Recording session id; a new one starts after reload/re-share.")
    seq = models.PositiveIntegerField()
    duration_ms = models.PositiveIntegerField(null=True, blank=True, help_text="How long this segment ran, for timeline sync.")
    file = models.FileField(upload_to="proctor/%Y/%m/%d/")
    size_bytes = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("registration", "kind", "session", "seq")]
        ordering = ["registration", "kind", "session", "seq"]


class Certificate(models.Model):
    """Issued certificate for a contest placement. `code` is the public
    verification token embedded in the QR code."""
    code = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    registration = models.ForeignKey(Registration, on_delete=models.CASCADE, related_name="certificates")
    contest = models.ForeignKey(Contest, on_delete=models.CASCADE, related_name="certificates")
    holder_name = models.CharField(max_length=160)
    rank = models.PositiveIntegerField()
    image_path = models.CharField(max_length=300, blank=True)
    issued_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("registration", "rank")]

    def __str__(self):
        return f"cert:{self.code} {self.holder_name} #{self.rank}"


class StaffRecordingView(models.Model):
    """Audit log: every time a staff member opens a student's recordings."""
    staff_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="recording_views")
    registration = models.ForeignKey(Registration, on_delete=models.CASCADE, related_name="recording_views")
    created_at = models.DateTimeField(auto_now_add=True)


class Visit(models.Model):
    """Anonymous page-view beacon for traffic stats. visitor_key is a hash of
    IP + user agent — we never store the raw IP."""
    path = models.CharField(max_length=300)
    visitor_key = models.CharField(max_length=64, db_index=True)
    user = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]


class Profile(models.Model):
    """Extra account fields that don't belong on auth.User: avatar, email
    verification state and the pending OTP code."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    avatar_url = models.URLField(max_length=500, blank=True)
    email_verified_at = models.DateTimeField(null=True, blank=True)
    otp_code_hash = models.CharField(max_length=128, blank=True)
    otp_expires_at = models.DateTimeField(null=True, blank=True)
    otp_attempts = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"profile:{self.user_id}"
