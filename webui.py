"""本地 Web 界面：极简控制台 + 报告浏览。"""
from __future__ import annotations

import json
import mimetypes
import socket
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import downloader
import fftools
import pipeline
import reporter
from analysis import Thresholds

REPORTS_DIR = fftools.app_root() / "reports"
CACHE_DIR = fftools.app_root() / "cache"
STATIC_DIR = fftools._resource_dir() / "static"


class TaskState:
    def __init__(self, task_id: str, root: Path) -> None:
        self.id = task_id
        self.root = root
        self.status = "running"
        self.total = 0
        self.done = 0
        self.current = ""
        self.error = ""
        self.report_id = ""
        self.report_url = ""
        self.cancel = threading.Event()
        self.started = time.time()

    def snapshot(self) -> dict[str, Any]:
        return {
            "task": self.id,
            "status": self.status,
            "total": self.total,
            "done": self.done,
            "current": self.current,
            "error": self.error,
            "report_id": self.report_id,
            "report_url": self.report_url,
            "elapsed": round(time.time() - self.started, 1),
        }


TASKS: dict[str, TaskState] = {}
TASKS_LOCK = threading.Lock()


class DownloadTask:
    """一次「搜索 + 下载」任务的进度。"""

    def __init__(self, task_id: str, report_id: str) -> None:
        self.id = task_id
        self.report_id = report_id
        self.status = "running"
        self.total = 0
        self.done = 0
        self.current = ""
        self.error = ""
        self.log: list[str] = []
        self.summary: dict[str, Any] = {}
        self.report_url = ""
        self.cancel = threading.Event()
        self.started = time.time()

    def snapshot(self) -> dict[str, Any]:
        return {
            "task": self.id,
            "report_id": self.report_id,
            "status": self.status,
            "total": self.total,
            "done": self.done,
            "current": self.current,
            "error": self.error,
            "log": self.log[-80:],
            "summary": self.summary,
            "report_url": self.report_url,
            "elapsed": round(time.time() - self.started, 1),
        }


DL_TASKS: dict[str, DownloadTask] = {}
DL_LOCK = threading.Lock()


def _download_task(task_id: str) -> DownloadTask | None:
    with DL_LOCK:
        return DL_TASKS.get(task_id)


def _start_download(report_id: str, items: list[dict[str, Any]], options: dict[str, Any]) -> DownloadTask:
    """检查环境 -> 起后台线程 -> 返回任务。缺 CLI 时抛 ValueError 由路由层报错。"""
    status = downloader.cli_status()
    if not status["found"]:
        raise ValueError(status["hint"])
    report_dir = REPORTS_DIR / report_id
    if not report_dir.is_dir():
        raise ValueError("报告不存在：" + report_id)
    if not items:
        raise ValueError("没有选中任何歌曲")

    task = DownloadTask(time.strftime("%H%M%S") + "-dl-" + str(int(time.time() * 1000) % 1000), report_id)
    with DL_LOCK:
        DL_TASKS[task.id] = task
        if len(DL_TASKS) > 8:
            for key in sorted(DL_TASKS, key=lambda k: DL_TASKS[k].started)[: len(DL_TASKS) - 8]:
                if DL_TASKS[key].status != "running":
                    DL_TASKS.pop(key, None)

    def on_event(event: dict[str, Any]) -> None:
        kind = event.get("type")
        phase = event.get("phase")
        if kind == "item" and phase == "start":
            task.total = int(event.get("total") or 0)
            task.current = str(event.get("title") or "")
            task.log.append("搜索 [" + str(event.get("index")) + "/" + str(event.get("total")) + "] "
                            + str(event.get("title") or ""))
        elif kind == "item" and phase == "downloading":
            task.log.append("  下载 " + str(event.get("title") or ""))
        elif kind == "item" and phase == "done":
            task.done = int(event.get("index") or 0)
            score = event.get("score")
            label = downloader.STATUS_LABEL.get(str(event.get("status")), str(event.get("status")))
            task.log.append("  " + label + ("（" + str(score) + " 分）" if score is not None else "")
                            + " " + str(event.get("title") or ""))

    def worker() -> None:
        try:
            payload = downloader.run(items, options, on_event=on_event, cancel=task.cancel)
            target = downloader.write_report(report_dir, payload, report_id, str(report_dir))
            task.report_url = f"/reports/{report_id}/download/report.html"
            task.summary = payload.get("summary") or {}
            task.status = "cancelled" if task.cancel.is_set() else "done"
            task.log.append("完成，报表：" + str(target))
        except Exception as exc:  # noqa: BLE001
            task.status = "error"
            task.error = str(exc)

    threading.Thread(target=worker, name="download", daemon=True).start()
    return task


def _active_task() -> TaskState | None:
    with TASKS_LOCK:
        for task in TASKS.values():
            if task.status == "running":
                return task
    return None


