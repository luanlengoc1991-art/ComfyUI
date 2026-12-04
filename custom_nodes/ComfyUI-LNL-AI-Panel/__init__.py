"""LNL AI Panel — khung ra lệnh AI (Claude Code / Codex) ngay trong ComfyUI.

Chạy Claude Code / Codex CLI bằng tài khoản của người dùng (cùng skill, MCP, quy tắc như trong Cursor),
stream kết quả về khung AI bên phải. Canvas đang mở được chia sẻ qua /lnl-ai/canvas
để MCP comfyui đọc/ghi.
"""
import asyncio
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid

from aiohttp import web
from server import PromptServer
import folder_paths

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
WEB_DIRECTORY = "./web"

COMFY_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_DIR = os.path.join(folder_paths.get_user_directory(), "lnl-ai")
CANVAS_FILE = os.path.join(DATA_DIR, "canvas.json")
CANVAS_DIR = os.path.join(DATA_DIR, "canvas")  # mỗi tab workflow một file: AI chỉ đọc/sửa đúng tab đã ra lệnh
RUN_TABS: dict[str, str] = {}
MODES = {"auto", "acceptEdits", "bypassPermissions", "plan", "default", "dontAsk"}
RUNS: dict[str, subprocess.Popen] = {}

# Bộ workflow tiếng Việt hiện sẵn ở mục Workflows (thanh bên trái), không chỉ trong Templates.
# Chỉ chép khi chưa có, để không đè bản người dùng đã sửa.
SEED_WORKFLOWS = {
    "01-tao-anh-chan-thuc.json": "LNL 01 - Tạo ảnh chân thực.json",
    "02-xoa-nen.json": "LNL 02 - Xoá nền.json",
    "03-doi-nen.json": "LNL 03 - Đổi nền.json",
    "04-phong-to-4x.json": "LNL 04 - Phóng to 4x.json",
    "05-tao-theo-bo-cuc.json": "LNL 05 - Theo bố cục.json",
}


def _seed_workflows():
    try:
        src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "example_workflows")
        dst = os.path.join(folder_paths.get_user_directory(), "default", "workflows")
        os.makedirs(dst, exist_ok=True)
        for name, title in SEED_WORKFLOWS.items():
            target = os.path.join(dst, title)
            if os.path.isfile(os.path.join(src, name)) and not os.path.exists(target):
                shutil.copyfile(os.path.join(src, name), target)
    except Exception as e:  # không để lỗi chép làm hỏng việc nạp khối
        print("[LNL AI] Không chép được workflow mẫu:", e)


_seed_workflows()


def _server_url() -> str:
    port = getattr(PromptServer.instance, "port", None) or 8188
    return f"http://127.0.0.1:{port}"


def _system_prompt() -> str:
    return f"""Bạn đang chạy trong khung "AI" bên trong app ComfyUI của người dùng (thư mục {COMFY_ROOT}, server {_server_url()}).
Người dùng ra lệnh ở đây thay cho Cursor — làm việc y như Claude Code trong Cursor (đọc/sửa file, chạy lệnh, dùng skill và MCP).
Trả lời tiếng Việt, ngắn gọn. Với việc tạo ảnh/workflow dùng MCP "comfyui":
- comfyui_get_canvas: xem workflow đang mở trên canvas (định dạng UI + API).
- comfyui_load_canvas: đưa workflow lên canvas cho người dùng thấy và sửa tiếp.
- comfyui_generate_image / comfyui_run_workflow: chạy và lấy file kết quả (ảnh tự hiện trong khung chat).
- comfyui_list_models, comfyui_status, comfyui_free_vram, comfyui_interrupt, comfyui_logs.
- comfyui_download_model: tải model (link https, ví dụ Hugging Face …/resolve/main/<file>, hỗ trợ tự nối lại file .part) vào đúng thư mục models/<loại>; comfyui_download_status xem tiến độ/tốc độ. Hỏi lại người dùng trước khi tải file trên 10 GB.
Prompt ảnh viết tiếng Anh. Model/custom node mới cài vào thư mục ComfyUI tương ứng."""


# ---------- Bộ nhớ đệm phát hiện CLI & danh sách model (tránh quét ổ đĩa lặp lại trên event loop) ----------
_BIN_CACHE: dict[str, tuple[float, str | None]] = {}


