import base64
import io
import json
import mimetypes
import os
import subprocess
import ssl
import struct
import sys
import time
import socket
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


ROOT = Path(__file__).resolve().parent
FILE_ENV = {}
for env_path in (ROOT / ".env.local", ROOT / ".env"):
    if not env_path.is_file():
        continue
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        FILE_ENV[key] = value
        os.environ[key] = value

STATIC_DIR = ROOT / "static"
WORKSPACE = ROOT.parent


def setting(name, default=""):
    if name in FILE_ENV:
        return FILE_ENV[name]
    return os.environ.get(name, default)


DEFAULT_BASE_URL = setting("SUBROUTER_BASE_URL", "https://subrouter.ai")
DEFAULT_IMAGE_MODEL = setting("SUBROUTER_IMAGE_MODEL", "gpt-image-2")
DEFAULT_API_KEY = setting("SUBROUTER_API_KEY", "")
SAVE_DIR_SETTING = setting("IMAGE2_OUTPUT_DIR", "")
if SAVE_DIR_SETTING:
    _save_dir = Path(SAVE_DIR_SETTING)
    DEFAULT_SAVE_DIR = _save_dir if _save_dir.is_absolute() else (WORKSPACE / _save_dir).resolve()
else:
    DEFAULT_SAVE_DIR = WORKSPACE / "output" / "image2-workflow"
PORT = int(setting("IMAGE2_WORKFLOW_PORT", "8097"))
SUBROUTER_IMAGE_MODELS = {
    "1k": "gpt-image-2",
    "2k": "gpt-image-2",
    "4k": "gpt-image-2",
}
IMAGE2_MAX_EDGE = 3840
IMAGE2_MIN_PIXELS = 655_360
IMAGE2_MAX_PIXELS = 8_294_400
EDIT_REFERENCE_MAX_EDGE = 1536
EDIT_REFERENCE_MAX_BYTES = 2_500_000


class GatewayRequestError(RuntimeError):
    def __init__(self, url, status, detail):
        self.url = url
        self.status = status
        self.detail = detail
        super().__init__(f"HTTP {status} at {safe_url_for_log(url)}: {detail}")


def json_response(handler, status, payload):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(data)


def read_body(handler):
    length = int(handler.headers.get("Content-Length", "0") or "0")
    if length <= 0:
        return {}
    raw = handler.rfile.read(length)
    ctype = handler.headers.get("Content-Type", "")
    if "application/json" in ctype:
        return json.loads(raw.decode("utf-8"))
    return raw


def ssl_context():
    ctx = ssl.create_default_context()
    if setting("IMAGE2_INSECURE_SSL", "0") == "1":
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def normalize_base_url(base_url):
    base_url = (base_url or "").strip()
    for sep in ("，", ",", " "):
        if sep in base_url:
            base_url = base_url.split(sep, 1)[0].strip()
    base_url = base_url.rstrip("/")
    if not base_url:
        raise ValueError("Base URL is required")
    if not base_url.startswith(("http://", "https://")):
        raise ValueError("Base URL must start with http:// or https://")
    return base_url


def normalize_gateway_base_url(base_url):
    base_url = normalize_base_url(base_url)
    parsed = urllib.parse.urlparse(base_url)
    if "/v1" in parsed.path:
        prefix = parsed.path.split("/v1", 1)[0]
        return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, f"{prefix}/v1", "", "", "")).rstrip("/")
    return base_url


def add_v1_path(base_url, path):
    base_url = normalize_gateway_base_url(base_url)
    if base_url.endswith("/v1") and path.startswith("/v1/"):
        return base_url + path[3:]
    return base_url + path


def safe_url_for_log(url):
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    safe_qs = [(k, "***" if "key" in k.lower() or "token" in k.lower() else v) for k, v in qs]
    return urllib.parse.urlunparse((
        parsed.scheme,
        parsed.netloc,
        parsed.path,
        "",
        urllib.parse.urlencode(safe_qs),
        "",
    ))


def request_summary(url, base_url="", payload=None):
    payload = payload or {}
    return {
        "endpoint": safe_url_for_log(url),
        "base_url": base_url,
        "model": payload.get("model"),
        "size": payload.get("size"),
        "quality": payload.get("quality"),
        "response_format": payload.get("response_format"),
        "output_format": payload.get("output_format"),
    }


