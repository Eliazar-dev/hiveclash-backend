"""Talks to a Judge0 server. In dev (no JUDGE0_URL) a tiny fake judge is used so the API still works."""
import logging
import subprocess
import sys
import tempfile
from pathlib import Path

import requests
from django.conf import settings

log = logging.getLogger(__name__)

PYTHON_LANGUAGE_ID = 71
JAVASCRIPT_LANGUAGE_ID = 63

# Judge0 language ids that need more than the default 256 MB to start up.
# OpenJDK reserves a large heap; Node's V8 reserves virtual address space.
MIN_MEMORY_KB = {62: 1572864, 63: 524288}  # Java, JavaScript


def _min_memory_kb(language_id, memory_limit_kb):
    return max(memory_limit_kb, MIN_MEMORY_KB.get(language_id, 0))

# Judge0 status ids: 3 Accepted (ran fine), 5 Time Limit Exceeded, 6 Compilation Error, 7-12 runtime errors, 13/14 internal.
TLE, COMPILE_ERROR = 5, 6


def _dev_judge(source_code, language_id, stdin, cpu_time_limit):
    """DEBUG-only fallback when no Judge0 server is configured.

    Executes submissions in a subprocess so local development and demos behave
    like a real judge. NEVER enabled in production: there is no sandbox, no
    memory limit and no isolation beyond a timeout. Python and JavaScript only.
    """
    runners = {PYTHON_LANGUAGE_ID: ("main.py", [sys.executable]), JAVASCRIPT_LANGUAGE_ID: ("main.js", ["node"])}
    runner = runners.get(language_id)
    if not settings.DEBUG or runner is None:
        return {"status_id": 13, "stdout": "", "stderr": "", "compile_output": "", "message": "No Judge0 server configured (dev judge only runs Python and JavaScript).", "time": None, "memory": None}
    filename, cmd = runner
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / filename
        path.write_text(source_code, encoding="utf-8")
        try:
            proc = subprocess.run(
                [*cmd, str(path)],
                input=stdin,
                capture_output=True,
                text=True,
                timeout=max(1, int(cpu_time_limit)),
                cwd=td,
            )
        except subprocess.TimeoutExpired:
            return {"status_id": TLE, "stdout": "", "stderr": "", "compile_output": "", "message": "Time limit exceeded", "time": None, "memory": None}
    stderr = proc.stderr or ""
    if proc.returncode != 0:
        sid = COMPILE_ERROR if "SyntaxError" in stderr or "IndentationError" in stderr else 7
        return {"status_id": sid, "stdout": proc.stdout or "", "stderr": stderr, "compile_output": "", "message": "", "time": None, "memory": None}
    return {"status_id": 3, "stdout": proc.stdout or "", "stderr": "", "compile_output": "", "message": "", "time": None, "memory": None}


