import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from .judge import normalize
from .models import Contest, Hint, Problem, Registration, Submission, TestCase

User = get_user_model()


def fake_run(source_code, language_id, stdin, cpu_time_limit=2.0, memory_limit_kb=256000):
    """Pretend judge: the program 'prints' double the number it reads, unless the source says BUG."""
    n = int(stdin.strip() or 0)
    out = str(n * 2 + (1 if "BUG" in source_code else 0)) + "\n"
    return {"status_id": 3, "stdout": out, "stderr": "", "compile_output": "", "message": "", "time": "0.01", "memory": 1000}


@override_settings(JUDGE_MODE="sync", DEBUG=True, PAYSTACK_SECRET_KEY="", PAYSTACK_CALLBACK_URL="https://x.test/done")
class ContestFlowTests(APITestCase):
    def setUp(self):
        now = timezone.now()
        self.contest = Contest.objects.create(
            title="Test Cup", slug="test-cup", status="published",
            registration_closes_at=now + timedelta(hours=1),
            starts_at=now - timedelta(minutes=30), ends_at=now + timedelta(hours=2),
            entry_fee_kes=Decimal("250.00"), prize_1="KES 1", prize_2="KES 2", prize_3="KES 3",
            freeze_minutes=15, wrong_attempt_penalty=5,
        )
        self.p1 = Problem.objects.create(contest=self.contest, title="Double", statement="x2", points=100, order=1)
        for i, (a, e, s) in enumerate([(1, 2, True), (5, 10, False), (7, 14, False), (9, 18, False)], start=1):
            TestCase.objects.create(problem=self.p1, input_data=f"{a}\n", expected_output=f"{e}\n", is_sample=s, order=i)
        self.hint = Hint.objects.create(problem=self.p1, text="Multiply by two", cost_points=10)

    def make_user(self, email):
        r = self.client.post("/api/auth/register/", {"email": email, "password": "S3cure-pass-42", "full_name": "Test Person"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        t = self.client.post("/api/auth/token/", {"username": email, "password": "S3cure-pass-42"}, format="json")
        self.assertEqual(t.status_code, 200, t.content)
        return t.json()["access"]

    def auth(self, token):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def register_and_pay(self, email, **extra):
        token = self.make_user(email)
        self.auth(token)
        body = {"track": "full", "accept_rules": True, "proctor_consent": True, "team_mode": "solo"}
        body.update(extra)
        r = self.client.post("/api/contests/test-cup/register/", body, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        ref = r.json()["payment"]["reference"]
        self.assertTrue(r.json()["payment"]["simulated"])
        self.assertEqual(r.json()["registration"]["payment_status"], "pending")
        s = self.client.post("/api/payments/simulate/", {"reference": ref}, format="json")
        self.assertEqual(s.status_code, 200, s.content)
        me = self.client.get("/api/contests/test-cup/me/").json()["registration"]
        self.assertEqual(me["payment_status"], "paid")
        return token, r.json()

    def finish_proctor_setup(self):
        bad = self.client.post("/api/contests/test-cup/proctor/events/", {"kind": "setup_ok", "detail": {"display_surface": "browser", "camera": True, "microphone": True}}, format="json")
        self.assertEqual(bad.status_code, 400)
        ok = self.client.post("/api/contests/test-cup/proctor/events/", {"kind": "setup_ok", "detail": {"display_surface": "monitor", "camera": True, "microphone": True}}, format="json")
        self.assertEqual(ok.status_code, 201, ok.content)

    def test_public_contest_shows_editable_fee_and_prizes(self):
        r = self.client.get("/api/contests/test-cup/").json()
        self.assertEqual(r["entry_fee_kes"], "250.00")
        self.assertEqual(r["prizes"], {"first": "KES 1", "second": "KES 2", "third": "KES 3"})
        self.contest.entry_fee_kes = Decimal("999")
        self.contest.save()
        self.assertEqual(self.client.get("/api/contests/test-cup/").json()["entry_fee_kes"], "999.00")

    def test_draft_contest_is_hidden(self):
        Contest.objects.filter(pk=self.contest.pk).update(status="draft")
        self.assertEqual(self.client.get("/api/contests/").json(), [])
        self.assertEqual(self.client.get("/api/contests/test-cup/").status_code, 404)

    def test_must_pay_and_setup_before_problems(self):
        token = self.make_user("a@x.ke")
        self.auth(token)
        self.client.post("/api/contests/test-cup/register/", {"track": "full", "accept_rules": True, "proctor_consent": True}, format="json")
        r = self.client.get("/api/contests/test-cup/problems/")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["code"], "payment_required")
        reg = Registration.objects.get()
        reg.payment_status = "paid"
        reg.save()
        r = self.client.get("/api/contests/test-cup/problems/")
        self.assertEqual(r.json()["code"], "proctor_setup_required")
        self.finish_proctor_setup()
        r = self.client.get("/api/contests/test-cup/problems/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["problems"]), 1)
        # hidden tests are never sent
        self.assertEqual(len(r.json()["problems"][0]["samples"]), 1)

    def test_consent_and_rules_required(self):
        self.auth(self.make_user("b@x.ke"))
        r = self.client.post("/api/contests/test-cup/register/", {"track": "full", "accept_rules": True}, format="json")
        self.assertEqual(r.json()["code"], "consent_required")
        r = self.client.post("/api/contests/test-cup/register/", {"track": "full", "proctor_consent": True}, format="json")
        self.assertEqual(r.json()["code"], "rules_required")

    def test_submit_scoring_and_leaderboard_with_penalty_and_hint(self):
        with mock.patch("contests.judge.run_code", side_effect=fake_run):
            self.register_and_pay("c@x.ke")
            self.finish_proctor_setup()
            url = "/api/contests/test-cup/problems/%d/submit/" % self.p1.id
            wrong = self.client.post(url, {"language_id": 71, "source_code": "print('BUG')"}, format="json")
            self.assertEqual(wrong.status_code, 202, wrong.content)
            self.assertEqual(wrong.json()["verdict"], "wrong_answer")
            self.assertEqual(wrong.json()["score"], 0)
            good = self.client.post(url, {"language_id": 71, "source_code": "print(int(input())*2)"}, format="json").json()
            self.assertEqual(good["verdict"], "accepted")
            self.assertEqual(good["score"], 100)
            bad_lang = self.client.post(url, {"language_id": 9999, "source_code": "x"}, format="json")
            self.assertEqual(bad_lang.json()["code"], "bad_language")
            # unlock the hint (cost 10)
            h = self.client.post("/api/contests/test-cup/problems/%d/hints/%d/unlock/" % (self.p1.id, self.hint.id))
            self.assertEqual(h.json()["text"], "Multiply by two")
            lb = self.client.get("/api/contests/test-cup/leaderboard/").json()
            # best=100 made as 2nd submission after 1 wrong: 100 - 5*1 - 10 hint = 85
            self.assertEqual(lb["rows"][0]["total"], 85)
            self.assertEqual(lb["rows"][0]["solved"], 1)
            self.assertEqual(lb["rows"][0]["rank"], 1)

    def test_hidden_test_data_never_leaks(self):
        secret_in, secret_out = "424242", "HIDDEN_OUTPUT_9X"
        TestCase.objects.create(problem=self.p1, input_data="424242\n", expected_output="HIDDEN_OUTPUT_9X\n", is_sample=False, order=9)
        with mock.patch("contests.judge.run_code", side_effect=fake_run):
            self.register_and_pay("hide@x.ke")
            self.finish_proctor_setup()
            sub = self.client.post("/api/contests/test-cup/problems/%d/submit/" % self.p1.id, {"language_id": 71, "source_code": "ok"}, format="json").json()
            sid = sub["id"]
        # problems list: samples only, no hidden data
        probs = self.client.get("/api/contests/test-cup/problems/").content.decode()
        self.assertNotIn(secret_in, probs)
        self.assertNotIn(secret_out, probs)
        # run endpoint: only sample tests are executed
        run = self.client.post("/api/contests/test-cup/problems/%d/run/" % self.p1.id, {"language_id": 71, "source_code": "ok"}, format="json")
        self.assertNotIn(secret_in, run.content.decode())
        self.assertNotIn(secret_out, run.content.decode())
        # submission detail + list: verdicts ok, but no hidden input/expected/got
        detail = self.client.get("/api/contests/test-cup/submissions/%d/" % sid).content.decode()
        self.assertNotIn(secret_in, detail)
        self.assertNotIn(secret_out, detail)
        lst = self.client.get("/api/contests/test-cup/submissions/").content.decode()
        self.assertNotIn(secret_in, lst)
        self.assertNotIn(secret_out, lst)
        # sanity: the sample test's expected output IS visible
        self.assertIn('"expected":"2\\n"', probs)

    def test_partial_credit(self):
        # judge says wrong for 'BUG' on all tests (0/4); make a program right on only some inputs
        def flaky(source_code, language_id, stdin, *a, **kw):
            n = int(stdin.strip())
            out = str(n * 2 if n < 8 else 0) + "\n"
            return {"status_id": 3, "stdout": out, "stderr": "", "compile_output": "", "message": "", "time": "0.01", "memory": 1}
        with mock.patch("contests.judge.run_code", side_effect=flaky):
            self.register_and_pay("d@x.ke")
            self.finish_proctor_setup()
            r = self.client.post("/api/contests/test-cup/problems/%d/submit/" % self.p1.id, {"language_id": 71, "source_code": "x"}, format="json").json()
            self.assertEqual((r["passed"], r["total"], r["verdict"], r["score"]), (3, 4, "partial", 75))

    def test_freeze_hides_late_submissions_from_public(self):
        with mock.patch("contests.judge.run_code", side_effect=fake_run):
            self.register_and_pay("e@x.ke")
            self.finish_proctor_setup()
            self.client.post("/api/contests/test-cup/problems/%d/submit/" % self.p1.id, {"language_id": 71, "source_code": "print(1)"}, format="json")
        # move the end so that now is inside the freeze window
        Contest.objects.filter(pk=self.contest.pk).update(ends_at=timezone.now() + timedelta(minutes=5))
        self.client.credentials()  # anonymous viewer
        lb = self.client.get("/api/contests/test-cup/leaderboard/").json()
        self.assertTrue(lb["frozen"])
        self.assertEqual(lb["rows"][0]["total"], 0)  # the submission happened inside the frozen window
        # after the end, still frozen until results are released
        Contest.objects.filter(pk=self.contest.pk).update(ends_at=timezone.now() - timedelta(seconds=1))
        self.assertTrue(self.client.get("/api/contests/test-cup/leaderboard/").json()["frozen"])
        Contest.objects.filter(pk=self.contest.pk).update(results_released=True)
        lb = self.client.get("/api/contests/test-cup/leaderboard/").json()
        self.assertFalse(lb["frozen"])
        self.assertEqual(lb["rows"][0]["total"], 100 - 0)

    def test_team_create_join_and_shared_score(self):
        with mock.patch("contests.judge.run_code", side_effect=fake_run):
            _, first = self.register_and_pay("t1@x.ke", team_mode="create", team_name="Kisumu Coders")
            code = Registration.objects.get(user__email="t1@x.ke").team.invite_code
            self.finish_proctor_setup()
            self.client.post("/api/contests/test-cup/problems/%d/submit/" % self.p1.id, {"language_id": 71, "source_code": "ok"}, format="json")
            self.register_and_pay("t2@x.ke", team_mode="join", invite_code=code)
            lb = self.client.get("/api/contests/test-cup/leaderboard/").json()
            self.assertEqual(len(lb["rows"]), 1)
            self.assertTrue(lb["rows"][0]["is_team"])
            self.assertEqual(lb["rows"][0]["name"], "Kisumu Coders")
            self.assertEqual(lb["rows"][0]["total"], 100)
            dup = self.client.post("/api/contests/test-cup/register/", {"track": "full", "accept_rules": True, "proctor_consent": True}, format="json")
            self.assertEqual(dup.status_code, 409)

    def test_lite_track_is_not_prize_eligible(self):
        with mock.patch("contests.judge.run_code", side_effect=fake_run):
            token = self.make_user("l@x.ke")
            self.auth(token)
            self.client.post("/api/contests/test-cup/register/", {"track": "lite", "accept_rules": True}, format="json")
            reg = Registration.objects.get()
            reg.payment_status = "paid"
            reg.save()
            r = self.client.post("/api/contests/test-cup/problems/%d/submit/" % self.p1.id, {"language_id": 71, "source_code": "ok"}, format="json")
            self.assertEqual(r.status_code, 202)  # no proctor setup needed for lite
            lb = self.client.get("/api/contests/test-cup/leaderboard/").json()
            self.assertFalse(lb["rows"][0]["prize_eligible"])
            self.assertEqual(self.client.get("/api/contests/test-cup/leaderboard/?eligible=1").json()["rows"], [])

    def test_free_contest_is_waived(self):
        Contest.objects.filter(pk=self.contest.pk).update(entry_fee_kes=Decimal("0"))
        self.auth(self.make_user("f@x.ke"))
        r = self.client.post("/api/contests/test-cup/register/", {"track": "full", "accept_rules": True, "proctor_consent": True}, format="json").json()
        self.assertEqual(r["registration"]["payment_status"], "waived")
        self.assertNotIn("payment", r)

    def test_registration_closed(self):
        Contest.objects.filter(pk=self.contest.pk).update(registration_closes_at=timezone.now() - timedelta(minutes=1))
        self.auth(self.make_user("g@x.ke"))
        r = self.client.post("/api/contests/test-cup/register/", {"track": "full", "accept_rules": True, "proctor_consent": True}, format="json")
        self.assertEqual(r.json()["code"], "registration_closed")

    def test_proctor_chunk_upload_and_staff_flags(self):
        with override_settings(MEDIA_ROOT="/tmp/contest_test_media"):
            self.register_and_pay("h@x.ke")
            self.finish_proctor_setup()
            self.client.post("/api/contests/test-cup/proctor/events/", {"kind": "tab_hidden", "detail": {}}, format="json")
            f = SimpleUploadedFile("c.webm", b"x" * 1000, content_type="video/webm")
            r = self.client.post("/api/contests/test-cup/proctor/chunks/", {"kind": "screen", "seq": 0, "file": f}, format="multipart")
            self.assertEqual(r.status_code, 201, r.content)
            f2 = SimpleUploadedFile("c.webm", b"x" * 1000, content_type="video/webm")
            again = self.client.post("/api/contests/test-cup/proctor/chunks/", {"kind": "screen", "seq": 0, "file": f2}, format="multipart")
            self.assertEqual(again.status_code, 200)  # idempotent retry
            self.assertEqual(self.client.get("/api/staff/contests/test-cup/flags/").status_code, 403)
            staff = User.objects.create_user("boss@x.ke", "boss@x.ke", "S3cure-pass-42", is_staff=True)
            self.client.force_authenticate(staff)
            rows = self.client.get("/api/staff/contests/test-cup/flags/").json()
            self.assertEqual(rows[0]["chunks"], 1)
            self.assertEqual(rows[0]["events"]["tab_hidden"], 1)

    def test_presign_unavailable_without_r2(self):
        self.register_and_pay("np@x.ke")
        self.finish_proctor_setup()
        r = self.client.post("/api/contests/test-cup/proctor/chunks/presign/", {"kind": "screen", "seq": 0}, format="json")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["code"], "presign_unavailable")

    @override_settings(USE_R2=True)
    def test_r2_presign_and_key_registration(self):
        self.register_and_pay("r2@x.ke")
        self.finish_proctor_setup()
        with mock.patch("contests.storage.presign_put", return_value="https://r2.example/put") as pp, \
             mock.patch("contests.storage.head_size", return_value=4321):
            pre = self.client.post("/api/contests/test-cup/proctor/chunks/presign/", {"kind": "screen", "seq": 0, "content_type": "video/webm"}, format="json")
            self.assertEqual(pre.status_code, 200, pre.content)
            self.assertEqual(pre.json()["upload_url"], "https://r2.example/put")
            key = pre.json()["key"]
            self.assertIn("/screen/0.webm", key)
            # key outside this registration's prefix is rejected
            bad = self.client.post("/api/contests/test-cup/proctor/chunks/", {"kind": "screen", "seq": 1, "key": "proctor/test-cup/other/screen/1.webm"}, format="json")
            self.assertEqual(bad.status_code, 400)
            ok = self.client.post("/api/contests/test-cup/proctor/chunks/", {"kind": "screen", "seq": 0, "key": key}, format="json")
            self.assertEqual(ok.status_code, 201, ok.content)
            from .models import RecordingChunk
            chunk = RecordingChunk.objects.get()
            self.assertEqual(chunk.size_bytes, 4321)
            self.assertEqual(chunk.file.name, key)
            # idempotent retry
            again = self.client.post("/api/contests/test-cup/proctor/chunks/", {"kind": "screen", "seq": 0, "key": key}, format="json")
            self.assertEqual(again.status_code, 200)
            self.assertTrue(again.json()["duplicate"])
        # object missing in R2 → 409
        with mock.patch("contests.storage.head_size", return_value=None):
            miss = self.client.post("/api/contests/test-cup/proctor/chunks/", {"kind": "camera", "seq": 0, "key": key.replace("screen", "camera")}, format="json")
            self.assertEqual(miss.status_code, 409)
        # staff gets a short-lived signed URL
        staff = User.objects.create_user("rev@x.ke", "rev@x.ke", "S3cure-pass-42", is_staff=True)
        self.client.force_authenticate(staff)
        with mock.patch("contests.storage.presign_get", return_value="https://r2.example/signed") as pg:
            r = self.client.get("/api/staff/contests/test-cup/chunks/%d/" % chunk.id)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["url"], "https://r2.example/signed")
            pg.assert_called_once()

    @override_settings(PAYSTACK_SECRET_KEY="sk_test_secret", DEBUG=False)
    def test_paystack_webhook_signature_and_amount(self):
        self.auth(self.make_user("w@x.ke"))
        with mock.patch("contests.payments.requests.post") as post:
            post.return_value.json.return_value = {"data": {"authorization_url": "https://paystack.test/pay"}}
            post.return_value.raise_for_status = lambda: None
            r = self.client.post("/api/contests/test-cup/register/", {"track": "full", "accept_rules": True, "proctor_consent": True}, format="json")
        self.assertEqual(r.json()["payment"]["authorization_url"], "https://paystack.test/pay")
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["amount"], 25000)  # KES 250 in smallest unit
        ref = r.json()["payment"]["reference"]
        body = json.dumps({"event": "charge.success", "data": {"reference": ref, "amount": 25000}}).encode()
        self.client.credentials()
        bad = self.client.post("/api/payments/webhook/paystack/", data=body, content_type="application/json", HTTP_X_PAYSTACK_SIGNATURE="nope")
        self.assertEqual(bad.status_code, 401)
        sig = hmac.new(b"sk_test_secret", body, hashlib.sha512).hexdigest()
        ok = self.client.post("/api/payments/webhook/paystack/", data=body, content_type="application/json", HTTP_X_PAYSTACK_SIGNATURE=sig)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(Registration.objects.get().payment_status, "paid")
        # wrong amount must NOT mark paid
        Registration.objects.update(payment_status="pending")
        from .models import Payment
        Payment.objects.update(status="pending")
        body2 = json.dumps({"event": "charge.success", "data": {"reference": ref, "amount": 100}}).encode()
        sig2 = hmac.new(b"sk_test_secret", body2, hashlib.sha512).hexdigest()
        self.client.post("/api/payments/webhook/paystack/", data=body2, content_type="application/json", HTTP_X_PAYSTACK_SIGNATURE=sig2)
        self.assertEqual(Registration.objects.get().payment_status, "pending")

    @override_settings(PAYSTACK_SECRET_KEY="sk_test_secret", DEBUG=True)
    def test_simulate_endpoint_disabled_when_paystack_configured(self):
        self.auth(self.make_user("s@x.ke"))
        self.assertEqual(self.client.post("/api/payments/simulate/", {"reference": "x"}, format="json").status_code, 403)