def server_base_url():
    try:
        return normalize_gateway_base_url(setting("SUBROUTER_BASE_URL", DEFAULT_BASE_URL))
    except Exception:
        return (setting("SUBROUTER_BASE_URL", DEFAULT_BASE_URL) or "").strip().rstrip("/")


def server_api_key():
    return (setting("SUBROUTER_API_KEY", DEFAULT_API_KEY) or "").strip()


def require_api_key(api_key):
    api_key = (api_key or server_api_key()).strip()
    if not api_key:
        raise ValueError("API Key is required. Fill it in the page, or set SUBROUTER_API_KEY in .env.local.")
    return api_key


def public_config_payload():
    return {
        "base_url": server_base_url() or "https://subrouter.ai",
        "default_model": setting("SUBROUTER_IMAGE_MODEL", DEFAULT_IMAGE_MODEL) or "gpt-image-2",
        "has_api_key": bool(server_api_key()),
        "save_dir": str(DEFAULT_SAVE_DIR),
        "port": PORT,
    }


def should_force_async(payload):
    size = payload.get("size")
    quality = str(payload.get("quality") or "").lower()
    return quality == "high" or is_4k_size(size)


def gateway_hint(base_url, exc):
    if not isinstance(exc, GatewayRequestError):
        return ""
    parsed = urllib.parse.urlparse(base_url or exc.url)
    host = parsed.netloc.lower()
    detail_text = json.dumps(exc.detail, ensure_ascii=False) if isinstance(exc.detail, (dict, list)) else str(exc.detail)
    if exc.status == 404 and host.endswith("subrouter.ai"):
        if "Application not found" in detail_text or detail_text in {"", "None"}:
            return "SubRouter 当前对这个 Base URL 返回 404 Application not found，说明请求没有落到可用的 API 应用。请在 SubRouter 后台确认最新 API Base URL，并确认这个令牌已切到支持 GPT Image2 的分组。"
    if exc.status in {401, 403}:
        return "中转站拒绝了这个令牌。请确认 API Key 没有填错，并且令牌分组有 Image2 权限。"
    return ""


def request_json(url, method="GET", api_key="", payload=None, timeout=900):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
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
        raise GatewayRequestError(url, exc.code, detail) from exc


def request_multipart(url, fields, files, api_key="", timeout=900):
    boundary = f"----image2workflow{int(time.time() * 1000)}"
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

    for item in files:
        name = item.get("field", "image")
        filename = item.get("filename") or "image.png"
        content_type = item.get("content_type") or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        data = base64.b64decode(item["b64"])
        add_line(f"--{boundary}")
        add_line(f'Content-Disposition: form-data; name="{name}"; filename="{filename}"')
        add_line(f"Content-Type: {content_type}")
        add_line()
        chunks.append(data + b"\r\n")

    add_line(f"--{boundary}--")
    body = b"".join(chunks)
    headers = {
        "Accept": "application/json",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(body)),
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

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
        raise GatewayRequestError(url, exc.code, detail) from exc


def normalize_image_result(payload):
    if not isinstance(payload, dict):
        return payload
    if isinstance(payload.get("data"), list):
        return payload
    inner = payload.get("data")
    if isinstance(inner, dict) and isinstance(inner.get("data"), list):
        return {"created": payload.get("created"), "data": inner["data"]}
    for key in ("url", "image_url"):
        if payload.get(key):
            return {"data": [{"url": payload[key]}]}
    for key in ("b64_json", "image", "base64"):
        if payload.get(key):
            return {"data": [{"b64_json": payload[key]}]}
    return payload


def build_generation_payload(body):
    model = body.get("model") or "auto"
    if model == "auto":
        model = setting("SUBROUTER_IMAGE_MODEL", DEFAULT_IMAGE_MODEL) or "gpt-image-2"
    if body.get("auto_subrouter_model", False):
        model = choose_subrouter_model(model, body.get("resolution"), body.get("size"))
    payload = {
        "model": model,
        "prompt": body.get("prompt", ""),
        "size": body.get("size") or "auto",
        "quality": body.get("quality") or default_quality_for_size(body.get("size")),
        "n": int(body.get("n") or 1),
    }
    if body.get("response_format"):
        payload["response_format"] = body["response_format"]
    if body.get("output_format"):
        payload["output_format"] = body["output_format"]
    if body.get("moderation") and body["moderation"] != "auto":
        payload["moderation"] = body["moderation"]
    if body.get("background") and body["background"] != "auto":
        payload["background"] = body["background"]
    validate_image2_size(payload["size"])
    return payload


