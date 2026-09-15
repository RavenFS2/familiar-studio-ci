"""External functional checks; public scenarios, not blind or visual evaluation."""

import json
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from qa.productivity.processes import Candidate


def _money(candidate, check):
    examples = [
        ({"prices": ["0.10", "0.20"]}, "0.30"),
        ({"prices": ["1.005"]}, "1.01"),
        ({"prices": ["0.05"], "discount_percent": "10"}, "0.05"),
        ({"prices": []}, "0.00"),
    ]
    for index, (payload, expected) in enumerate(examples):
        code, result = candidate.json_call("money.py", payload=payload)
        check(code == 0 and result == {"total": expected}, f"decimal_case_{index}")
    for index, payload in enumerate(
        [
            {"prices": ["-1"]},
            {"prices": ["NaN"]},
            {"prices": ["Infinity"]},
            {"prices": ["1"], "discount_percent": "101"},
            {"prices": ["1"], "discount_percent": "-1"},
            {"prices": ["1"], "discount_percent": "NaN"},
        ]
    ):
        code, result = candidate.json_call("money.py", payload=payload)
        check(
            code == 2 and isinstance(result, dict) and "error" in result, f"invalid_money_{index}"
        )


def _import(candidate, check):
    csv = candidate.scratch / "customers.csv"
    store = candidate.scratch / "customers.json"
    csv.write_text(
        'id,name,email\na,"Марія, Київ",m@example.test\nb,Bob,b@example.test\n', encoding="utf-8"
    )
    code, result = candidate.json_call("importer.py", (csv, store))
    check(code == 0 and result == {"created": 2, "updated": 0, "unchanged": 0}, "initial_import")
    check(
        json.loads(store.read_text(encoding="utf-8"))["a"]["name"] == "Марія, Київ", "unicode_csv"
    )
    code, result = candidate.json_call("importer.py", (csv, store))
    check(
        code == 0 and result == {"created": 0, "updated": 0, "unchanged": 2}, "idempotent_repeat"
    )
    csv.write_text("id,name,email\nb,Robert,b@example.test\n", encoding="utf-8")
    code, result = candidate.json_call("importer.py", (csv, store))
    records = json.loads(store.read_text(encoding="utf-8"))
    check(
        code == 0
        and result == {"created": 0, "updated": 1, "unchanged": 0}
        and len(records) == 2
        and records["b"]["name"] == "Robert",
        "upsert_preserves_others",
    )
    before = store.read_bytes()
    for name, contents in [
        ("atomic_invalid_batch", "id,name,email\nc,Valid,c@example.test\nd,Invalid,broken\n"),
        ("duplicate_id", "id,name,email\na,First,a@example.test\na,Second,s@example.test\n"),
    ]:
        csv.write_text(contents, encoding="utf-8")
        code, result = candidate.json_call("importer.py", (csv, store))
        check(code == 2 and "error" in result and store.read_bytes() == before, name)
    store.write_text("[]", encoding="utf-8")
    csv.write_text("id,name,email\na,A,a@example.test\n", encoding="utf-8")
    code, result = candidate.json_call("importer.py", (csv, store))
    check(code == 2 and "error" in result and store.read_text() == "[]", "invalid_store")


def _web(candidate, check):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(path, method="GET", payload=None):
        data = (
            payload
            if isinstance(payload, bytes)
            else (json.dumps(payload).encode("utf-8") if payload is not None else None)
        )
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            response = opener.open(req, timeout=min(2, candidate.remaining()))
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read(65537)
            if len(raw) > 65536:
                raise ValueError("HTTP response exceeds contract limit")
            html = "text/html" in response.headers.get("Content-Type", "")
            return response.status, raw.decode("utf-8") if html else json.loads(raw)

    def ready(process):
        while process.poll() is None:
            candidate.remaining()
            try:
                if request("/api/tasks")[0] == 200:
                    return
            except (OSError, urllib.error.URLError):
                pass
            time.sleep(min(0.05, candidate.remaining()))
        raise ValueError("Candidate server exited before readiness")

    args = ("--port", port, "--data", candidate.scratch / "board.json")
    with candidate.launch("app.py", args) as (process, _):
        ready(process)
        code, page = request("/")
        check(code == 200 and isinstance(page, str) and "<input" in page.lower(), "html_delivery")
        code, first = request("/api/tasks", "POST", {"title": "Перша задача"})
        check(
            code == 201
            and isinstance(first["id"], str)
            and first["title"] == "Перша задача"
            and first["done"] is False,
            "create_task",
        )
        code, second = request("/api/tasks", "POST", {"title": "Second"})
        check(code == 201 and second["id"] != first["id"], "unique_ids")
        code, updated = request(f"/api/tasks/{first['id']}", "PATCH", {"done": True})
        check(code == 200 and updated["done"] is True, "complete_task")
        check(request("/api/tasks", "POST", {"title": " "})[0] == 400, "reject_blank_title")
        check(
            request(f"/api/tasks/{first['id']}", "PATCH", {"done": "yes"})[0] == 400,
            "reject_invalid_done",
        )
        check(request("/api/tasks/missing", "PATCH", {"done": True})[0] == 404, "missing_task")
        check(request("/api/tasks", "POST", b"{")[0] == 400, "reject_malformed_json")
    with candidate.launch("app.py", args) as (process, _):
        ready(process)
        code, tasks = request("/api/tasks")
        check(code == 200 and len(tasks) == 2 and updated in tasks, "restart_persistence")


def evaluate(case: str, workspace: Path, scratch: Path, timeout_s: float) -> dict:
    checks = []

    def check(passed, name):
        checks.append({"name": name, "passed": bool(passed)})
        if not passed:
            raise AssertionError(name)

    try:
        candidate = Candidate(workspace, scratch, timeout_s)
        {"money": _money, "import": _import, "web": _web}[case](candidate, check)
    except (TimeoutError, subprocess.TimeoutExpired):
        return {"passed": False, "checks": checks, "failure": "timeout"}
    except (AssertionError, OSError, ValueError, KeyError, TypeError) as error:
        return {"passed": False, "checks": checks, "failure": type(error).__name__}
    return {"passed": True, "checks": checks, "failure": None}