def _cached_bin(key: str, finder) -> str | None:
    now = time.monotonic()
    hit = _BIN_CACHE.get(key)
    if hit and now < hit[0]:
        return hit[1]
    val = finder()
    # Đã tìm thấy thì giữ 60s; chưa cài thì kiểm tra lại sau 5s để nhận ngay khi người dùng vừa cài xong.
    _BIN_CACHE[key] = (now + (60.0 if val else 5.0), val)
    return val


def _find_claude_exe():
    exe = shutil.which("claude")
    if exe:
        return exe
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "claude.exe")
    return cand if os.path.exists(cand) else None


def _find_codex_exe():
    """Codex CLI (đăng nhập ChatGPT). Ưu tiên codex.exe gốc để tránh lỗi trích dẫn của .cmd."""
    roots = [os.path.join(os.environ.get("APPDATA", ""), "npm", "node_modules", "@openai")]
    for r in roots:
        if not os.path.isdir(r):
            continue
        hits = glob.glob(os.path.join(r, "**", "codex.exe"), recursive=True)
        if hits:
            return sorted(hits, key=len)[0]
    return shutil.which("codex")


def _claude_exe():
    return _cached_bin("claude", _find_claude_exe)


def _codex_exe():
    return _cached_bin("codex", _find_codex_exe)


def _tab_id(v):
    v = v if isinstance(v, str) else ""
    return v if 0 < len(v) <= 24 and v.isascii() and v.isalnum() else ""


def _default_tab():
    """Lệnh không ghi tab (MCP chạy từ nơi khác): nếu chỉ một lượt AI đang chạy thì là tab của lượt đó."""
    tabs = {t for t in RUN_TABS.values() if t}
    return tabs.pop() if len(tabs) == 1 else ""


def _lean_mcp_config(tab=""):
    """Chế độ Gọn: chỉ nạp MCP comfyui (bỏ các MCP khác của máy) để mỗi câu hỏi tốn ít token hơn."""
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, f"mcp-gon-{tab}.json" if tab else "mcp-gon.json")
    node = _cached_bin("node", lambda: shutil.which("node")) or "node"
    env = {"COMFYUI_URL": _server_url()}
    if tab:
        env["LNL_AI_TAB"] = tab
    cfg = {"mcpServers": {"comfyui": {"command": node, "args": [os.path.join(COMFY_ROOT, "mcp", "comfyui-mcp.mjs")], "env": env}}}
    text = json.dumps(cfg, ensure_ascii=False, indent=1)
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return path
    except OSError:
        pass
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def _account_env():
    """Chỉ dùng tài khoản đăng nhập của máy (hạn mức tháng Claude / ChatGPT), không dùng API key tính tiền theo token."""
    env = dict(os.environ)
    for k in ("PYTHONPATH", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY"):
        env.pop(k, None)
    return env


def _codex_to_claude(ev: dict, started: float):
    """Đổi sự kiện `codex exec --json` sang dạng sự kiện Claude mà giao diện đã hiểu."""
    t = ev.get("type")
    if t == "thread.started":
        return [{"type": "system", "session_id": ev.get("thread_id")}]
    item = ev.get("item") or {}
    it = item.get("type")
    if t == "item.started" and it == "command_execution":
        return [{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "shell", "input": {"command": item.get("command")}}]}}]
    if t == "item.started" and it == "mcp_tool_call":
        return [{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": f"{item.get('server')}.{item.get('tool')}", "input": item.get("arguments") or {}}]}}]
    if t == "item.started" and it == "file_change":
        return [{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "edit", "input": {"files": [c.get("path") for c in item.get("changes") or []]}}]}}]
    if t == "item.completed" and it == "mcp_tool_call":
        res = item.get("result") or {}
        text = "\n".join(c.get("text", "") for c in res.get("content") or [] if isinstance(c, dict))
        return [{"type": "user", "message": {"content": [{"type": "tool_result", "content": text}]}}]
    if t == "item.completed" and it == "agent_message":
        return [{"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": item.get("text", "")}}},
                {"type": "stream_event", "event": {"type": "message_stop"}}]
    if t == "turn.completed":
        return [{"type": "result", "duration_ms": int((time.time() - started) * 1000), "usage": ev.get("usage")}]
    if t in ("turn.failed", "error"):
        msg = (ev.get("error") or {}).get("message") if t == "turn.failed" else ev.get("message")
        return [{"type": "lnl_error", "text": msg or "Codex lỗi"}]
    return []