def default_quality_for_size(size):
    return "medium" if is_4k_size(size) else "high"


def build_edit_fields(payload, body):
    fields = dict(payload)
    if str(fields.get("size") or "").lower() == "auto":
        fields.pop("size", None)
    quality = str(body.get("quality") or "").lower()
    if quality in {"", "auto"}:
        fields["quality"] = "medium"
    response_format = str(body.get("response_format") or "").lower()
    if response_format in {"", "auto", "url"}:
        fields["response_format"] = "b64_json"
    return fields


def prepare_edit_files(files):
    prepared = []
    summaries = []
    for item in files or []:
        prepared_item, summary = prepare_edit_file(item)
        prepared.append(prepared_item)
        summaries.append(summary)
    return prepared, summaries


def prepare_edit_file(item):
    filename = item.get("filename") or "image.png"
    content_type = item.get("content_type") or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    b64 = item.get("b64") or ""
    raw = base64.b64decode(b64)
    summary = {
        "filename": filename,
        "content_type": content_type,
        "original_bytes": len(raw),
        "prepared_bytes": len(raw),
        "original_size": None,
        "prepared_size": None,
        "changed": False,
    }
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(raw)) as image:
            image = ImageOps.exif_transpose(image)
            summary["original_size"] = [image.width, image.height]
            summary["prepared_size"] = [image.width, image.height]
            if len(raw) <= EDIT_REFERENCE_MAX_BYTES and max(image.width, image.height) <= EDIT_REFERENCE_MAX_EDGE:
                return item, summary

            working = image.copy()
            if max(working.width, working.height) > EDIT_REFERENCE_MAX_EDGE:
                resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
                working.thumbnail((EDIT_REFERENCE_MAX_EDGE, EDIT_REFERENCE_MAX_EDGE), resampling)

            out = io.BytesIO()
            has_alpha = "A" in working.getbands() or "transparency" in getattr(working, "info", {})
            if has_alpha:
                if working.mode not in {"RGBA", "LA"}:
                    working = working.convert("RGBA")
                working.save(out, format="PNG", optimize=True)
                new_type = "image/png"
                new_suffix = ".png"
            else:
                if working.mode != "RGB":
                    working = working.convert("RGB")
                working.save(out, format="JPEG", quality=92, optimize=True)
                new_type = "image/jpeg"
                new_suffix = ".jpg"

            new_raw = out.getvalue()
            new_name = f"{Path(filename).stem}_upload{new_suffix}"
            summary["prepared_bytes"] = len(new_raw)
            summary["prepared_size"] = [working.width, working.height]
            summary["changed"] = (
                summary["prepared_bytes"] != summary["original_bytes"]
                or summary["prepared_size"] != summary["original_size"]
                or new_name != filename
                or new_type != content_type
            )
            return {
                "field": item.get("field", "image"),
                "filename": new_name,
                "content_type": new_type,
                "b64": base64.b64encode(new_raw).decode("ascii"),
            }, summary
    except Exception as exc:
        summary["note"] = f"passthrough: {exc}"
        return item, summary


def validate_image2_size(size):
    if size in (None, "", "auto"):
        return
    if not isinstance(size, str) or "x" not in size:
        raise ValueError("图片尺寸必须是 auto 或 宽x高，例如 2160x3840")
    try:
        width, height = [int(x) for x in size.lower().split("x", 1)]
    except ValueError as exc:
        raise ValueError("图片尺寸必须是数字格式，例如 2160x3840") from exc
    pixels = width * height
    if width <= 0 or height <= 0:
        raise ValueError("图片宽高必须大于 0")
    if width % 16 != 0 or height % 16 != 0:
        raise ValueError("Image2 自定义尺寸的宽高都需要是 16 的倍数")
    if max(width, height) > IMAGE2_MAX_EDGE:
        raise ValueError("Image2 4K 长边不能超过 3840px")
    if max(width, height) / min(width, height) > 3:
        raise ValueError("Image2 自定义尺寸长短边比例不能超过 3:1")
    if pixels < IMAGE2_MIN_PIXELS or pixels > IMAGE2_MAX_PIXELS:
        raise ValueError("Image2 自定义尺寸总像素需要在 655360 到 8294400 之间")