def _remember(task: TaskState) -> None:
    with TASKS_LOCK:
        TASKS[task.id] = task
        if len(TASKS) > 8:
            for key in sorted(TASKS, key=lambda k: TASKS[k].started)[: len(TASKS) - 8]:
                if TASKS[key].status != "running":
                    TASKS.pop(key, None)


def pick_directory() -> str:
    """弹一次系统原生目录选择框，取回本机绝对路径。"""
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception:  # noqa: BLE001
        return ""
    try:
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            chosen = filedialog.askdirectory(title="选择音乐文件夹")
        finally:
            root.destroy()
    except Exception:  # noqa: BLE001
        return ""
    return chosen or ""


def _start_task(path_text: str, options: dict[str, Any]) -> TaskState:
    root = Path(path_text).expanduser()
    if not root.exists():
        raise ValueError("路径不存在：" + str(root))
    running = _active_task()
    if running is not None:
        raise RuntimeError("已有分析任务在运行，请先等待或停止它")

    opts = pipeline.Options(
        strictness=str(options.get("strictness", "standard")),
        workers=int(options.get("workers", 4) or 4),
        segments=int(options.get("segments", 6) or 6),
        segment_sec=float(options.get("segment_sec", 5.0) or 5.0),
        detect_hires=bool(options.get("detect_hires", True)),
        detect_depth=bool(options.get("detect_depth", True)),
        detect_stereo=bool(options.get("detect_stereo", True)),
        use_cache=bool(options.get("use_cache", True)),
        recursive=bool(options.get("recursive", True)),
        spectral_mode=str(options.get("spectral_mode", "flagged")),
    )
    task = TaskState(time.strftime("%H%M%S") + "-" + str(int(time.time() * 1000) % 1000), root)
    _remember(task)

    def worker() -> None:
        try:
            cache = pipeline.Cache(CACHE_DIR / "analysis.db")
            thresholds = Thresholds.for_level(opts.strictness)

            def on_progress(p: pipeline.Progress) -> None:
                task.total = p.total
                task.done = p.done
                task.current = p.current
                if p.stage == "cancelled":
                    task.status = "cancelled"

            results = pipeline.run_analysis(
                root, opts, cache, on_progress=on_progress, cancel=task.cancel,
            )
            if task.cancel.is_set():
                task.status = "cancelled"
            report_id = reporter.new_report_id()
            report_dir = REPORTS_DIR / report_id
            reporter.write_report(
                report_dir, report_id, root, results, opts, thresholds,
                make_images=opts.spectral_mode != "none",
            )
            task.report_id = report_id
            task.report_url = f"/reports/{report_id}/report.html"
            if task.status != "cancelled":
                task.status = "done"
        except Exception as exc:  # noqa: BLE001
            task.status = "error"
            task.error = str(exc)

    thread = threading.Thread(target=worker, name="analysis", daemon=True)
    thread.start()
    return task


def _safe_join(base: Path, relative: str) -> Path | None:
    candidate = (base / relative).resolve()
    try:
        candidate.relative_to(base.resolve())
    except ValueError:
        return None
    return candidate