def _guard(request: web.Request):
    # Header riêng buộc trình duyệt preflight → trang web lạ không gọi được (không có CORS).
    if request.headers.get("X-LNL-AI") != "1":
        raise web.HTTPForbidden(text="forbidden")


def _etag_of(raw: bytes) -> str:
    return 'W/"' + hashlib.blake2b(raw, digest_size=8).hexdigest() + '"'


def _kill(proc: subprocess.Popen):
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            proc.kill()
    except Exception:
        pass


routes = PromptServer.instance.routes


@routes.get("/lnl-ai/info")
async def info(request):
    _guard(request)
    return web.json_response(
        {"claude": _claude_exe(), "codex": _codex_exe(), "root": COMFY_ROOT, "url": _server_url(), "running": len(RUNS)},
        headers={"Cache-Control": "private, no-store"},
    )


CLAUDE_MODELS = [
    {"id": "", "name": "Mặc định của Claude Code"},
    {"id": "claude-fable-5-2", "name": "Claude Fable 5.2"},
    {"id": "claude-opus-5-5", "name": "Claude Opus 5.5"},
    {"id": "claude-sonnet-5-5", "name": "Claude Sonnet 5.5"},
    {"id": "claude-haiku-5-5", "name": "Claude Haiku 5.5"},
]
CLAUDE_EFFORTS = ["low", "medium", "high", "xhigh", "max"]
EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
UPLOAD_DIR = os.path.join(COMFY_ROOT, "input", "lnl-ai")
IMG_EXT = {"png", "jpg", "jpeg", "webp", "gif"}

_CODEX_MODELS_MEM: dict[str, object] = {"sig": None, "items": None}
_MODELS_RESP_MEM: dict[str, object] = {"sig": None, "body": b"", "etag": ""}


def _codex_models():
    """Danh sách model Codex lấy từ bộ nhớ đệm của Codex CLI (~/.codex/models_cache.json), tự làm mới khi file đổi."""
    path = os.path.join(os.path.expanduser("~"), ".codex", "models_cache.json")
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    if sig is not None and _CODEX_MODELS_MEM["sig"] == sig and _CODEX_MODELS_MEM["items"] is not None:
        return _CODEX_MODELS_MEM["items"], sig
    out = [{"id": "", "name": "Mặc định của Codex", "efforts": []}]
    if sig is not None:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            for m in data.get("models", []):
                if m.get("visibility") != "list" or not m.get("slug"):
                    continue
                efforts = [e.get("effort") for e in m.get("supported_reasoning_levels", []) if e.get("effort")]
                out.append({"id": m["slug"], "name": m.get("display_name") or m["slug"], "efforts": efforts,
                            "default_effort": m.get("default_reasoning_level")})
        except (OSError, ValueError):
            pass
    _CODEX_MODELS_MEM["sig"] = sig
    _CODEX_MODELS_MEM["items"] = out
    return out, sig


@routes.get("/lnl-ai/models")
async def models(request):
    _guard(request)
    have_claude = bool(_claude_exe())
    have_codex = bool(_codex_exe())
    codex_list, codex_sig = _codex_models()
    full_sig = (have_claude, have_codex, codex_sig)
    if _MODELS_RESP_MEM["sig"] != full_sig:
        claude = [dict(m, efforts=CLAUDE_EFFORTS) for m in CLAUDE_MODELS]
        payload = {"claude": claude, "codex": codex_list, "have": {"claude": have_claude, "codex": have_codex}}
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        _MODELS_RESP_MEM["sig"] = full_sig
        _MODELS_RESP_MEM["body"] = raw
        _MODELS_RESP_MEM["etag"] = _etag_of(raw)
    etag = str(_MODELS_RESP_MEM["etag"])
    headers = {"Cache-Control": "private, no-cache", "ETag": etag}
    if request.headers.get("If-None-Match") == etag:
        return web.Response(status=304, headers=headers)
    return web.Response(body=_MODELS_RESP_MEM["body"], content_type="application/json", charset="utf-8", headers=headers)