def normalize(text):
    """Compare outputs ignoring trailing spaces on each line and trailing blank lines."""
    lines = [ln.rstrip() for ln in (text or "").replace("\r\n", "\n").split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def _judge0_headers():
    headers = {"Content-Type": "application/json"}
    if settings.JUDGE0_AUTH_TOKEN:
        headers["X-Auth-Token"] = settings.JUDGE0_AUTH_TOKEN
    return headers


def _submission_body(source_code, language_id, stdin, cpu_time_limit, memory_limit_kb):
    return {
        "source_code": source_code,
        "language_id": language_id,
        "stdin": stdin,
        "cpu_time_limit": cpu_time_limit,
        "memory_limit": _min_memory_kb(language_id, memory_limit_kb),
    }


def _parse_submission(data):
    status = data.get("status") or {}
    return {
        "status_id": status.get("id", 13),
        "stdout": data.get("stdout") or "",
        "stderr": data.get("stderr") or "",
        "compile_output": data.get("compile_output") or "",
        "message": data.get("message") or status.get("description", ""),
        "time": data.get("time"),
        "memory": data.get("memory"),
    }


def _judge_error_out(exc):
    log.exception("Judge0 call failed")
    return {"status_id": 13, "stdout": "", "stderr": "", "compile_output": "", "message": str(exc), "time": None, "memory": None}


def run_code(source_code, language_id, stdin, cpu_time_limit=2.0, memory_limit_kb=256000):
    """Run one program on one input. Returns a dict: status_id, stdout, stderr, compile_output, time, memory."""
    if not settings.JUDGE0_URL:
        return _dev_judge(source_code, language_id, stdin, cpu_time_limit)
    try:
        r = requests.post(
            f"{settings.JUDGE0_URL}/submissions",
            params={"base64_encoded": "false", "wait": "true"},
            json=_submission_body(source_code, language_id, stdin, cpu_time_limit, memory_limit_kb),
            headers=_judge0_headers(),
            timeout=30,
        )
        r.raise_for_status()
        return _parse_submission(r.json())
    except requests.Timeout:
        return {"status_id": 13, "stdout": "", "stderr": "", "compile_output": "", "message": "Judge timed out — the judge may be busy, please retry.", "time": None, "memory": None}
    except Exception as exc:  # network, auth, 4xx/5xx
        return _judge_error_out(exc)


def run_batch(source_code, language_id, stdins, cpu_time_limit, memory_limit_kb):
    """Run many inputs in ONE Judge0 batch call (wait=true). Returns a list of output dicts, or None on failure."""
    body = {
        "submissions": [
            _submission_body(source_code, language_id, stdin, cpu_time_limit, memory_limit_kb)
            for stdin in stdins
        ]
    }
    try:
        r = requests.post(
            f"{settings.JUDGE0_URL}/submissions/batch",
            params={"base64_encoded": "false", "wait": "true"},
            json=body,
            headers=_judge0_headers(),
            timeout=30 + 10 * len(stdins),
        )
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, list) or len(data) != len(stdins):
            raise ValueError("unexpected batch response")
        return [_parse_submission(d) for d in data]
    except requests.Timeout:
        return [{"status_id": 13, "stdout": "", "stderr": "", "compile_output": "", "message": "Judge timed out — the judge may be busy, please retry.", "time": None, "memory": None} for _ in stdins]
    except Exception as exc:
        _judge_error_out(exc)
        return None


def _run_all(source_code, language_id, tests, cpu_time_limit, memory_limit_kb):
    """Outputs for every test, in order. Uses the Judge0 batch endpoint when configured."""
    if settings.JUDGE0_URL and tests:
        outs = run_batch(source_code, language_id, [t.input_data for t in tests], cpu_time_limit, memory_limit_kb)
        if outs is not None:
            return outs
        # fall through to per-test calls if the batch endpoint failed
    return [run_code(source_code, language_id, t.input_data, cpu_time_limit, memory_limit_kb) for t in tests]


def judge_tests(source_code, language_id, tests, cpu_time_limit, memory_limit_kb):
    """Run all tests. Returns (verdict, passed, results). Stops early on a compile error."""
    results, passed = [], 0
    verdict_flags = set()
    for t, out in zip(tests, _run_all(source_code, language_id, tests, cpu_time_limit, memory_limit_kb)):
        sid = out["status_id"]
        if sid == COMPILE_ERROR:
            return "compile_error", 0, [{"ok": False, "error": "compile_error", "detail": (out["compile_output"] or "")[:1500]}]
        if sid == 3:
            ok = normalize(out["stdout"]) == normalize(t.expected_output)
            if ok:
                passed += 1
            else:
                verdict_flags.add("wrong_answer")
            item = {"ok": ok, "time": out["time"], "memory": out["memory"]}
            if t.is_sample:
                item.update({"input": t.input_data, "expected": t.expected_output, "got": out["stdout"][:2000]})
        elif sid == TLE:
            verdict_flags.add("time_limit")
            item = {"ok": False, "error": "time_limit"}
        elif 7 <= sid <= 12:
            verdict_flags.add("runtime_error")
            item = {"ok": False, "error": "runtime_error"}
            if t.is_sample:
                item["detail"] = (out["stderr"] or out["message"] or "")[:1500]
        else:
            verdict_flags.add("judge_error")
            item = {"ok": False, "error": "judge_error", "detail": (out.get("message") or "")[:300]}
        results.append(item)
    total = len(tests)
    if total and passed == total:
        verdict = "accepted"
    elif "judge_error" in verdict_flags:
        verdict = "judge_error"
    elif passed > 0:
        verdict = "partial"
    elif "time_limit" in verdict_flags:
        verdict = "time_limit"
    elif "runtime_error" in verdict_flags:
        verdict = "runtime_error"
    else:
        verdict = "wrong_answer"
    return verdict, passed, results
