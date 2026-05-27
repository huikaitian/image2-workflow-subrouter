import base64
import io
import json
import mimetypes
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path


BASE_URL = os.environ.get("SUBROUTER_BASE_URL", "https://subrouter.ai").rstrip("/")
MODEL = os.environ.get("SUBROUTER_IMAGE_MODEL", "gpt-image-2")
API_KEY = os.environ.get("SUBROUTER_API_KEY", "")
IMAGE_PATH = Path(
    os.environ.get(
        "SUBROUTER_EDIT_IMAGE",
        r"D:\AIONUI\output\image2-workflow\image2_2026-05-22T04-39-18_1.png",
    )
)
OUT_DIR = Path(r"D:\AIONUI\output\image2-workflow-tests")
REPORT_PATH = OUT_DIR / "edits-profiles-report.json"
POLL_SECONDS = int(os.environ.get("SUBROUTER_EDIT_POLL_SECONDS", "6"))
POLL_MAX = int(os.environ.get("SUBROUTER_EDIT_POLL_MAX", "30"))
PROFILE_FILTER = {
    item.strip()
    for item in os.environ.get("SUBROUTER_EDIT_PROFILES", "").split(",")
    if item.strip()
}


PROFILES = [
    {
        "name": "edits_async_high_auto_url",
        "path": "/v1/images/edits?async=true",
        "fields": {
            "model": MODEL,
            "prompt": "保留主体构图，优化清晰度与质感，中文文字保持自然排版。",
            "size": "auto",
            "quality": "high",
            "n": "1",
            "response_format": "url",
            "output_format": "png",
        },
        "poll": True,
    },
    {
        "name": "edits_sync_medium_auto_url",
        "path": "/v1/images/edits",
        "fields": {
            "model": MODEL,
            "prompt": "保留主体构图，优化清晰度与质感，中文文字保持自然排版。",
            "size": "auto",
            "quality": "medium",
            "n": "1",
            "response_format": "url",
            "output_format": "png",
        },
        "poll": False,
    },
    {
        "name": "edits_sync_medium_auto_b64",
        "path": "/v1/images/edits",
        "fields": {
            "model": MODEL,
            "prompt": "保留主体构图，优化清晰度与质感，中文文字保持自然排版。",
            "size": "auto",
            "quality": "medium",
            "n": "1",
            "response_format": "b64_json",
            "output_format": "png",
        },
        "poll": False,
    },
    {
        "name": "edits_sync_medium_no_size_b64",
        "path": "/v1/images/edits",
        "fields": {
            "model": MODEL,
            "prompt": "保留主体构图，优化清晰度与质感，中文文字保持自然排版。",
            "quality": "medium",
            "n": "1",
            "response_format": "b64_json",
            "output_format": "png",
        },
        "poll": False,
    },
]


def ssl_context():
    ctx = ssl.create_default_context()
    if os.environ.get("IMAGE2_INSECURE_SSL", "0") == "1":
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def build_multipart(fields, image_path):
    boundary = f"----image2probe{int(time.time() * 1000)}"
    chunks = []

    def add_line(value=b""):
        if isinstance(value, str):
            value = value.encode("utf-8")
        chunks.append(value + b"\r\n")

    for name, value in fields.items():
        if value is None or value == "":
            continue
        add_line(f"--{boundary}")
        add_line(f'Content-Disposition: form-data; name="{name}"')
        add_line()
        add_line(str(value))

    content_type = mimetypes.guess_type(str(image_path))[0] or "image/png"
    add_line(f"--{boundary}")
    add_line(f'Content-Disposition: form-data; name="image"; filename="{image_path.name}"')
    add_line(f"Content-Type: {content_type}")
    add_line()
    chunks.append(image_path.read_bytes() + b"\r\n")

    add_line(f"--{boundary}--")
    body = b"".join(chunks)
    headers = {
        "Accept": "application/json",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(body)),
    }
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    return body, headers


def request_multipart(url, fields, image_path, timeout=190):
    body, headers = build_multipart(fields, image_path)
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context()) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(raw)
        except Exception:
            detail = raw
        return exc.code, {"ok": False, "error": detail}


def request_json(url, timeout=190):
    headers = {"Accept": "application/json"}
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context()) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(raw)
        except Exception:
            detail = raw
        return exc.code, {"ok": False, "error": detail}


def normalize_items(payload):
    if not isinstance(payload, dict):
        return []
    if isinstance(payload.get("data"), list):
        return payload["data"]
    inner = payload.get("data")
    if isinstance(inner, dict) and isinstance(inner.get("data"), list):
        return inner["data"]
    return []