@routes.post("/lnl-ai/upload")
async def upload(request):
    """Ảnh dán/kéo vào khung chat: lưu vào input/lnl-ai để AI đọc được và node LoadImage dùng được."""
    _guard(request)
    reader = await request.multipart()
    part = await reader.next()
    if part is None or part.name != "file":
        return web.json_response({"error": "Thiếu file"}, status=400)
    name = os.path.basename(part.filename or "anh.png")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else "png"
    if ext not in IMG_EXT:
        return web.json_response({"error": "Chỉ nhận ảnh png/jpg/webp/gif"}, status=400)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    fname = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6] + "." + ext
    full = os.path.join(UPLOAD_DIR, fname)
    size = 0
    with open(full, "wb") as f:
        while True:
            chunk = await part.read_chunk(1 << 16)
            if not chunk:
                break
            size += len(chunk)
            if size > 30 * 1024 * 1024:
                f.close()
                os.remove(full)
                return web.json_response({"error": "Ảnh quá lớn (tối đa 30 MB)"}, status=413)
            f.write(chunk)
    return web.json_response({"path": full, "name": "lnl-ai/" + fname})


STATE_FILE = os.path.join(DATA_DIR, "state.json")
STATE_LOCK = threading.Lock()
_STATE_MEM: dict[str, object] = {"mtime": None, "body": b"{}", "etag": _etag_of(b"{}")}


@routes.get("/lnl-ai/state")
async def get_state(request):
    """Lịch sử trò chuyện và lựa chọn của khung AI, lưu trên ổ đĩa + đệm RAM tự làm mới khi ghi."""
    _guard(request)
    with STATE_LOCK:
        try:
            st = os.stat(STATE_FILE)
            if _STATE_MEM["mtime"] != st.st_mtime_ns:
                with open(STATE_FILE, "rb") as f:
                    raw = f.read()
                json.loads(raw)
                _STATE_MEM["mtime"] = st.st_mtime_ns
                _STATE_MEM["body"] = raw
                _STATE_MEM["etag"] = _etag_of(raw)
        except (OSError, ValueError):
            _STATE_MEM["mtime"] = None
            _STATE_MEM["body"] = b"{}"
            _STATE_MEM["etag"] = _etag_of(b"{}")
        raw = _STATE_MEM["body"]
        etag = str(_STATE_MEM["etag"])
    headers = {"Cache-Control": "private, no-store", "ETag": etag}
    if request.headers.get("If-None-Match") == etag:
        return web.Response(status=304, headers=headers)
    return web.Response(body=raw, content_type="application/json", charset="utf-8", headers=headers)


@routes.post("/lnl-ai/state")
async def put_state(request):
    _guard(request)
    data = await request.json()
    if not isinstance(data, dict) or not isinstance(data.get("convs"), list):
        return web.json_response({"error": "Sai dữ liệu"}, status=400)
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    if len(raw) > 20 * 1024 * 1024:
        return web.json_response({"error": "Lịch sử quá lớn"}, status=413)
    os.makedirs(DATA_DIR, exist_ok=True)
    with STATE_LOCK:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, STATE_FILE)
        try:
            _STATE_MEM["mtime"] = os.stat(STATE_FILE).st_mtime_ns
        except OSError:
            _STATE_MEM["mtime"] = None
        _STATE_MEM["body"] = raw
        _STATE_MEM["etag"] = _etag_of(raw)
        etag = str(_STATE_MEM["etag"])
    return web.json_response({"ok": True, "etag": etag}, headers={"Cache-Control": "private, no-store"})


# ---------- Tải model (hỗ trợ tất cả thư mục v0.47, tạm dừng / nối lại file .part, tốc độ & ETA) ----------
BASE_MODEL_FOLDERS = {
    "checkpoints", "loras", "vae", "vae_approx", "controlnet", "upscale_models", "latent_upscale_models",
    "clip", "clip_vision", "text_encoders", "audio_encoders", "diffusion_models", "unet", "embeddings",
    "background_removal", "ipadapter", "style_models", "model_patches", "frame_interpolation",
    "geometry_estimation", "optical_flow", "detection", "photomaker", "gligen", "hypernetworks",
    "classifiers", "diffusers",
}
NON_MODEL_KEYS = {"custom_nodes", "configs"}
MODEL_EXT = (".safetensors", ".sft", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".onnx")
DOWNLOADS: dict[str, dict] = {}
DOWNLOAD_LOCK = threading.Lock()


def _allowed_model_folders() -> set[str]:
    dyn = {k for k in folder_paths.folder_names_and_paths.keys() if k not in NON_MODEL_KEYS and k.replace("_", "").isalnum()}
    return BASE_MODEL_FOLDERS | dyn


