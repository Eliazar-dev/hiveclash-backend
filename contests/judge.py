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

# Judge0 status ids: 3 Accepted (ran fine), 5 Time Limit Exceeded, 6 Compilation Error, 7-12 runtime errors, 13/14 internal.
TLE, COMPILE_ERROR = 5, 6


def _dev_judge(source_code, language_id, stdin, cpu_time_limit):
    """DEBUG-only fallback when no Judge0 server is configured.

    Executes Python submissions in a subprocess so local development and demos
    behave like a real judge. NEVER enabled in production: there is no sandbox,
    no memory limit and no isolation beyond a timeout. Only Python is supported.
    """
    if not settings.DEBUG or language_id != PYTHON_LANGUAGE_ID:
        return {"status_id": 13, "stdout": "", "stderr": "", "compile_output": "", "message": "No Judge0 server configured (dev judge only runs Python).", "time": None, "memory": None}
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "main.py"
        path.write_text(source_code, encoding="utf-8")
        try:
            proc = subprocess.run(
                [sys.executable, str(path)],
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


def run_code(source_code, language_id, stdin, cpu_time_limit=2.0, memory_limit_kb=256000):
    """Run one program on one input. Returns a dict: status_id, stdout, stderr, compile_output, time, memory."""
    if not settings.JUDGE0_URL:
        return _dev_judge(source_code, language_id, stdin, cpu_time_limit)
    headers = {"Content-Type": "application/json"}
    if settings.JUDGE0_AUTH_TOKEN:
        headers["X-Auth-Token"] = settings.JUDGE0_AUTH_TOKEN
    body = {
        "source_code": source_code,
        "language_id": language_id,
        "stdin": stdin,
        "cpu_time_limit": cpu_time_limit,
        "memory_limit": memory_limit_kb,
    }
    try:
        r = requests.post(
            f"{settings.JUDGE0_URL}/submissions",
            params={"base64_encoded": "false", "wait": "true"},
            json=body,
            headers=headers,
            timeout=30,
        )
        r.raise_for_status()
        data = r.json()
    except Exception as exc:  # network, auth, 4xx/5xx
        log.exception("Judge0 call failed")
        return {"status_id": 13, "stdout": "", "stderr": "", "compile_output": "", "message": str(exc), "time": None, "memory": None}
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


def judge_tests(source_code, language_id, tests, cpu_time_limit, memory_limit_kb):
    """Run all tests. Returns (verdict, passed, results). Stops early on a compile error."""
    results, passed = [], 0
    verdict_flags = set()
    for t in tests:
        out = run_code(source_code, language_id, t.input_data, cpu_time_limit, memory_limit_kb)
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
