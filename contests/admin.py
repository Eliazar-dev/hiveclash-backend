from django.contrib import admin, messages

from .models import (
    Contest, Hint, HintUnlock, Payment, Problem, ProctorEvent, RecordingChunk,
    Registration, Submission, Team, TestCase,
)
from .scoring import build_leaderboard


class TestCaseInline(admin.TabularInline):
    model = TestCase
    extra = 2


class HintInline(admin.TabularInline):
    model = Hint
    extra = 0


@admin.register(Problem)
class ProblemAdmin(admin.ModelAdmin):
    list_display = ("title", "contest", "order", "points")
    list_filter = ("contest",)
    inlines = [TestCaseInline, HintInline]


class ProblemInline(admin.StackedInline):
    model = Problem
    extra = 0
    show_change_link = True
    fields = ("order", "title", "points")


@admin.action(description="Mark the top 5 prize-eligible entries as 'pending live check'")
def mark_finalists(modeladmin, request, queryset):
    for contest in queryset:
        rows = [r for r in build_leaderboard(contest) if r["prize_eligible"]][:5]
        names = {r["name"] for r in rows}
        count = 0
        for reg in contest.registrations.select_related("user", "team"):
            name = reg.team.name if reg.team_id else (reg.user.get_full_name() or reg.user.username)
            if name in names and reg.prize_eligible:
                reg.verification_status = Registration.Verify.PENDING
                reg.save(update_fields=["verification_status"])
                count += 1
        messages.info(request, f"{contest.title}: {count} registrations marked pending live check.")


@admin.register(Contest)
class ContestAdmin(admin.ModelAdmin):
    list_display = ("title", "status", "starts_at", "ends_at", "entry_fee_kes", "results_released")
    list_filter = ("status",)
    prepopulated_fields = {"slug": ("title",)}
    inlines = [ProblemInline]
    actions = [mark_finalists]
    fieldsets = (
        (None, {"fields": ("title", "slug", "tagline", "status", "description", "rules")}),
        ("Schedule", {"fields": ("registration_opens_at", "registration_closes_at", "starts_at", "ends_at", "freeze_minutes", "results_released")}),
        ("Money (edit any time)", {"fields": ("entry_fee_kes", "prize_1", "prize_2", "prize_3")}),
        ("Participation", {"fields": ("allow_teams", "max_team_size", "max_participants", "allowed_languages", "allow_lite_track", "require_proctoring", "wrong_attempt_penalty")}),
    )


@admin.action(description="Mark verification: passed")
def verify_passed(modeladmin, request, queryset):
    queryset.update(verification_status=Registration.Verify.PASSED)


@admin.action(description="Mark verification: failed")
def verify_failed(modeladmin, request, queryset):
    queryset.update(verification_status=Registration.Verify.FAILED)


@admin.action(description="Disqualify selected")
def disqualify(modeladmin, request, queryset):
    queryset.update(disqualified=True)


@admin.register(Registration)
class RegistrationAdmin(admin.ModelAdmin):
    list_display = ("user", "contest", "team", "track", "payment_status", "verification_status", "disqualified")
    list_filter = ("contest", "track", "payment_status", "verification_status", "disqualified")
    search_fields = ("user__email", "user__first_name", "user__last_name")
    actions = [verify_passed, verify_failed, disqualify]


@admin.register(Team)
class TeamAdmin(admin.ModelAdmin):
    list_display = ("name", "contest", "captain", "invite_code")


@admin.register(Submission)
class SubmissionAdmin(admin.ModelAdmin):
    list_display = ("id", "registration", "problem", "verdict", "passed", "total", "score", "created_at")
    list_filter = ("verdict", "problem__contest")


@admin.register(ProctorEvent)
class ProctorEventAdmin(admin.ModelAdmin):
    list_display = ("registration", "kind", "created_at")
    list_filter = ("kind", "registration__contest")


@admin.register(RecordingChunk)
class RecordingChunkAdmin(admin.ModelAdmin):
    list_display = ("registration", "kind", "seq", "size_bytes", "created_at")
    list_filter = ("kind", "registration__contest")


admin.site.register(Payment)
admin.site.register(HintUnlock)