def _resolve_model_dir(folder: str) -> str:
    try:
        paths = folder_paths.get_folder_paths(folder)
        if paths:
            return paths[0]
    except Exception:
        pass
    return os.path.join(COMFY_ROOT, "models", folder)


def _download_worker(job: dict):
    tmp = job["path"] + ".part"
    try:
        resume_from = os.path.getsize(tmp) if os.path.isfile(tmp) else 0
        headers = {"User-Agent": "LNL-ComfyUI"}
        if resume_from > 0:
            headers["Range"] = f"bytes={resume_from}-"
        req = urllib.request.Request(job["url"], headers=headers)
        try:
            res = urllib.request.urlopen(req, timeout=60)
        except urllib.error.HTTPError as he:
            if he.code == 416 and resume_from > 0:
                os.replace(tmp, job["path"])
                job["done"] = resume_from
                job["total"] = resume_from
                job["speed_bps"] = 0
                job["eta_sec"] = 0
                job["state"] = "done"
                return
            raise

        with res:
            code = getattr(res, "status", 200)
            clen = int(res.headers.get("Content-Length") or 0)
            if code == 206 and resume_from > 0:
                mode = "ab"
                job["done"] = resume_from
                cr = res.headers.get("Content-Range") or ""
                if "/" in cr and cr.rsplit("/", 1)[-1].isdigit():
                    job["total"] = int(cr.rsplit("/", 1)[-1])
                elif clen:
                    job["total"] = resume_from + clen
            else:
                mode = "wb"
                job["done"] = 0
                job["total"] = clen

            last_t = time.monotonic()
            last_b = job["done"]
            with open(tmp, mode) as out:
                while True:
                    if job.get("cancel"):
                        job["speed_bps"] = 0
                        job["eta_sec"] = None
                        job["state"] = "cancelled"
                        break
                    if job.get("pause"):
                        job["speed_bps"] = 0
                        job["eta_sec"] = None
                        job["state"] = "paused"
                        return
                    chunk = res.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
                    job["done"] += len(chunk)
                    now = time.monotonic()
                    dt = now - last_t
                    if dt >= 0.4:
                        spd = int((job["done"] - last_b) / dt)
                        prev = job.get("speed_bps") or spd
                        job["speed_bps"] = int(prev * 0.4 + spd * 0.6)
                        rem = max(0, (job["total"] or 0) - job["done"])
                        job["eta_sec"] = int(rem / job["speed_bps"]) if job["speed_bps"] > 0 and job["total"] else None
                        last_t = now
                        last_b = job["done"]

        if job.get("cancel"):
            try:
                os.remove(tmp)
            except OSError:
                pass
            return

        os.replace(tmp, job["path"])
        job["speed_bps"] = 0
        job["eta_sec"] = 0
        job["state"] = "done"
    except Exception as e:  # noqa: BLE001 — giữ lại file .part khi đứt mạng để người dùng bấm Tiếp tục
        job["speed_bps"] = 0
        job["eta_sec"] = None
        job["state"] = "error"
        job["error"] = str(e)


def _public_job(j: dict) -> dict:
    return {k: v for k, v in j.items() if k not in ("cancel", "pause")}


