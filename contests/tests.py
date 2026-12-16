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
from .models import Contest, Hint, Problem, Registration, TestCase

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