def poll_task(task_id):
    task_url = f"{BASE_URL}/v1/images/tasks/{urllib.parse.quote(task_id)}"
    history = []
    for index in range(1, POLL_MAX + 1):
        time.sleep(POLL_SECONDS)
        status, payload = request_json(task_url, timeout=190)
        history.append(
            {
                "poll": index,
                "http_status": status,
                "payload": payload,
            }
        )
        inner = payload.get("data") if isinstance(payload, dict) else {}
        if not isinstance(inner, dict):
            inner = payload if isinstance(payload, dict) else {}
        state = str(inner.get("status") or inner.get("state") or "").lower()
        if state in {"success", "succeeded", "completed", "done"}:
            items = normalize_items(inner)
            if not items and isinstance(inner.get("data"), dict):
                items = normalize_items(inner["data"])
            return {"ok": True, "history": history, "final": payload, "items": items}
        if state in {"failed", "failure", "error", "cancelled"}:
            return {"ok": False, "history": history, "final": payload, "error": inner.get("error") or inner.get("fail_reason") or state}
    return {"ok": False, "history": history, "error": "poll_timeout"}


def read_size_from_result(item):
    try:
        if item.get("b64_json"):
            b64 = item["b64_json"]
            if "," in b64:
                b64 = b64.split(",", 1)[1]
            data = base64.b64decode(b64)
            if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
                return [int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")]
    except Exception:
        return None
    return None


def main():
    if not API_KEY:
        raise SystemExit("Missing SUBROUTER_API_KEY")
    if not IMAGE_PATH.is_file():
        raise SystemExit(f"Missing image: {IMAGE_PATH}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    report = {
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "base_url": BASE_URL,
        "model": MODEL,
        "image": str(IMAGE_PATH),
        "results": [],
    }

    selected_profiles = [p for p in PROFILES if not PROFILE_FILTER or p["name"] in PROFILE_FILTER]
    if not selected_profiles:
        raise SystemExit(f"No probe profiles matched: {sorted(PROFILE_FILTER)}")

    for profile in selected_profiles:
        url = BASE_URL + profile["path"]
        row = {
            "name": profile["name"],
            "url": url,
            "fields": profile["fields"],
            "ok": False,
            "submit_status": None,
            "elapsed_seconds": None,
            "task_id": None,
            "result_count": 0,
            "result_size": None,
            "error": None,
        }
        print(f"== {profile['name']} ==", flush=True)
        start = time.time()
        try:
            status, payload = request_multipart(url, profile["fields"], IMAGE_PATH)
            row["submit_status"] = status
            row["elapsed_seconds"] = round(time.time() - start, 1)
            row["submit_payload"] = payload
            if not isinstance(payload, dict):
                row["error"] = f"unexpected payload type: {type(payload).__name__}"
            elif not (200 <= status < 300):
                row["error"] = payload.get("error") or payload
            else:
                task_id = payload.get("task_id") or payload.get("id") or payload.get("data")
                if isinstance(task_id, str) and profile["poll"]:
                    row["task_id"] = task_id
                    polled = poll_task(task_id)
                    row["poll"] = polled.get("history")
                    row["poll_error"] = polled.get("error")
                    final_payload = polled.get("final") or {}
                    row["final_payload"] = final_payload
                    items = polled.get("items") or []
                    row["result_count"] = len(items)
                    if items:
                        row["result_size"] = read_size_from_result(items[0])
                        row["ok"] = True
                    else:
                        row["error"] = polled.get("error") or "no result items after polling"
                else:
                    items = normalize_items(payload)
                    row["result_count"] = len(items)
                    if items:
                        row["result_size"] = read_size_from_result(items[0])
                        row["ok"] = True
                    else:
                        row["error"] = "no result items in submit response"
        except Exception as exc:
            row["elapsed_seconds"] = round(time.time() - start, 1)
            row["error"] = str(exc)

        report["results"].append(row)
        REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            json.dumps(
                {
                    "submit_status": row["submit_status"],
                    "elapsed_seconds": row["elapsed_seconds"],
                    "task_id": row["task_id"],
                    "result_count": row["result_count"],
                    "result_size": row["result_size"],
                    "ok": row["ok"],
                    "error": row["error"],
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

    report["finished_at"] = datetime.now().isoformat(timespec="seconds")
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Report: {REPORT_PATH}", flush=True)


if __name__ == "__main__":
    main()