@routes.post("/lnl-ai/download")
async def download_model(request):
    _guard(request)
    data = await request.json()
    url = str(data.get("url") or "").strip()
    folder = str(data.get("folder") or "").strip()
    allowed = _allowed_model_folders()
    if not url.startswith("https://"):
        return web.json_response({"error": "Chỉ nhận link https"}, status=400)
    if folder not in allowed:
        return web.json_response({"error": "Thư mục model không hợp lệ", "folders": sorted(allowed)}, status=400)
    name = os.path.basename(str(data.get("filename") or url.split("?")[0].rstrip("/").split("/")[-1]))
    if not name or name.startswith(".") or not name.lower().endswith(MODEL_EXT):
        return web.json_response({"error": f"Tên file model không hợp lệ (cần {'/'.join(MODEL_EXT)})"}, status=400)
    base = _resolve_model_dir(folder)
    os.makedirs(base, exist_ok=True)
    path = os.path.join(base, name)
    if os.path.exists(path):
        return web.json_response({"ok": True, "exists": True, "path": path})
    with DOWNLOAD_LOCK:
        for j in DOWNLOADS.values():
            if j["path"] == path:
                if j["state"] == "running":
                    return web.json_response({"ok": True, "id": j["id"], "running": True})
                if j["state"] in ("paused", "error"):
                    j["pause"] = False
                    j["cancel"] = False
                    j["error"] = ""
                    j["state"] = "running"
                    threading.Thread(target=_download_worker, args=(j,), daemon=True).start()
                    return web.json_response({"ok": True, "id": j["id"], "resumed": True})
        jid = uuid.uuid4().hex[:10]
        part_size = os.path.getsize(path + ".part") if os.path.isfile(path + ".part") else 0
        job = {"id": jid, "url": url, "folder": folder, "name": name, "path": path, "done": part_size, "total": 0,
               "speed_bps": 0, "eta_sec": None, "state": "running", "error": "", "at": time.time()}
        DOWNLOADS[jid] = job
    threading.Thread(target=_download_worker, args=(job,), daemon=True).start()
    return web.json_response({"ok": True, "id": jid, "resumed": part_size > 0})


@routes.get("/lnl-ai/downloads")
async def list_downloads(request):
    _guard(request)
    return web.json_response([_public_job(j) for j in DOWNLOADS.values()], headers={"Cache-Control": "private, no-store"})


@routes.post("/lnl-ai/download/pause")
async def pause_download(request):
    _guard(request)
    data = await request.json()
    job = DOWNLOADS.get(str(data.get("id") or ""))
    if job and job["state"] == "running":
        job["pause"] = True
    return web.json_response({"ok": bool(job)})


@routes.post("/lnl-ai/download/resume")
async def resume_download(request):
    _guard(request)
    data = await request.json()
    with DOWNLOAD_LOCK:
        job = DOWNLOADS.get(str(data.get("id") or ""))
        if not job:
            return web.json_response({"ok": False, "error": "Không tìm thấy lượt tải"}, status=404)
        if job["state"] in ("paused", "error"):
            job["pause"] = False
            job["cancel"] = False
            job["error"] = ""
            job["state"] = "running"
            threading.Thread(target=_download_worker, args=(job,), daemon=True).start()
    return web.json_response({"ok": True, "id": job["id"]})


@routes.post("/lnl-ai/download/cancel")
async def cancel_download(request):
    _guard(request)
    data = await request.json()
    job = DOWNLOADS.get(str(data.get("id") or ""))
    if job:
        job["cancel"] = True
        job["pause"] = False
        if job["state"] in ("paused", "error"):
            job["state"] = "cancelled"
            try:
                os.remove(job["path"] + ".part")
            except OSError:
                pass
    return web.json_response({"ok": bool(job)})


# ---------- Nhật ký server (tương đương khung Logs của Comfy Desktop) ----------
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


@routes.get("/lnl-ai/logs")
async def server_logs(request):
    _guard(request)
    try:
        n = max(20, min(500, int(request.query.get("lines") or 120)))
    except ValueError:
        n = 120
    user_dir = folder_paths.get_user_directory()
    candidates = [
        os.path.join(user_dir, "comfyui-launcher.log"),
        os.path.join(user_dir, "comfyui.log"),
        os.path.join(COMFY_ROOT, "comfyui.log"),
    ]
    chosen = next((p for p in candidates if os.path.isfile(p)), None)
    if not chosen:
        return web.json_response({"path": None, "lines": []}, headers={"Cache-Control": "private, no-store"})
    try:
        with open(chosen, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 131072))
            tail = [_ANSI_RE.sub("", ln) for ln in f.read().decode("utf-8", "replace").splitlines()[-n:]]
    except OSError as e:
        return web.json_response({"path": chosen, "lines": [f"Không đọc được nhật ký: {e}"]}, headers={"Cache-Control": "private, no-store"})
    return web.json_response({"path": chosen, "lines": tail}, headers={"Cache-Control": "private, no-store"})


# ---------- Canvas từng tab (đệm RAM + ghi đĩa đồng bộ) ----------
_CANVAS_MEM: dict[str, dict] = {}
_CANVAS_LOCK = threading.Lock()


def _read_canvas_cached(path: str) -> dict | None:
    with _CANVAS_LOCK:
        hit = _CANVAS_MEM.get(path)
        if hit is not None:
            return hit
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
        with _CANVAS_LOCK:
            _CANVAS_MEM[path] = obj
        return obj
    except (OSError, ValueError):
        return None