def choose_subrouter_model(model, resolution, size):
    if model not in {"gpt-image-2", "gpt-image-2-2k", "gpt-image-2-4k"}:
        return model
    key = str(resolution or "").lower()
    if key not in SUBROUTER_IMAGE_MODELS:
        if is_4k_size(size):
            key = "4k"
        elif is_2k_size(size):
            key = "2k"
        else:
            key = "1k"
    return SUBROUTER_IMAGE_MODELS.get(key, model)


def is_4k_size(size):
    if not isinstance(size, str) or "x" not in size:
        return False
    try:
        w, h = [int(x) for x in size.lower().split("x", 1)]
    except ValueError:
        return False
    return max(w, h) >= 3840 or (w * h) >= 8_000_000


def is_2k_size(size):
    if not isinstance(size, str) or "x" not in size:
        return False
    try:
        w, h = [int(x) for x in size.lower().split("x", 1)]
    except ValueError:
        return False
    return max(w, h) >= 2048 or (w * h) >= 3_000_000


class Handler(SimpleHTTPRequestHandler):
    def translate_path(self, path):
        parsed = urllib.parse.urlparse(path)
        rel = parsed.path.lstrip("/") or "index.html"
        return str((STATIC_DIR / rel).resolve())

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/config":
            json_response(self, 200, {"ok": True, **public_config_payload()})
            return
        if parsed.path == "/api/health":
            json_response(
                self,
                200,
                {
                    "ok": True,
                    "version": "image2-workflow-subrouter-open-source",
                    **public_config_payload(),
                },
            )
            return
        if parsed.path == "/api/local-file":
            self.handle_local_file(urllib.parse.parse_qs(parsed.query))
            return
        if parsed.path.startswith("/api/task/"):
            self.handle_task(parsed.path.split("/")[-1], urllib.parse.parse_qs(parsed.query))
            return
        super().do_GET()

    def do_POST(self):
        if self.path == "/api/generate":
            self.handle_generate()
            return
        if self.path == "/api/task":
            self.handle_task_post()
            return
        if self.path == "/api/models":
            self.handle_models_post()
            return
        if self.path == "/api/save":
            self.handle_save()
            return
        if self.path == "/api/open-save-dir":
            self.handle_open_save_dir()
            return
        json_response(self, 404, {"ok": False, "error": "Not found"})

    def handle_generate(self):
        url = ""
        base_url = ""
        payload = {}
        request_payload = {}
        use_edits = False
        upload_prep = []
        try:
            body = read_body(self)
            api_key = require_api_key(body.get("api_key", ""))
            base_url = normalize_gateway_base_url(body.get("base_url", "") or server_base_url())
            async_mode = bool(body.get("async", False))
            payload = build_generation_payload(body)
            files = body.get("images") or []

            use_edits = bool(files)
            if body.get("force_edits", False) and files:
                use_edits = True

            if use_edits:
                async_mode = False
                fields = build_edit_fields(payload, body)
                files, upload_prep = prepare_edit_files(files)
                url = add_v1_path(base_url, "/v1/images/edits")
                if async_mode:
                    url += "?async=true"
                status, result = request_multipart(url, fields, files, api_key=api_key)
                request_payload = fields
            else:
                if should_force_async(payload):
                    async_mode = True
                url = add_v1_path(base_url, "/v1/images/generations")
                if async_mode:
                    url += "?async=true"
                status, result = request_json(url, "POST", api_key, payload)
                request_payload = payload

            json_response(self, 200, {
                "ok": True,
                "status": status,
                "request": request_summary(url, base_url, request_payload),
                "upload_prep": upload_prep,
                "result": normalize_image_result(result),
            })
        except Exception as exc:
            text = str(exc)
            hint = gateway_hint(base_url, exc)
            if use_edits and "Remote end closed connection without response" in text:
                hint = "SubRouter 的 /v1/images/edits 这次在服务端直接断开了连接。当前工作流已经改成图生图默认同步提交、默认优先返回 b64_json，并会先压缩参考图再上传；如果仍出现这个错误，问题更像是中转站编辑链路本身还不稳定。"
            elif use_edits and ("UNEXPECTED_EOF_WHILE_READING" in text or isinstance(exc, ssl.SSLEOFError)):
                hint = "SubRouter 的 /v1/images/edits 这次在 TLS 握手或响应过程中提前断开了 HTTPS 连接。这通常说明中转站编辑链路本身异常终止了会话，不是本地 4K 参数格式写错。"
            elif use_edits and isinstance(exc, socket.timeout):
                hint = "SubRouter 的 /v1/images/edits 这次等待过久超时了。当前工作流已经使用更保守的图生图策略；如果仍超时，说明是中转站编辑链路处理过慢。"
            json_response(self, 500, {
                "ok": False,
                "error": str(exc),
                "status": getattr(exc, "status", None),
                "gateway_error": getattr(exc, "detail", None),
                "hint": hint,
                "request": request_summary(url, base_url, request_payload or payload),
                "upload_prep": upload_prep,
            })

    def handle_models_post(self):
        url = ""
        base_url = ""
        try:
            body = read_body(self)
            base_url = normalize_gateway_base_url(body.get("base_url", "") or server_base_url())
            api_key = require_api_key(body.get("api_key", ""))
            url = add_v1_path(base_url, "/v1/models")
            status, result = request_json(url, "GET", api_key)
            models = result.get("data") if isinstance(result, dict) else []
            image_models = []
            for item in models or []:
                endpoints = item.get("supported_endpoint_types") or []
                model_id = item.get("id")
                if model_id and ("image-generation" in endpoints or "image" in model_id):
                    image_models.append({
                        "id": model_id,
                        "owned_by": item.get("owned_by"),
                        "supported_endpoint_types": endpoints,
                    })
            json_response(self, 200, {"ok": True, "status": status, "base_url": base_url, "endpoint": safe_url_for_log(url), "image_models": image_models})
        except Exception as exc:
            json_response(self, 500, {
                "ok": False,
                "error": str(exc),
                "status": getattr(exc, "status", None),
                "gateway_error": getattr(exc, "detail", None),
                "hint": gateway_hint(base_url, exc),
                "base_url": base_url,
                "endpoint": safe_url_for_log(url),
            })

    def handle_task(self, task_id, qs):
        url = ""
        base_url = ""
        try:
            base_url = normalize_gateway_base_url((qs.get("base_url") or [server_base_url()])[0] or server_base_url())
            api_key = require_api_key((qs.get("api_key") or [""])[0])
            url = add_v1_path(base_url, f"/v1/images/tasks/{urllib.parse.quote(task_id)}")
            status, result = request_json(url, "GET", api_key)
            json_response(self, 200, {"ok": True, "status": status, "result": result})
        except Exception as exc:
            json_response(self, 500, {
                "ok": False,
                "error": str(exc),
                "status": getattr(exc, "status", None),
                "gateway_error": getattr(exc, "detail", None),
                "hint": gateway_hint(base_url, exc),
                "endpoint": safe_url_for_log(url),
            })

    def handle_task_post(self):
        url = ""
        base_url = ""
        try:
            body = read_body(self)
            task_id = body.get("task_id", "")
            if not task_id:
                raise ValueError("Task ID is required")
            base_url = normalize_gateway_base_url(body.get("base_url", "") or server_base_url())
            api_key = require_api_key(body.get("api_key", ""))
            url = add_v1_path(base_url, f"/v1/images/tasks/{urllib.parse.quote(task_id)}")
            status, result = request_json(url, "GET", api_key)
            json_response(self, 200, {"ok": True, "status": status, "result": result})
        except Exception as exc:
            json_response(self, 500, {
                "ok": False,
                "error": str(exc),
                "status": getattr(exc, "status", None),
                "gateway_error": getattr(exc, "detail", None),
                "hint": gateway_hint(base_url, exc),
                "endpoint": safe_url_for_log(url),
            })

    def handle_save(self):
        try:
            body = read_body(self)
            save_dir = Path(body.get("save_dir") or DEFAULT_SAVE_DIR)
            if not save_dir.is_absolute():
                save_dir = (WORKSPACE / save_dir).resolve()
            save_dir.mkdir(parents=True, exist_ok=True)

            filename = body.get("filename") or f"image2_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            target = save_dir / safe_filename(filename)

            image_bytes = None
            if body.get("b64_json"):
                b64 = body["b64_json"]
                if "," in b64:
                    b64 = b64.split(",", 1)[1]
                image_bytes = base64.b64decode(b64)
            elif body.get("url"):
                req = urllib.request.Request(body["url"], headers={"User-Agent": "Image2Workflow/1.0"})
                with urllib.request.urlopen(req, timeout=180, context=ssl_context()) as resp:
                    image_bytes = resp.read()
            else:
                raise ValueError("No image data to save")

            final_size = read_image_size(image_bytes)

            target.write_bytes(image_bytes)
            preview_url = f"/api/local-file?path={urllib.parse.quote(str(target))}"
            json_response(self, 200, {"ok": True, "filepath": str(target), "size": final_size, "preview_url": preview_url})
        except Exception as exc:
            json_response(self, 500, {"ok": False, "error": str(exc)})

    def handle_open_save_dir(self):
        try:
            DEFAULT_SAVE_DIR.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                subprocess.Popen(["explorer", str(DEFAULT_SAVE_DIR)])
            else:
                opener = "open" if sys.platform == "darwin" else "xdg-open"
                subprocess.Popen([opener, str(DEFAULT_SAVE_DIR)])
            json_response(self, 200, {"ok": True, "path": str(DEFAULT_SAVE_DIR)})
        except Exception as exc:
            json_response(self, 500, {"ok": False, "error": str(exc)})

    def handle_local_file(self, qs):
        try:
            fpath = Path((qs.get("path") or [""])[0])
            if not fpath.is_file():
                self.send_error(404, "File not found")
                return
            ctype = mimetypes.guess_type(str(fpath))[0] or "application/octet-stream"
            data = fpath.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            self.send_error(500, "Cannot read file")

    def log_message(self, fmt, *args):
        message = fmt % args
        if "api_key=" in message:
            message = message.split("api_key=", 1)[0] + "api_key=***"
        print(f"{self.address_string()} - {message}", flush=True)