class Handler(BaseHTTPRequestHandler):
    server_version = "AudioVerify/0.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401
        return

    # ---------- 响应助手 ----------
    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, download: bool = False) -> None:
        if not path.is_file():
            self._send_json({"error": "文件不存在"}, HTTPStatus.NOT_FOUND)
            return
        data = path.read_bytes()
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/json", "application/javascript"):
            ctype += "; charset=utf-8"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    # ---------- 路由 ----------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = unquote(parsed.path)
        query = parse_qs(parsed.query)

        if route == "/":
            self._send_file(STATIC_DIR / "index.html")
            return
        if route == "/api/system":
            info = fftools.system_status()
            info["reports_dir"] = str(REPORTS_DIR)
            info["cache_dir"] = str(CACHE_DIR)
            self._send_json(info)
            return
        if route == "/api/progress":
            task_id = (query.get("task") or [""])[0]
            with TASKS_LOCK:
                task = TASKS.get(task_id)
            if task is None:
                self._send_json({"error": "任务不存在"}, HTTPStatus.NOT_FOUND)
                return
            self._send_json(task.snapshot())
            return
        if route == "/api/reports":
            self._send_json({"reports": reporter.list_reports(REPORTS_DIR)})
            return
        if route == "/api/download/status":
            self._send_json({
                "cli": downloader.cli_status(),
                "reports": reporter.list_reports(REPORTS_DIR),
            })
            return
        if route == "/api/download/candidates":
            report_id = (query.get("report") or [""])[0]
            raw_levels = (query.get("levels") or ["fail,suspect"])[0]
            levels = [item for item in raw_levels.split(",") if item]
            base_dir = _safe_join(REPORTS_DIR, report_id)
            if not report_id or base_dir is None or not base_dir.is_dir():
                self._send_json({"error": "报告不存在"}, HTTPStatus.NOT_FOUND)
                return
            try:
                items = downloader.load_candidates(base_dir, levels)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({
                "report": report_id,
                "levels": levels,
                "items": items,
                "cli": downloader.cli_status(),
            })
            return
        if route == "/api/download/progress":
            task_id = (query.get("task") or [""])[0]
            task = _download_task(task_id)
            if task is None:
                self._send_json({"error": "任务不存在"}, HTTPStatus.NOT_FOUND)
                return
            self._send_json(task.snapshot())
            return
        if route.startswith("/reports/"):
            self._serve_report(route[len("/reports/"):])
            return
        if route.startswith("/static/"):
            target = _safe_join(STATIC_DIR, route[len("/static/"):])
            if target is None:
                self._send_json({"error": "非法路径"}, HTTPStatus.BAD_REQUEST)
                return
            self._send_file(target)
            return
        if route == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send_json({"error": "未找到"}, HTTPStatus.NOT_FOUND)

    def _serve_report(self, relative: str) -> None:
        parts = [p for p in relative.split("/") if p]
        if not parts:
            self._send_json({"error": "未找到"}, HTTPStatus.NOT_FOUND)
            return
        report_id = parts[0]
        if report_id in ("", ".", "..") or "/" in report_id or "\\" in report_id:
            self._send_json({"error": "非法报告 ID"}, HTTPStatus.BAD_REQUEST)
            return
        base = REPORTS_DIR / report_id
        if not base.is_dir():
            self._send_json({"error": "报告不存在"}, HTTPStatus.NOT_FOUND)
            return
        if len(parts) == 1:
            self._send_file(base / "report.html")
            return
        target = _safe_join(base, "/".join(parts[1:]))
        if target is None:
            self._send_json({"error": "非法路径"}, HTTPStatus.BAD_REQUEST)
            return
        self._send_file(target, download=target.suffix.lower() == ".csv")

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = unquote(parsed.path)
        body = self._read_body()

        if route == "/api/browse":
            self._send_json({"path": pick_directory()})
            return
        if route == "/api/analyze":
            path_text = str(body.get("path") or "").strip()
            if not path_text:
                self._send_json({"error": "请先填写文件夹路径"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                task = _start_task(path_text, body.get("options") or {})
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            except RuntimeError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
                return
            self._send_json({"task": task.id})
            return
        if route == "/api/cancel":
            task_id = str(body.get("task") or "")
            with TASKS_LOCK:
                task = TASKS.get(task_id)
            if task is None:
                self._send_json({"error": "任务不存在"}, HTTPStatus.NOT_FOUND)
                return
            task.cancel.set()
            self._send_json({"ok": True})
            return
        if route == "/api/reports/clear-cache":
            try:
                pipeline.Cache(CACHE_DIR / "analysis.db").clear()
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            self._send_json({"ok": True})
            return
        if route == "/api/download/start":
            report_id = str(body.get("report") or "").strip()
            items = body.get("items") or []
            options = body.get("options") or {}
            try:
                task = _start_download(report_id, items, options)
            except ValueError as exc:
                missing = not downloader.cli_status()["found"]
                self._send_json({"error": str(exc), "missing_cli": missing}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"task": task.id})
            return
        if route == "/api/download/cancel":
            task_id = str(body.get("task") or "")
            task = _download_task(task_id)
            if task is None:
                self._send_json({"error": "任务不存在"}, HTTPStatus.NOT_FOUND)
                return
            task.cancel.set()
            self._send_json({"ok": True})
            return
        self._send_json({"error": "未找到"}, HTTPStatus.NOT_FOUND)

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = unquote(parsed.path)
        if route.startswith("/api/report/"):
            report_id = route[len("/api/report/"):].strip("/")
            if not report_id or "/" in report_id or "\\" in report_id:
                self._send_json({"error": "非法报告 ID"}, HTTPStatus.BAD_REQUEST)
                return
            target = _safe_join(REPORTS_DIR, report_id)
            if target is None or not target.is_dir():
                self._send_json({"error": "报告不存在"}, HTTPStatus.NOT_FOUND)
                return
            import shutil
            shutil.rmtree(target, ignore_errors=True)
            self._send_json({"ok": True})
            return
        self._send_json({"error": "未找到"}, HTTPStatus.NOT_FOUND)


def _pick_port(host: str, preferred: int) -> int:
    for port in range(preferred, preferred + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((host, port))
            except OSError:
                continue
            return port
    raise RuntimeError("找不到可用端口")


def serve(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    actual = _pick_port(host, port)
    httpd = ThreadingHTTPServer((host, actual), Handler)
    httpd.daemon_threads = True
    url = f"http://{host}:{actual}/"
    print(f"音频假无损检测已启动：{url}")
    print("关闭这个窗口即结束服务。")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止服务…")
    finally:
        httpd.server_close()