def _write_canvas_cached(path: str, data: dict):
    with _CANVAS_LOCK:
        _CANVAS_MEM[path] = data
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)


@routes.post("/lnl-ai/canvas")
async def save_canvas(request):
    _guard(request)
    data = await request.json()
    os.makedirs(CANVAS_DIR, exist_ok=True)
    tab = _tab_id(data.get("tab"))
    if tab:
        path = os.path.join(CANVAS_DIR, tab + ".json")
        if not data.get("api"):
            prev = _read_canvas_cached(path)
            if prev and prev.get("api"):
                data["api"] = prev.get("api")
        _write_canvas_cached(path, data)
    if data.get("active") or not tab:
        _write_canvas_cached(CANVAS_FILE, data)
    return web.json_response({"ok": True}, headers={"Cache-Control": "private, no-store"})


@routes.get("/lnl-ai/canvas")
async def get_canvas(request):
    _guard(request)
    tab = _tab_id(request.query.get("tab")) or _default_tab()
    path = os.path.join(CANVAS_DIR, tab + ".json") if tab else CANVAS_FILE
    obj = _read_canvas_cached(path)
    if obj is None:
        if tab:
            return web.json_response({"error": "Tab này chưa có canvas (mở tab đó trong ComfyUI một lần)", "tab": tab}, status=404)
        return web.json_response({"error": "Chưa có canvas (mở ComfyUI trong trình duyệt/app trước)"}, status=404)
    return web.json_response(obj, headers={"Cache-Control": "private, no-store"})


@routes.post("/lnl-ai/canvas/load")
async def load_canvas(request):
    _guard(request)
    data = await request.json()
    wf = data.get("workflow")
    if not isinstance(wf, dict):
        return web.json_response({"error": "Thiếu workflow (object)"}, status=400)
    tab = _tab_id(data.get("tab")) or _default_tab()
    PromptServer.instance.send_sync("lnl-ai.load", {"workflow": wf, "name": data.get("name") or "AI workflow", "tab": tab})
    return web.json_response({"ok": True, "clients": len(PromptServer.instance.sockets)})


@routes.post("/lnl-ai/stop")
async def stop(request):
    _guard(request)
    data = await request.json()
    proc = RUNS.get(data.get("run_id", ""))
    if proc:
        _kill(proc)
    return web.json_response({"ok": bool(proc)})