def safe_filename(name):
    keep = []
    for ch in name:
        if ch.isalnum() or ch in ("-", "_", ".", " "):
            keep.append(ch)
        else:
            keep.append("_")
    cleaned = "".join(keep).strip(" .")
    return cleaned or f"image2_{int(time.time())}.png"


def read_image_size(image_bytes):
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as im:
            return [im.width, im.height]
    except Exception:
        return None


def blank_png_file():
    return {
        "field": "image",
        "filename": "blank.png",
        "content_type": "image/png",
        "b64": base64.b64encode(make_blank_png(1024, 1024)).decode("ascii"),
    }


def make_blank_png(width, height):
    raw = b"".join(b"\x00" + (b"\xff\xff\xff" * width) for _ in range(height))

    def chunk(kind, data):
        payload = kind + data
        return struct.pack(">I", len(data)) + payload + struct.pack(">I", zlib.crc32(payload) & 0xFFFFFFFF)

    return b"".join((
        b"\x89PNG\r\n\x1a\n",
        chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)),
        chunk(b"IDAT", zlib.compress(raw, 9)),
        chunk(b"IEND", b""),
    ))


def main():
    DEFAULT_SAVE_DIR.mkdir(parents=True, exist_ok=True)
    os.chdir(STATIC_DIR)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print("=" * 52, flush=True)
    print("Image2 workflow replica", flush=True)
    print(f"Open: http://127.0.0.1:{PORT}", flush=True)
    print(f"Gateway default: {server_base_url()}", flush=True)
    print(f"Server API key configured: {'yes' if server_api_key() else 'no'}", flush=True)
    print(f"Default save dir: {DEFAULT_SAVE_DIR}", flush=True)
    print("=" * 52, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
