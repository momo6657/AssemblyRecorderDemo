# -*- coding: utf-8 -*-
import json
import logging
import os
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

# ---------------------------------------------------------------------------
# Configuration via environment variables (fallback to defaults for local dev)
# ---------------------------------------------------------------------------
HOST = os.environ.get("ASSEMBLE_HOST", "0.0.0.0")
PORT = int(os.environ.get("ASSEMBLE_PORT", "5000"))
DATA_DIR = os.environ.get("ASSEMBLE_DATA_DIR", "./data")
API_KEY = os.environ.get("ASSEMBLE_API_KEY", "")  # empty = no auth
MAX_UPLOAD_BYTES = int(os.environ.get("ASSEMBLE_MAX_UPLOAD_MB", "100")) * 1024 * 1024

BASE = os.path.abspath(DATA_DIR)
MODELS = os.path.join(BASE, "models")
STEPS = os.path.join(BASE, "steps")
RECORDINGS_META = os.path.join(BASE, "recordings")
RECORDINGS_STEPS = os.path.join(BASE, "recording_steps")
TASKS_FILE = os.path.join(BASE, "tasks.json")

os.makedirs(MODELS, exist_ok=True)
os.makedirs(STEPS, exist_ok=True)
os.makedirs(RECORDINGS_META, exist_ok=True)
os.makedirs(RECORDINGS_STEPS, exist_ok=True)