@routes.post("/lnl-ai/chat")
async def chat(request):
    _guard(request)
    body = await request.json()
    message = (body.get("message") or "").strip()
    if not message:
        return web.json_response({"error": "Thiếu nội dung"}, status=400)
    agent = "codex" if body.get("agent") == "codex" else "claude"
    sid = body.get("session_id")
    sid = sid if isinstance(sid, str) and sid.replace("-", "").isalnum() else None
    model = body.get("model")
    model = model if isinstance(model, str) and model.replace("-", "").replace(".", "").isalnum() else None
    mode = body.get("mode") if body.get("mode") in MODES else "auto"
    effort = body.get("effort") if body.get("effort") in EFFORTS else None
    lean = body.get("tools") != "full"
    tab = _tab_id(body.get("tab"))
    tab_name = str(body.get("tab_name") or "")[:80]
    if tab and not sid:
        message = (f"[Bạn đang làm việc trên tab workflow \"{tab_name}\" của ComfyUI. Công cụ canvas (comfyui_get_canvas/"
                   f"comfyui_load_canvas) tự gắn với đúng tab này; không đụng tới các tab khác.]\n\n") + message
    images = [p for p in (body.get("images") or []) if isinstance(p, str)
              and os.path.abspath(p).startswith(os.path.abspath(UPLOAD_DIR) + os.sep) and os.path.isfile(p)][:8]
    if images:
        message += "\n\n[Ảnh đính kèm — đọc bằng công cụ Read:]\n" + "\n".join(images)

    sys_prompt = _system_prompt()
    srv_url = _server_url()
    if agent == "claude":
        exe = _claude_exe()
        if not exe:
            return web.json_response({"error": "Không tìm thấy Claude Code (claude.exe). Cài Claude Code rồi thử lại."}, status=500)
        args = [exe, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                "--permission-mode", mode, "--append-system-prompt", sys_prompt,
                "--exclude-dynamic-system-prompt-sections"]  # phần đầu giống nhau giữa các phiên → đọc lại từ cache
        if lean:
            # Gọn: chỉ MCP comfyui, bỏ hook/plugin/skill của máy (~80k → ~50k token mỗi câu, nhanh gấp đôi).
            args += ["--strict-mcp-config", "--mcp-config", _lean_mcp_config(tab), "--setting-sources", "project,local"]
        if sid:
            args += ["--resume", sid]
        if model:
            args += ["--model", model]
        if effort in CLAUDE_EFFORTS:
            args += ["--effort", effort]
    else:
        exe = _codex_exe()
        if not exe:
            return web.json_response({"error": "Chưa cài Codex CLI. Chạy: npm i -g @openai/codex (đăng nhập ChatGPT đã có sẵn trong ~/.codex)."}, status=500)
        args = [exe, "exec", "--json", "--skip-git-repo-check", "-C", COMFY_ROOT]
        if mode == "bypassPermissions":
            args += ["--dangerously-bypass-approvals-and-sandbox"]
        elif mode == "plan":
            args += ["--sandbox", "read-only"]
        else:
            args += ["--sandbox", "workspace-write"]  # Codex 0.169 bỏ --full-auto
        if mode != "plan":
            # Chạy nền không có ai bấm duyệt: cho phép sẵn các tool ComfyUI (chỉ server comfyui).
            args += ["-c", "mcp_servers.comfyui.default_tools_approval_mode=\"approve\""]
        mcp_env = [f"COMFYUI_URL=\"{srv_url}\""]
        if tab:
            mcp_env.append(f"LNL_AI_TAB=\"{tab}\"")
        args += ["-c", "mcp_servers.comfyui.env={" + ", ".join(mcp_env) + "}"]
        if model:
            args += ["-m", model]
        if effort:
            args += ["-c", f"model_reasoning_effort={effort}"]
        for p in images:
            args += [f"--image={p}"]  # dạng "=" để "-" (stdin) phía sau không bị coi là ảnh
        if sid:
            args += ["resume", sid]
        else:
            message = sys_prompt.replace("Claude Code", "Codex") + "\n\n---\n" + message
        args += ["-"]

    env = _account_env()
    env["COMFYUI_URL"] = srv_url
    if tab:
        env["LNL_AI_TAB"] = tab  # MCP comfyui (chế độ Đầy đủ) kế thừa biến này
    proc = subprocess.Popen(args, cwd=COMFY_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    run_id = uuid.uuid4().hex
    RUNS[run_id] = proc
    RUN_TABS[run_id] = tab
    proc.stdin.write(message.encode("utf-8"))
    proc.stdin.close()

    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    err_chunks: list[bytes] = []

    def pump_out():
        for line in proc.stdout:
            loop.call_soon_threadsafe(q.put_nowait, line)
        loop.call_soon_threadsafe(q.put_nowait, None)

    def pump_err():
        for line in proc.stderr:
            err_chunks.append(line)

    threading.Thread(target=pump_out, daemon=True).start()
    threading.Thread(target=pump_err, daemon=True).start()

    started = time.time()
    codex_sid = sid
    resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson; charset=utf-8", "Cache-Control": "no-store"})
    await resp.prepare(request)
    try:
        await resp.write((json.dumps({"type": "lnl_run", "run_id": run_id}) + "\n").encode())
        while True:
            line = await q.get()
            if line is None:
                break
            if agent == "codex":
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                for out in _codex_to_claude(ev, started):
                    if out["type"] == "system":
                        codex_sid = out.get("session_id") or codex_sid
                    elif out["type"] == "result":
                        out["session_id"] = codex_sid
                    await resp.write((json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8"))
                continue
            await resp.write(line if line.endswith(b"\n") else line + b"\n")
        rc = await loop.run_in_executor(None, proc.wait)
        if rc != 0:
            tail = b"".join(err_chunks).decode("utf-8", "replace")[-2000:]
            await resp.write((json.dumps({"type": "lnl_error", "code": rc, "text": tail or f"{agent} thoát với mã {rc}"}) + "\n").encode())
        await resp.write_eof()
    except (ConnectionResetError, asyncio.CancelledError):
        _kill(proc)
        raise
    finally:
        RUNS.pop(run_id, None)
        RUN_TABS.pop(run_id, None)
    return resp
