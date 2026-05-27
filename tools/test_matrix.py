import json
import os
import time
import urllib.error
import urllib.request
import base64
from datetime import datetime
from pathlib import Path


LOCAL_API = os.environ.get("IMAGE2_LOCAL_API", "http://127.0.0.1:8097/api/generate")
BASE_URL = os.environ.get("SUBROUTER_BASE_URL", "https://subrouter.ai")
MODEL = os.environ.get("SUBROUTER_IMAGE_MODEL", "gpt-image-2")
OUT_DIR = Path(os.environ.get("IMAGE2_MATRIX_OUT_DIR", r"D:\AIONUI\output\image2-workflow-tests"))
REPORT_PATH = OUT_DIR / "matrix-high-quality-report.json"
RATIO_FILTER = {
    item.strip()
    for item in os.environ.get("SUBROUTER_TEST_RATIOS", "").split(",")
    if item.strip()
}
RES_FILTER = {
    item.strip().lower()
    for item in os.environ.get("SUBROUTER_TEST_RESOLUTIONS", "").split(",")
    if item.strip()
}

SIZE_MAP = {
    ("1:1", "1k"): "1024x1024", ("1:1", "2k"): "2048x2048", ("1:1", "4k"): "2880x2880",
    ("3:2", "1k"): "1248x832", ("3:2", "2k"): "2496x1664", ("3:2", "4k"): "3504x2336",
    ("2:3", "1k"): "832x1248", ("2:3", "2k"): "1664x2496", ("2:3", "4k"): "2336x3504",
    ("4:3", "1k"): "1152x864", ("4:3", "2k"): "2304x1728", ("4:3", "4k"): "3264x2448",
    ("3:4", "1k"): "864x1152", ("3:4", "2k"): "1728x2304", ("3:4", "4k"): "2448x3264",
    ("16:9", "1k"): "1280x720", ("16:9", "2k"): "2560x1440", ("16:9", "4k"): "3840x2160",
    ("9:16", "1k"): "720x1280", ("9:16", "2k"): "1440x2560", ("9:16", "4k"): "2160x3840",
    ("21:9", "1k"): "1456x624", ("21:9", "2k"): "3024x1296", ("21:9", "4k"): "3696x1584",
    ("9:21", "1k"): "624x1456", ("9:21", "2k"): "1296x3024", ("9:21", "4k"): "1584x3696",
}


def post_json(url, payload, timeout=180):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(raw)
        except Exception:
            detail = raw
        return exc.code, {"ok": False, "error": detail}


def read_png_size(path):
    with path.open("rb") as f:
        sig = f.read(24)
    if sig[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return [int.from_bytes(sig[16:20], "big"), int.from_bytes(sig[20:24], "big")]


def download_image(url, path, timeout=180):
    req = urllib.request.Request(url, headers={"User-Agent": "Image2WorkflowMatrix/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        path.write_bytes(resp.read())


def main():
    api_key = os.environ.get("SUBROUTER_TEST_API_KEY") or os.environ.get("SUBROUTER_API_KEY")
    if not api_key:
        raise SystemExit("Missing SUBROUTER_TEST_API_KEY or SUBROUTER_API_KEY")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    report = {
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "base_url": BASE_URL,
        "model": MODEL,
        "quality": "high",
        "results": [],
    }

    ordered = []
    for res in ("1k", "2k", "4k"):
        if RES_FILTER and res not in RES_FILTER:
            continue
        for ratio in ("1:1", "3:2", "2:3", "4:3", "3:4", "16:9", "9:16", "21:9", "9:21"):
            if RATIO_FILTER and ratio not in RATIO_FILTER:
                continue
            ordered.append((ratio, res, SIZE_MAP[(ratio, res)]))

    if not ordered:
        raise SystemExit("No matrix cases selected. Check SUBROUTER_TEST_RATIOS / SUBROUTER_TEST_RESOLUTIONS.")

    for index, (ratio, res, size) in enumerate(ordered, start=1):
        label = f"{ratio}_{res}".replace(":", "x")
        prompt = f"接口测试图，白底极简海报，中央只有清晰中文文字：测试 {ratio} {res}。"
        payload = {
            "base_url": BASE_URL,
            "api_key": api_key,
            "prompt": prompt,
            "model": MODEL,
            "mode": "text",
            "async": True,
            "size": size,
            "resolution": res,
            "quality": "high",
            "output_format": "png",
            "response_format": "url",
            "n": 1,
            "auto_subrouter_model": False,
            "images": [],
        }
        row = {
            "index": index,
            "ratio": ratio,
            "resolution": res,
            "requested_size": size,
            "ok": False,
            "elapsed_seconds": None,
            "actual_size": None,
            "endpoint": None,
            "error": None,
        }
        print(f"[{index:02d}/{len(ordered)}] {ratio} {res} {size} high", flush=True)
        start = time.time()
        try:
            status, data = post_json(LOCAL_API, payload, timeout=190)
            row["elapsed_seconds"] = round(time.time() - start, 1)
            row["http_status"] = status
            if not data.get("ok"):
                row["error"] = data.get("error") or data
            else:
                req = data.get("request") or {}
                row["endpoint"] = req.get("endpoint")
                result = data.get("result") or {}
                item = (result.get("data") or [{}])[0]
                if item.get("url"):
                    image_path = OUT_DIR / f"{index:02d}_{label}_{size}.png"
                    download_image(item["url"], image_path)
                    row["file"] = str(image_path)
                    row["actual_size"] = read_png_size(image_path)
                    row["ok"] = row["actual_size"] == [int(x) for x in size.split("x")]
                    if not row["ok"]:
                        row["error"] = f"actual size {row['actual_size']} != requested {size}"
                elif item.get("b64_json"):
                    image_path = OUT_DIR / f"{index:02d}_{label}_{size}.png"
                    b64 = item["b64_json"]
                    if "," in b64:
                        b64 = b64.split(",", 1)[1]
                    image_path.write_bytes(base64.b64decode(b64))
                    row["file"] = str(image_path)
                    row["actual_size"] = read_png_size(image_path)
                    row["ok"] = row["actual_size"] == [int(x) for x in size.split("x")]
                    if not row["ok"]:
                        row["error"] = f"actual size {row['actual_size']} != requested {size}"
                else:
                    row["error"] = "no image url returned"
        except Exception as exc:
            row["elapsed_seconds"] = round(time.time() - start, 1)
            row["error"] = str(exc)
        report["results"].append(row)
        REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(("  OK " if row["ok"] else "  FAIL ") + json.dumps({k: row[k] for k in ("elapsed_seconds", "actual_size", "error")}, ensure_ascii=False), flush=True)

    report["finished_at"] = datetime.now().isoformat(timespec="seconds")
    report["summary"] = {
        "total": len(report["results"]),
        "ok": sum(1 for x in report["results"] if x["ok"]),
        "failed": sum(1 for x in report["results"] if not x["ok"]),
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