class NormalizeTests(APITestCase):
    def test_trailing_whitespace_ignored(self):
        self.assertEqual(normalize("1 2  \r\n3\n\n"), normalize("1 2\n3"))
        self.assertNotEqual(normalize("1 2"), normalize("1  2"))


@override_settings(JUDGE_MODE="sync", DEBUG=True, PAYSTACK_SECRET_KEY="", PAYSTACK_CALLBACK_URL="https://x.test/done")
class StaffApiTests(APITestCase):
    """The React admin panel's backend: staff-only CRUD + actions."""

    def setUp(self):
        now = timezone.now()
        self.staff = User.objects.create_user("boss@x.ke", "boss@x.ke", "S3cure-pass-42", is_staff=True)
        self.user = User.objects.create_user("player@x.ke", "player@x.ke", "S3cure-pass-42")
        self.contest = Contest.objects.create(
            title="Admin Cup", slug="admin-cup", status="published",
            registration_closes_at=now + timedelta(hours=1),
            starts_at=now - timedelta(minutes=10), ends_at=now + timedelta(hours=1),
            entry_fee_kes=Decimal("100.00"),
        )
        self.problem = Problem.objects.create(contest=self.contest, title="P1", statement="s", points=50, order=1)
        TestCase.objects.create(problem=self.problem, input_data="1\n", expected_output="2\n", is_sample=True, order=1)
        self.reg = Registration.objects.create(contest=self.contest, user=self.user, track="full", payment_status="paid", amount_kes=Decimal("100"))
        self.client.force_authenticate(self.staff)

    def test_non_staff_gets_403(self):
        self.client.force_authenticate(self.user)
        for url in ("/api/staff/stats/", "/api/staff/contests/", "/api/staff/registrations/", "/api/staff/users/",
                    "/api/staff/submissions/", "/api/staff/payments/", "/api/staff/teams/"):
            self.assertEqual(self.client.get(url).status_code, 403, url)
        self.client.force_authenticate(self.staff)

    def test_stats(self):
        r = self.client.get("/api/staff/stats/").json()
        self.assertEqual(r["contests_total"], 1)
        self.assertEqual(r["registrations_paid"], 1)
        self.assertEqual(Decimal(r["revenue_kes"]), Decimal("100.00"))

    def test_contest_crud(self):
        r = self.client.post("/api/staff/contests/", {
            "slug": "new-cup", "title": "New Cup",
            "starts_at": "2030-01-01T10:00:00Z", "ends_at": "2030-01-01T14:00:00Z",
            "registration_closes_at": "2030-01-01T09:00:00Z",
            "status": "draft", "entry_fee_kes": "250",
        }, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        slug = r.json()["slug"]
        # duplicate slug rejected
        self.assertEqual(self.client.post("/api/staff/contests/", {"slug": slug, "title": "X"}, format="json").status_code, 409)
        # patch fee + publish
        p = self.client.patch(f"/api/staff/contests/{slug}/", {"entry_fee_kes": "500", "status": "published"}, format="json")
        self.assertEqual(p.json()["entry_fee_kes"], "500")
        self.assertEqual(p.json()["status"], "published")
        # list includes drafts (staff sees all)
        slugs = [c["slug"] for c in self.client.get("/api/staff/contests/").json()]
        self.assertIn(slug, slugs)
        self.assertEqual(self.client.delete(f"/api/staff/contests/{slug}/").status_code, 204)

    def test_problem_nested_crud(self):
        r = self.client.post("/api/staff/contests/admin-cup/problems/", {
            "title": "P2", "statement": "stmt", "points": 75, "order": 2,
            "tests": [{"input_data": "5\n", "expected_output": "10\n", "is_sample": True, "order": 1},
                      {"input_data": "9\n", "expected_output": "18\n", "is_sample": False, "order": 2}],
            "hints": [{"text": "double it", "cost_points": 5, "order": 1}],
        }, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        pid = r.json()["id"]
        self.assertEqual(len(r.json()["tests"]), 2)
        self.assertEqual(len(r.json()["hints"]), 1)
        # patch replaces children
        p = self.client.patch(f"/api/staff/problems/{pid}/", {"points": 80, "tests": [{"input_data": "1\n", "expected_output": "2\n", "is_sample": True}], "hints": []}, format="json")
        self.assertEqual(p.json()["points"], 80)
        self.assertEqual(len(p.json()["tests"]), 1)
        self.assertEqual(p.json()["hints"], [])
        self.assertEqual(self.client.delete(f"/api/staff/problems/{pid}/").status_code, 204)

    def test_registration_actions(self):
        uid = str(self.reg.uid)
        # verify + disqualify
        r = self.client.patch(f"/api/staff/registrations/{uid}/", {"verification_status": "pending", "verification_notes": "check cam"}, format="json")
        self.assertEqual(r.json()["verification_status"], "pending")
        r = self.client.patch(f"/api/staff/registrations/{uid}/", {"verification_status": "passed"}, format="json")
        self.assertEqual(r.json()["verification_status"], "passed")
        # waive payment on a pending reg
        reg2 = Registration.objects.create(contest=self.contest, user=User.objects.create_user("p2@x.ke", "p2@x.ke", "x" * 12), payment_status="pending", amount_kes=100)
        r = self.client.patch(f"/api/staff/registrations/{reg2.uid}/", {"payment_status": "waived"}, format="json")
        self.assertEqual(r.json()["payment_status"], "waived")
        # disqualify
        r = self.client.patch(f"/api/staff/registrations/{uid}/", {"disqualified": True, "disqualified_reason": "cheating"}, format="json")
        self.assertTrue(r.json()["disqualified"])
        self.reg.refresh_from_db()
        self.assertFalse(self.reg.can_compete)

    def test_lists(self):
        users = self.client.get("/api/staff/users/").json()
        self.assertTrue(any(u["email"] == "player@x.ke" for u in users))
        Registration.objects.create(contest=self.contest, user=User.objects.create_user("p3@x.ke", "p3@x.ke", "x" * 12), payment_status="pending", amount_kes=100)
        regs = self.client.get(f"/api/staff/registrations/?contest={self.contest.slug}").json()
        self.assertEqual(len(regs), 2)
        # contest filter on submissions/payments/users
        self.assertEqual(self.client.get("/api/staff/submissions/?contest=admin-cup").json(), [])
        teams = self.client.get("/api/staff/teams/").json()
        self.assertEqual(teams, [])
        # invalid contest filter just returns empty
        self.assertEqual(self.client.get("/api/staff/registrations/?contest=nope").json(), [])


class Phase4Tests(APITestCase):
    """Certificates, similarity report and finalist listing."""

    def setUp(self):
        now = timezone.now()
        self.staff = User.objects.create_user("boss2@x.ke", "boss2@x.ke", "S3cure-pass-42", is_staff=True)
        self.u1 = User.objects.create_user("a@x.ke", "a@x.ke", "S3cure-pass-42", first_name="Alice")
        self.u2 = User.objects.create_user("b@x.ke", "b@x.ke", "S3cure-pass-42", first_name="Bob")
        self.contest = Contest.objects.create(
            title="Cert Cup", slug="cert-cup", status="published",
            registration_closes_at=now - timedelta(hours=1),
            starts_at=now - timedelta(hours=2), ends_at=now - timedelta(hours=1),
            entry_fee_kes=Decimal("0"), results_released=True,
        )
        self.problem = Problem.objects.create(contest=self.contest, title="P1", statement="s", points=50, order=1)
        TestCase.objects.create(problem=self.problem, input_data="1\n", expected_output="1\n", is_sample=True, order=1)
        self.reg1 = Registration.objects.create(contest=self.contest, user=self.u1, track="full", payment_status="waived", amount_kes=0)
        self.reg2 = Registration.objects.create(contest=self.contest, user=self.u2, track="full", payment_status="waived", amount_kes=0)
        src = "def solve():\n    n = int(input())\n    print(n * 2)\n"
        Submission.objects.create(registration=self.reg1, problem=self.problem, language_id=1, source_code=src, status="done", verdict="accepted", score=50)
        Submission.objects.create(registration=self.reg2, problem=self.problem, language_id=1, source_code=src, status="done", verdict="accepted", score=50)
        self.client.force_authenticate(self.staff)

    def test_certificates_issue_verify_image(self):
        r = self.client.post("/api/staff/contests/cert-cup/certificates/", {"top": 3}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        certs = r.json()["certificates"]
        self.assertGreaterEqual(len(certs), 1)
        code = certs[0]["code"]
        # public verify endpoint, no auth
        self.client.force_authenticate(None)
        v = self.client.get(f"/api/certificates/{code}/")
        self.assertEqual(v.status_code, 200)
        self.assertTrue(v.json()["valid"])
        self.assertEqual(v.json()["rank"], 1)
        img = self.client.get(f"/api/certificates/{code}/image/")
        self.assertEqual(img.status_code, 200)
        self.assertEqual(img["Content-Type"], "image/png")
        # unknown code 404s
        import uuid
        self.assertEqual(self.client.get(f"/api/certificates/{uuid.uuid4()}/").status_code, 404)

    def test_certificates_staff_only(self):
        self.client.force_authenticate(self.u1)
        self.assertEqual(self.client.get("/api/staff/contests/cert-cup/certificates/").status_code, 403)
        self.assertEqual(self.client.post("/api/staff/contests/cert-cup/certificates/", {}, format="json").status_code, 403)
        self.client.force_authenticate(self.staff)

    def test_similarity_flags_copy(self):
        r = self.client.get("/api/staff/contests/cert-cup/similarity/?threshold=0.8")
        self.assertEqual(r.status_code, 200)
        pairs = r.json()["pairs"]
        self.assertTrue(any(p["user_a"] in ("a@x.ke", "b@x.ke") and p["user_b"] in ("a@x.ke", "b@x.ke") for p in pairs))
        self.client.force_authenticate(self.u1)
        self.assertEqual(self.client.get("/api/staff/contests/cert-cup/similarity/").status_code, 403)
        self.client.force_authenticate(self.staff)

    def test_finalists_lists_top_with_verification(self):
        r = self.client.get("/api/staff/contests/cert-cup/finalists/")
        self.assertEqual(r.status_code, 200)
        rows = r.json()["rows"]
        self.assertTrue(rows)
        self.assertIn("registrations", rows[0])
        self.assertIn(rows[0]["registrations"][0]["verification_status"], ("not_required", "pending", "passed", "failed"))
        self.client.force_authenticate(self.u1)
        self.assertEqual(self.client.get("/api/staff/contests/cert-cup/finalists/").status_code, 403)


@override_settings(JUDGE_MODE="sync", DEBUG=True, PAYSTACK_SECRET_KEY="", PAYSTACK_CALLBACK_URL="https://x.test/done")
class ProctorLockTests(APITestCase):
    """Heartbeat rule: submissions are refused when the proctoring feed goes silent."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()  # throttle counters live outside the test transaction
        now = timezone.now()
        self.contest = Contest.objects.create(
            title="Lock Cup", slug="lock-cup", status="published",
            registration_closes_at=now + timedelta(hours=1),
            starts_at=now - timedelta(minutes=30), ends_at=now + timedelta(hours=2),
            entry_fee_kes=Decimal("0"),
        )
        self.problem = Problem.objects.create(contest=self.contest, title="P", statement="s", points=10, order=1)
        TestCase.objects.create(problem=self.problem, input_data="1\n", expected_output="1\n", is_sample=True, order=1)
        self.user = User.objects.create_user("lock@x.ke", "lock@x.ke", "S3cure-pass-42")
        self.reg = Registration.objects.create(
            contest=self.contest, user=self.user, track="full",
            payment_status="waived", amount_kes=0,
            proctor_consent_at=now, rules_accepted_at=now, proctor_setup_ok_at=now,
        )
        self.client.force_authenticate(self.user)

    def submit(self):
        return self.client.post(
            f"/api/contests/lock-cup/problems/{self.problem.id}/submit/",
            {"language_id": 71, "source_code": "print(1)"}, format="json")

    def test_fresh_heartbeat_allows_submit(self):
        self.reg.proctor_heartbeat_at = timezone.now()
        self.reg.save()
        with mock.patch("contests.judge.run_code", side_effect=fake_run):
            r = self.submit()
        self.assertEqual(r.status_code, 202, r.content)

    def test_stale_heartbeat_blocks_submit(self):
        self.reg.proctor_heartbeat_at = timezone.now() - timedelta(seconds=61)
        self.reg.save()
        r = self.submit()
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["code"], "proctor_paused")
        # a heartbeat revives it
        h = self.client.post("/api/contests/lock-cup/proctor/heartbeat/", {}, format="json")
        self.assertEqual(h.status_code, 200)
        self.reg.refresh_from_db()
        self.assertIsNotNone(self.reg.proctor_heartbeat_at)
        with mock.patch("contests.judge.run_code", side_effect=fake_run):
            self.assertEqual(self.submit().status_code, 202)

    def test_no_heartbeat_blocks_submit(self):
        self.reg.proctor_heartbeat_at = None
        self.reg.save()
        r = self.submit()
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["code"], "proctor_paused")

    def test_lite_track_never_blocked(self):
        self.reg.track = "lite"
        self.reg.proctor_heartbeat_at = None
        self.reg.save()
        with mock.patch("contests.judge.run_code", side_effect=fake_run):
            self.assertEqual(self.submit().status_code, 202)


@override_settings(JUDGE_MODE="sync", DEBUG=True, PAYSTACK_SECRET_KEY="", PAYSTACK_CALLBACK_URL="https://x.test/done")
class ReviewApiTests(APITestCase):
    """Staff review list + per-student review detail."""

    def setUp(self):
        now = timezone.now()
        self.staff = User.objects.create_user("boss3@x.ke", "boss3@x.ke", "S3cure-pass-42", is_staff=True)
        self.user = User.objects.create_user("rev@x.ke", "rev@x.ke", "S3cure-pass-42")
        self.contest = Contest.objects.create(
            title="Rev Cup", slug="rev-cup", status="published",
            registration_closes_at=now + timedelta(hours=1),
            starts_at=now - timedelta(minutes=30), ends_at=now + timedelta(hours=2),
            entry_fee_kes=Decimal("0"),
        )
        self.problem = Problem.objects.create(contest=self.contest, title="P", statement="s", points=10, order=1)
        TestCase.objects.create(problem=self.problem, input_data="1\n", expected_output="1\n", is_sample=True, order=1)
        self.reg = Registration.objects.create(
            contest=self.contest, user=self.user, track="full",
            payment_status="waived", amount_kes=0, proctor_setup_ok_at=now,
        )
        self.client.force_authenticate(self.staff)

    def test_review_list_and_detail(self):
        from .models import ProctorEvent, RecordingChunk, StaffRecordingView, Submission

        # a 30-second pause, a paste flag and a chunk with a session
        p1 = ProctorEvent.objects.create(registration=self.reg, kind="contest_paused")
        p2 = ProctorEvent.objects.create(registration=self.reg, kind="contest_resumed")
        ProctorEvent.objects.filter(pk=p1.pk).update(created_at=timezone.now() - timedelta(minutes=5))
        ProctorEvent.objects.filter(pk=p2.pk).update(created_at=timezone.now() - timedelta(minutes=5) + timedelta(seconds=30))
        ProctorEvent.objects.create(registration=self.reg, kind="paste", detail={"length": 900})
        RecordingChunk.objects.create(
            registration=self.reg, kind="screen", session="sess-1", seq=0,
            duration_ms=60000, file="proctor/x.webm", size_bytes=10)
        Submission.objects.create(registration=self.reg, problem=self.problem, language_id=1, source_code="x", status="done", verdict="accepted", score=10)

        lst = self.client.get("/api/staff/contests/rev-cup/review/")
        self.assertEqual(lst.status_code, 200, lst.content)
        rows = lst.json()["rows"]
        row = next(r for r in rows if r["uid"] == str(self.reg.uid))
        self.assertEqual(row["paused_seconds"], 30)
        self.assertEqual(row["flag_count"], 1)  # the paste
        self.assertEqual(row["chunks"], 1)

        # flagged filter hides clean entries
        other = User.objects.create_user("clean@x.ke", "clean@x.ke", "S3cure-pass-42")
        Registration.objects.create(contest=self.contest, user=other, track="lite", payment_status="waived", amount_kes=0)
        flagged = self.client.get("/api/staff/contests/rev-cup/review/?flagged=1").json()["rows"]
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]["uid"], str(self.reg.uid))

        # detail payload: timeline pieces + audit log entry
        d = self.client.get(f"/api/staff/registrations/{self.reg.uid}/review/")
        self.assertEqual(d.status_code, 200, d.content)
        body = d.json()
        self.assertEqual(len(body["chunks"]), 1)
        self.assertEqual(body["chunks"][0]["session"], "sess-1")
        self.assertTrue(body["chunks"][0]["url"])
        self.assertEqual(len(body["events"]), 3)
        self.assertEqual(len(body["submissions"]), 1)
        self.assertTrue(StaffRecordingView.objects.filter(registration=self.reg, staff_user=self.staff).exists())

    def test_review_endpoints_staff_only(self):
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.get("/api/staff/contests/rev-cup/review/").status_code, 403)
        self.assertEqual(self.client.get(f"/api/staff/registrations/{self.reg.uid}/review/").status_code, 403)

    @override_settings(MEDIA_ROOT="/tmp/contest_test_media2")
    def test_delete_old_recordings_command(self):
        from io import StringIO
        from django.core.management import call_command
        from .models import RecordingChunk

        old = RecordingChunk.objects.create(
            registration=self.reg, kind="screen", seq=0, file="proctor/old.webm", size_bytes=10)
        RecordingChunk.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=40))
        RecordingChunk.objects.create(registration=self.reg, kind="screen", session="s2", seq=0, file="proctor/new.webm", size_bytes=10)
        out = StringIO()
        call_command("delete_old_recordings", "--days", "30", stdout=out)
        self.assertEqual(RecordingChunk.objects.count(), 1)
        self.assertIn("Deleted 1/1", out.getvalue())


@override_settings(JUDGE_MODE="sync", DEBUG=True, PAYSTACK_SECRET_KEY="", PAYSTACK_CALLBACK_URL="https://x.test/done")
class AutoDQTests(APITestCase):
    """Stream-stop grace period, heartbeat-lost DQ, noise warnings, appeals."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        now = timezone.now()
        self.contest = Contest.objects.create(
            title="DQ Cup", slug="dq-cup", status="published",
            registration_closes_at=now + timedelta(hours=1),
            starts_at=now - timedelta(minutes=30), ends_at=now + timedelta(hours=2),
            entry_fee_kes=Decimal("0"), stream_stop_grace_seconds=30,
        )
        self.problem = Problem.objects.create(contest=self.contest, title="P", statement="s", points=10, order=1)
        TestCase.objects.create(problem=self.problem, input_data="1\n", expected_output="1\n", is_sample=True, order=1)
        self.user = User.objects.create_user("dq@x.ke", "dq@x.ke", "S3cure-pass-42")
        self.reg = Registration.objects.create(
            contest=self.contest, user=self.user, track="full",
            payment_status="waived", amount_kes=0,
            proctor_consent_at=now, rules_accepted_at=now, proctor_setup_ok_at=now,
            proctor_heartbeat_at=now,
        )
        self.client.force_authenticate(self.user)

    def event(self, kind, detail=None):
        return self.client.post("/api/contests/dq-cup/proctor/events/", {"kind": kind, "detail": detail or {}}, format="json")

    def submit(self):
        return self.client.post(
            f"/api/contests/dq-cup/problems/{self.problem.id}/submit/",
            {"language_id": 71, "source_code": "print(1)"}, format="json")

    def test_stream_stop_within_grace_does_not_dq(self):
        self.assertEqual(self.event("stream_stopped").status_code, 201)
        self.reg.refresh_from_db()
        self.assertIsNotNone(self.reg.stream_stopped_at)
        # still inside grace: submissions allowed (heartbeat fresh)
        with mock.patch("contests.judge.run_code", side_effect=fake_run):
            self.assertEqual(self.submit().status_code, 202)
        self.reg.refresh_from_db()
        self.assertFalse(self.reg.disqualified)

    def test_stream_stop_past_grace_auto_dqs(self):
        from .models import ProctorEvent
        self.event("stream_stopped")
        Registration.objects.filter(pk=self.reg.pk).update(
            stream_stopped_at=timezone.now() - timedelta(seconds=31))
        r = self.submit()
        self.assertEqual(r.status_code, 403)
        self.reg.refresh_from_db()
        self.assertTrue(self.reg.disqualified)
        self.assertIn("30 seconds", self.reg.disqualified_reason)
        self.assertTrue(ProctorEvent.objects.filter(registration=self.reg, kind="auto_disqualified").exists())
        # further requests are refused as disqualified
        r2 = self.submit()
        self.assertEqual(r2.json()["code"], "disqualified")

    def test_restore_in_time_clears_stop(self):
        from .models import ProctorEvent
        self.event("stream_stopped")
        # student re-shares via /setup: setup_ok is the only restore signal —
        # heartbeats and queued chunk uploads must NOT clear the grace clock
        self.event("setup_ok", {"display_surface": "monitor", "camera": True, "microphone": True})
        self.reg.refresh_from_db()
        self.assertIsNone(self.reg.stream_stopped_at)
        self.assertTrue(ProctorEvent.objects.filter(registration=self.reg, kind="stream_restored").exists())
        # even long after, no DQ because the stop was resolved
        Registration.objects.filter(pk=self.reg.pk).update(
            proctor_heartbeat_at=timezone.now() - timedelta(seconds=40))
        with mock.patch("contests.judge.run_code", side_effect=fake_run):
            self.assertEqual(self.submit().status_code, 202)
        self.reg.refresh_from_db()
        self.assertFalse(self.reg.disqualified)

    def test_heartbeat_does_not_fake_a_restore(self):
        # queued uploads/heartbeats keep flowing after a stream stop; only an
        # explicit setup_ok may clear stream_stopped_at
        self.event("stream_stopped")
        self.client.post("/api/contests/dq-cup/proctor/heartbeat/", {}, format="json")
        self.reg.refresh_from_db()
        self.assertIsNotNone(self.reg.stream_stopped_at)

    def test_heartbeat_gap_90s_dqs_but_70s_only_locks(self):
        Registration.objects.filter(pk=self.reg.pk).update(
            proctor_heartbeat_at=timezone.now() - timedelta(seconds=70))
        r = self.submit()
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["code"], "proctor_paused")
        self.reg.refresh_from_db()
        self.assertFalse(self.reg.disqualified)  # gap alone under 90s: lock, not DQ

        Registration.objects.filter(pk=self.reg.pk).update(
            proctor_heartbeat_at=timezone.now() - timedelta(seconds=91))
        self.submit()
        self.reg.refresh_from_db()
        self.assertTrue(self.reg.disqualified)

    def test_auto_dq_can_be_disabled_per_contest(self):
        Contest.objects.filter(pk=self.contest.pk).update(auto_dq_on_stream_stop=False)
        self.event("stream_stopped")
        Registration.objects.filter(pk=self.reg.pk).update(
            stream_stopped_at=timezone.now() - timedelta(seconds=120))
        self.submit()
        self.reg.refresh_from_db()
        self.assertFalse(self.reg.disqualified)

    def test_scheduled_command_disqualifies(self):
        from io import StringIO
        from django.core.management import call_command
        self.event("stream_stopped")
        Registration.objects.filter(pk=self.reg.pk).update(
            stream_stopped_at=timezone.now() - timedelta(seconds=60))
        call_command("enforce_proctor_rules", stdout=StringIO())
        self.reg.refresh_from_db()
        self.assertTrue(self.reg.disqualified)

    def test_noise_warnings_flag_solo_entry(self):
        self.contest.noise_warnings_before_action = 2
        self.contest.save()
        for _ in range(2):
            r = self.event("noise_warning", {"level_db": -30, "duration_ms": 3500})
            self.assertEqual(r.status_code, 201)
        self.reg.refresh_from_db()
        self.assertEqual(self.reg.noise_warning_count, 2)
        self.assertTrue(self.reg.noise_flagged)
        self.assertFalse(self.reg.disqualified)  # warn_and_flag default: flag only

    def test_noise_warn_flag_and_dq_mode(self):
        self.contest.noise_detection = "warn_flag_and_dq"
        self.contest.noise_warnings_before_action = 1
        self.contest.save()
        self.event("noise_warning", {"level_db": -20})
        self.reg.refresh_from_db()
        self.assertTrue(self.reg.noise_flagged)
        self.assertTrue(self.reg.disqualified)

    def test_team_entries_exempt_from_noise(self):
        from .models import Team
        team = Team.objects.create(contest=self.contest, name="T", captain=self.user)
        self.reg.team = team
        self.reg.save()
        for _ in range(5):
            self.event("noise_warning", {"level_db": -10})
        self.reg.refresh_from_db()
        self.assertEqual(self.reg.noise_warning_count, 0)
        self.assertFalse(self.reg.noise_flagged)

    def test_noise_off_ignores_warnings(self):
        self.contest.noise_detection = "off"
        self.contest.save()
        self.event("noise_warning", {"level_db": -5})
        self.reg.refresh_from_db()
        self.assertEqual(self.reg.noise_warning_count, 0)

    def test_appeal_note_stored(self):
        self.reg.disqualified = True
        self.reg.disqualified_reason = "auto"
        self.reg.save()
        r = self.client.post("/api/contests/dq-cup/appeal/", {"note": "My webcam cable came loose, it was an accident."}, format="json")
        self.assertEqual(r.status_code, 200)
        self.reg.refresh_from_db()
        self.assertIn("webcam", self.reg.appeal_note)

    def test_staff_reversal_requires_note(self):
        staff = User.objects.create_user("boss4@x.ke", "boss4@x.ke", "S3cure-pass-42", is_staff=True)
        self.reg.disqualified = True
        self.reg.disqualified_reason = "auto"
        self.reg.save()
        uid = str(self.reg.uid)
        self.client.force_authenticate(staff)
        r = self.client.patch(f"/api/staff/registrations/{uid}/", {"disqualified": False}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["code"], "note_required")
        r = self.client.patch(f"/api/staff/registrations/{uid}/", {"disqualified": False, "note": "Verified on call — accidental stop."}, format="json")
        self.assertEqual(r.status_code, 200)
        self.reg.refresh_from_db()
        self.assertFalse(self.reg.disqualified)
        self.assertIn("Verified on call", self.reg.verification_notes)


class LoadContestTests(APITestCase):
    """The load_contest management command: draft creation, counts, refusals."""

    def _payload(self, slug="cup-test", samples=True, hidden=True):
        tests = []
        if samples:
            tests.append({"input_data": "1\n", "expected_output": "1\n", "is_sample": True})
        if hidden:
            tests.append({"input_data": "2\n", "expected_output": "2\n", "is_sample": False})
        return {
            "title": "Test Cup", "slug": slug, "tagline": "t", "description": "d", "rules": "r",
            "entry_fee_kes": "500.00", "prize_1": "p1", "allow_teams": True, "max_team_size": 3,
            "max_participants": 10, "allowed_languages": [{"id": 71, "name": "Python 3"}],
            "require_proctoring": True, "allow_lite_track": True, "freeze_minutes": 10,
            "wrong_attempt_penalty": 5,
            "problems": [
                {"title": "P1", "statement": "## Hi\n\n**bold**", "points": 100, "cpu_time_limit": 2.0,
                 "memory_limit_kb": 256000, "editorial": "ed", "hints": [["hint one", 10]], "tests": tests},
            ],
        }

    def _write(self, payload):
        import json, tempfile, os
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        self.addCleanup(os.unlink, path)
        return path

    def test_loads_draft_with_counts(self):
        from django.core.management import call_command
        path = self._write(self._payload())
        call_command("load_contest", path, starts="2030-01-10 14:00", hours=0.75, verbosity=0)
        c = Contest.objects.get(slug="cup-test")
        self.assertEqual(c.status, "draft")
        self.assertEqual(c.problems.count(), 1)
        self.assertEqual(c.problems.first().tests.count(), 2)
        self.assertEqual(c.problems.first().hints.count(), 1)
        self.assertEqual((c.ends_at - c.starts_at).total_seconds(), 0.75 * 3600)

    def test_duplicate_slug_refused_without_replace(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError
        path = self._write(self._payload())
        call_command("load_contest", path, starts="2030-01-10 14:00", hours=1, verbosity=0)
        with self.assertRaises(CommandError):
            call_command("load_contest", path, starts="2030-01-11 14:00", hours=1, verbosity=0)

    def test_problem_needs_sample_and_hidden(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError
        path = self._write(self._payload(samples=True, hidden=False))
        with self.assertRaises(CommandError):
            call_command("load_contest", path, starts="2030-01-10 14:00", hours=1, verbosity=0)
        self.assertFalse(Contest.objects.filter(slug="cup-test").exists())


class FinalistTests(APITestCase):
    """Top-5 finalist block in the contest payload after the contest ends."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        now = timezone.now()
        self.contest = Contest.objects.create(
            title="Final Cup", slug="final-cup", status="published",
            registration_closes_at=now - timedelta(hours=3),
            starts_at=now - timedelta(hours=2), ends_at=now - timedelta(minutes=5),
            entry_fee_kes=Decimal("0"), verification_meet_url="https://meet.google.com/abc-defg-hij",
        )
        self.problem = Problem.objects.create(contest=self.contest, title="P", statement="s", points=100, order=1)
        TestCase.objects.create(problem=self.problem, input_data="1\n", expected_output="1\n", is_sample=True, order=1)
        self.top = User.objects.create_user("top@x.ke", "top@x.ke", "S3cure-pass-42", first_name="Top")
        self.mid = User.objects.create_user("mid@x.ke", "mid@x.ke", "S3cure-pass-42")
        for u, score in ((self.top, 100), (self.mid, 40)):
            reg = Registration.objects.create(
                contest=self.contest, user=u, track="full",
                payment_status="waived", amount_kes=0, rules_accepted_at=now,
            )
            Submission.objects.create(
                registration=reg, problem=self.problem, language_id=71,
                source_code="print(1)", status="done", verdict="accepted",
                passed=1, total=1, score=score,
            )
        self.client.force_authenticate(self.top)

    def test_top_reg_sees_finalist_with_meet(self):
        r = self.client.get("/api/contests/final-cup/")
        self.assertEqual(r.status_code, 200)
        f = r.json()["finalist"]
        self.assertIsNotNone(f)
        self.assertEqual(f["rank"], 1)
        self.assertEqual(f["meet_url"], "https://meet.google.com/abc-defg-hij")

    def test_second_place_also_finalist(self):
        # rank 2 is still inside the top 5
        self.client.force_authenticate(self.mid)
        r = self.client.get("/api/contests/final-cup/")
        self.assertEqual(r.json()["finalist"]["rank"], 2)

    def test_no_finalist_while_running(self):
        Contest.objects.filter(slug="final-cup").update(ends_at=timezone.now() + timedelta(hours=1))
        r = self.client.get("/api/contests/final-cup/")
        self.assertIsNone(r.json()["finalist"])