TASKS = []
RECORDINGS = {}

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
LOG_DIR = os.path.join(BASE, "logs")
os.makedirs(LOG_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(os.path.join(LOG_DIR, "server.log"), encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("assemble")


def now_ms():
    return int(time.time() * 1000)


def read_json_file(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json_file(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def save_tasks():
    write_json_file(TASKS_FILE, TASKS)


def load_tasks():
    global TASKS
    tasks = read_json_file(TASKS_FILE, [])
    TASKS = tasks if isinstance(tasks, list) else []


def recording_meta_path(recording_id):
    return os.path.join(RECORDINGS_META, f"{recording_id}.json")


def recording_steps_path(recording_id):
    return os.path.join(RECORDINGS_STEPS, f"{recording_id}.json")


def save_recording_meta(rec):
    rid = rec.get("recordingId", "")
    if not rid:
        return
    RECORDINGS[rid] = rec
    write_json_file(recording_meta_path(rid), rec)


def load_recordings():
    global RECORDINGS
    RECORDINGS = {}
    for name in os.listdir(RECORDINGS_META):
        if not name.endswith(".json"):
            continue
        path = os.path.join(RECORDINGS_META, name)
        rec = read_json_file(path, None)
        if not isinstance(rec, dict):
            continue
        rid = rec.get("recordingId", "")
        if rid:
            RECORDINGS[rid] = rec


def mark_task_done(task_id):
    changed = False
    for t in TASKS:
        if t.get("taskId") == task_id:
            if t.get("status") != "done":
                t["status"] = "done"
                t["updatedAt"] = now_ms()
                changed = True
    if changed:
        save_tasks()


def find_task(task_id):
    for t in TASKS:
        if t.get("taskId") == task_id or t.get("task_id") == task_id:
            return t
    return None


def first_value(obj, *names):
    if not isinstance(obj, dict):
        return ""
    for name in names:
        value = obj.get(name, "")
        if value is not None and str(value).strip() != "":
            return str(value).strip()
    return ""


def copy_model_fields_from(source, target):
    if not isinstance(source, dict) or not isinstance(target, dict):
        return
    for key in ("logicalModelId", "modelType", "modelHash"):
        if not target.get(key) and source.get(key):
            target[key] = source.get(key)
    snake_to_camel = {
        "logical_model_id": "logicalModelId",
        "model_type": "modelType",
        "model_hash": "modelHash",
    }
    for snake, camel in snake_to_camel.items():
        if not target.get(camel) and source.get(snake):
            target[camel] = source.get(snake)


def matches_filter(obj, camel_key, snake_key, expected):
    if not expected:
        return True
    return first_value(obj, camel_key, snake_key) == expected


def query_value(q, camel_key, snake_key=None):
    value = q.get(camel_key, [""])[0].strip()
    if not value and snake_key:
        value = q.get(snake_key, [""])[0].strip()
    return value


def add_cors_headers(h):
    h.send_header("Access-Control-Allow-Origin", "*")
    h.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    h.send_header("Access-Control-Allow-Headers",
                   "Content-Type, X-Model-Id, X-Api-Key")


def send_json(h, obj, code=200):
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    h.send_response(code)
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Content-Length", str(len(data)))
    add_cors_headers(h)
    h.end_headers()
    h.wfile.write(data)


def send_text(h, text, code=200):
    data = text.encode("utf-8")
    h.send_response(code)
    h.send_header("Content-Type", "text/plain; charset=utf-8")
    h.send_header("Content-Length", str(len(data)))
    add_cors_headers(h)
    h.end_headers()
    h.wfile.write(data)


def send_binary(h, data, content_type="application/octet-stream"):
    h.send_response(200)
    h.send_header("Content-Type", content_type)
    h.send_header("Content-Length", str(len(data)))
    add_cors_headers(h)
    h.end_headers()
    h.wfile.write(data)


PUBLIC_ROUTES = {"/ping"}


class Handler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):
        logger.info("%s %s", self.address_string(), fmt % args)

    def _check_auth(self):
        """Return True if authorised, False (and send 401) otherwise."""
        if not API_KEY:
            return True
        p = urlparse(self.path)
        if p.path in PUBLIC_ROUTES:
            return True
        client_key = self.headers.get("X-Api-Key", "")
        if client_key == API_KEY:
            return True
        send_json(self, {"ok": False, "error": "unauthorized"}, 401)
        logger.warning("Unauthorized request from %s to %s",
                       self.address_string(), self.path)
        return False

    def do_OPTIONS(self):
        self.send_response(204)
        add_cors_headers(self)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if not self._check_auth():
            return
        p = urlparse(self.path)
        path = p.path
        q = parse_qs(p.query)

        if path == "/ping":
            return send_text(self, "ok")

        if path == "/pollTask":
            for t in TASKS:
                if t.get("status") == "pending":
                    t["status"] = "recording"
                    t["updatedAt"] = now_ms()
                    save_tasks()
                    logger.info("Task %s dispatched", t.get("taskId"))
                    return send_json(self, {"ok": True, "task": t})
            return send_json(self, {"ok": True, "task": None})

        if path == "/taskStatus":
            task_id = q.get("taskId", [""])[0]
            t = find_task(task_id)
            if t is None:
                return send_json(self, {"ok": False, "error": "not found"}, 404)
            return send_json(self, {"ok": True, "task": t})

        if path == "/downloadModel":
            model_id = q.get("modelId", [""])[0]
            file_path = os.path.join(MODELS, f"{model_id}.glb")
            if not os.path.exists(file_path):
                return send_json(self, {"ok": False, "error": "model not found"}, 404)
            with open(file_path, "rb") as f:
                data = f.read()
            return send_binary(self, data)

        if path == "/downloadSteps":
            task_id = q.get("taskId", [""])[0]
            file_path = os.path.join(STEPS, f"{task_id}.json")
            if not os.path.exists(file_path):
                return send_json(self, {"ok": False, "error": "steps not found"}, 404)
            with open(file_path, "rb") as f:
                data = f.read()
            return send_binary(self, data, "application/json; charset=utf-8")

        if path == "/downloadRecording":
            recording_id = q.get("recordingId", [""])[0]
            rec = RECORDINGS.get(recording_id)
            if rec is None:
                return send_json(self, {"ok": False, "error": "recording not found"}, 404)
            return send_json(self, {"ok": True, "recording": rec})

        if path == "/downloadRecordingSteps":
            recording_id = q.get("recordingId", [""])[0]
            file_path = recording_steps_path(recording_id)
            if not os.path.exists(file_path):
                return send_json(self, {"ok": False, "error": "recording steps not found"}, 404)
            steps = read_json_file(file_path, None)
            if steps is None:
                return send_json(self, {"ok": False, "error": "recording steps invalid"}, 500)
            rec = RECORDINGS.get(recording_id)
            if isinstance(steps, dict) and rec is not None:
                task = find_task(first_value(rec, "taskId", "task_id"))
                if not steps.get("modelId") and first_value(rec, "modelId", "model_id"):
                    steps["modelId"] = first_value(rec, "modelId", "model_id")
                copy_model_fields_from(rec, steps)
                if task is not None:
                    copy_model_fields_from(task, steps)
            return send_json(self, {"ok": True, "recordingId": recording_id, "steps": steps})

        if path == "/listRecordings":
            load_recordings()

            user_id = query_value(q, "userId", "user_id")
            task_id = query_value(q, "taskId", "task_id")
            model_id = query_value(q, "modelId", "model_id")
            logical_model_id = query_value(q, "logicalModelId", "logical_model_id")
            model_type = query_value(q, "modelType", "model_type")
            model_hash = query_value(q, "modelHash", "model_hash")

            items = []
            for rec in RECORDINGS.values():
                if not matches_filter(rec, "userId", "user_id", user_id):
                    continue
                if not matches_filter(rec, "taskId", "task_id", task_id):
                    continue
                if not matches_filter(rec, "modelId", "model_id", model_id):
                    continue
                if not matches_filter(rec, "logicalModelId", "logical_model_id", logical_model_id):
                    continue
                if not matches_filter(rec, "modelType", "model_type", model_type):
                    continue
                if not matches_filter(rec, "modelHash", "model_hash", model_hash):
                    continue
                items.append(rec)

            items.sort(key=lambda r: r.get("updatedAt", r.get("createdAt", 0)), reverse=True)
            logger.info(
                "listRecordings filters taskId=%s userId=%s modelId=%s logicalModelId=%s modelType=%s modelHash=%s -> %d",
                task_id, user_id, model_id, logical_model_id, model_type, model_hash, len(items)
            )
            return send_json(self, {"ok": True, "items": items})

        if path == "/reloadRecordings":
            load_recordings()
            return send_json(self, {"ok": True, "count": len(RECORDINGS)})

        return send_json(self, {"ok": False, "error": "unknown route"}, 404)

    def do_POST(self):
        if not self._check_auth():
            return

        p = urlparse(self.path)
        path = p.path

        length = int(self.headers.get("Content-Length", "0"))

        if length > MAX_UPLOAD_BYTES:
            logger.warning("Upload too large: %d bytes from %s",
                           length, self.address_string())
            return send_json(self, {
                "ok": False,
                "error": f"payload too large (max {MAX_UPLOAD_BYTES // (1024*1024)} MB)"
            }, 413)

        body = self.rfile.read(length) if length > 0 else b""

        if path == "/createTask":
            data = json.loads(body.decode("utf-8"))
            model_id = first_value(data, "modelId", "model_id")
            if not model_id:
                return send_json(self, {"ok": False, "error": "modelId missing"}, 400)

            task_id = f"t{now_ms()}"
            task = {
                "taskId": task_id,
                "modelId": model_id,
                "modelFile": f"{model_id}.glb",
                "status": "pending",
                "title": data.get("title", ""),
                "userId": first_value(data, "userId", "user_id"),
                "logicalModelId": first_value(data, "logicalModelId", "logical_model_id"),
                "modelType": first_value(data, "modelType", "model_type"),
                "modelHash": first_value(data, "modelHash", "model_hash"),
                "createdAt": now_ms(),
                "updatedAt": now_ms(),
            }
            TASKS.append(task)
            save_tasks()
            logger.info(
                "Task created: taskId=%s modelId=%s logicalModelId=%s modelType=%s modelHash=%s",
                task_id, model_id, task.get("logicalModelId", ""), task.get("modelType", ""), task.get("modelHash", "")
            )
            return send_json(self, {"ok": True, "task": task})

        if path == "/uploadSteps":
            data = json.loads(body.decode("utf-8"))
            task_id = data.get("taskId")
            steps = data.get("steps")
            if not task_id or steps is None:
                return send_json(self, {"ok": False, "error": "taskId or steps missing"}, 400)

            file_path = os.path.join(STEPS, f"{task_id}.json")
            write_json_file(file_path, steps)
            mark_task_done(task_id)
            return send_json(self, {"ok": True})

        if path == "/createRecording":
            data = json.loads(body.decode("utf-8"))
            task_id = first_value(data, "taskId", "task_id")
            model_id = first_value(data, "modelId", "model_id")
            if not task_id:
                return send_json(self, {"ok": False, "error": "taskId missing"}, 400)

            task = find_task(task_id)
            if not model_id and task is not None:
                model_id = first_value(task, "modelId", "model_id")
            if not model_id:
                logger.warning("createRecording missing modelId for taskId=%s", task_id)
                return send_json(self, {"ok": False, "error": "modelId missing"}, 400)

            rid = f"r{now_ms()}"
            rec = {
                "recordingId": rid,
                "taskId": task_id,
                "modelId": model_id,
                "title": data.get("title", ""),
                "userId": first_value(data, "userId", "user_id"),
                "logicalModelId": first_value(data, "logicalModelId", "logical_model_id"),
                "modelType": first_value(data, "modelType", "model_type"),
                "modelHash": first_value(data, "modelHash", "model_hash"),
                "createdAt": now_ms(),
                "updatedAt": now_ms(),
            }
            if task is not None:
                copy_model_fields_from(task, rec)
            save_recording_meta(rec)
            logger.info(
                "Recording created: recordingId=%s taskId=%s modelId=%s logicalModelId=%s modelType=%s modelHash=%s",
                rid, task_id, model_id, rec.get("logicalModelId", ""), rec.get("modelType", ""), rec.get("modelHash", "")
            )
            return send_json(self, {"ok": True, "recording": rec})

        if path == "/uploadRecordingSteps":
            data = json.loads(body.decode("utf-8"))
            recording_id = first_value(data, "recordingId", "recording_id")
            steps = data.get("steps")
            if not recording_id or steps is None:
                return send_json(self, {"ok": False, "error": "recordingId/steps missing"}, 400)

            rec = RECORDINGS.get(recording_id)
            if rec is None:
                return send_json(self, {"ok": False, "error": "recording not found"}, 404)

            if isinstance(steps, dict):
                task = find_task(first_value(rec, "taskId", "task_id"))
                if not steps.get("modelId") and first_value(rec, "modelId", "model_id"):
                    steps["modelId"] = first_value(rec, "modelId", "model_id")
                copy_model_fields_from(rec, steps)
                if task is not None:
                    copy_model_fields_from(task, steps)

            write_json_file(recording_steps_path(recording_id), steps)
            rec["updatedAt"] = now_ms()
            rec["stepsCount"] = len(steps.get("steps", [])) if isinstance(steps, dict) else 0
            save_recording_meta(rec)

            task_id = rec.get("taskId", "")
            if task_id:
                # Backward compatibility for old phone flow.
                write_json_file(os.path.join(STEPS, f"{task_id}.json"), steps)
                mark_task_done(task_id)

            logger.info(
                "Recording steps uploaded: recordingId=%s taskId=%s modelId=%s logicalModelId=%s modelType=%s modelHash=%s steps=%d",
                recording_id,
                rec.get("taskId", ""),
                rec.get("modelId", ""),
                rec.get("logicalModelId", ""),
                rec.get("modelType", ""),
                rec.get("modelHash", ""),
                rec.get("stepsCount", 0)
            )
            return send_json(self, {"ok": True, "recording": rec})

        # uploadModel: binary body + X-Model-Id
        if path == "/uploadModel":
            model_id = self.headers.get("X-Model-Id", "")
            if not model_id:
                return send_json(self, {"ok": False, "error": "missing X-Model-Id header"}, 400)
            file_path = os.path.join(MODELS, f"{model_id}.glb")
            with open(file_path, "wb") as f:
                f.write(body)
            logger.info("Model uploaded: %s (%d bytes)", model_id, len(body))
            return send_json(self, {"ok": True, "modelId": model_id, "modelFile": f"{model_id}.glb"})

        return send_json(self, {"ok": False, "error": "unknown route"}, 404)


def main():
    load_tasks()
    load_recordings()

    logger.info("=== Assembly Recorder Server ===")
    logger.info("Data dir  : %s", BASE)
    logger.info("API key   : %s", "enabled" if API_KEY else "disabled (open access)")
    logger.info("Max upload: %d MB", MAX_UPLOAD_BYTES // (1024 * 1024))
    logger.info("Listening on http://%s:%d", HOST, PORT)

    HTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
