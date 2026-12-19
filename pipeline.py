"""扫描目录、调度分析、读写缓存。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import numpy as np

import analysis
import fftools
import metainfo
import verdict

DEFAULT_EXTS = (
    ".flac", ".wav", ".ape", ".alac", ".m4a", ".aiff", ".aif", ".wv",
    ".dsf", ".dff", ".tta", ".mp3", ".ogg", ".opus", ".aac", ".wma",
)

LOSSY_CODECS = {
    "mp3", "mp2", "aac", "vorbis", "opus", "wmav1", "wmav2", "wmapro",
    "ac3", "eac3", "dts", "atrac3", "atrac3p", "cook", "mp1",
}

SKIP_DIRS = {".trash", "reports", "cache", "__pycache__", "@eaDir", ".git"}

ALGO_VERSION = "4"
N_FFT = 8192
HOP = 2048
CURVE_POINTS = 256


@dataclass
class Options:
    strictness: str = "standard"
    workers: int = 4
    segments: int = 6
    segment_sec: float = 5.0
    detect_hires: bool = True
    detect_depth: bool = True
    detect_stereo: bool = True
    use_cache: bool = True
    recursive: bool = True
    spectral_mode: str = "flagged"

    def cache_key(self) -> str:
        payload = json.dumps(
            {
                "algo": ALGO_VERSION,
                "strictness": self.strictness,
                "segments": self.segments,
                "segment_sec": self.segment_sec,
                "detect_hires": self.detect_hires,
                "detect_depth": self.detect_depth,
                "detect_stereo": self.detect_stereo,
                "spectral_mode": self.spectral_mode,
            },
            sort_keys=True,
        )
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def scan_files(root: Path, opts: Options) -> list[Path]:
    """按扩展名收集文件，跳过报告目录与回收站。"""
    found: list[Path] = []
    if not root.exists():
        return found
    if root.is_file():
        return [root] if root.suffix.lower() in DEFAULT_EXTS else []
    walker = root.rglob("*") if opts.recursive else root.glob("*")
    for item in walker:
        try:
            if not item.is_file():
                continue
        except OSError:
            continue
        if item.suffix.lower() not in DEFAULT_EXTS:
            continue
        if any(part in SKIP_DIRS for part in item.parts):
            continue
        found.append(item)
    found.sort(key=lambda p: str(p).lower())
    return found


def _downsample_curve(db: np.ndarray, freqs: np.ndarray, points: int = CURVE_POINTS) -> dict[str, list[float]]:
    n = len(db)
    if n == 0:
        return {"freqs": [], "db": []}
    # 相对最强点归一化，画图时纵轴才有意义
    peak = float(np.max(db))
    edges = np.linspace(0, n, points + 1).astype(int)
    fs: list[float] = []
    ds: list[float] = []
    for i in range(points):
        a, b = edges[i], edges[i + 1]
        if b <= a:
            continue
        fs.append(float(freqs[a:b].mean()))
        ds.append(float(np.median(db[a:b])) - peak)
    return {"freqs": fs, "db": ds}


def _empty_result(path: Path, root: Path, meta: dict[str, Any] | None, message: str) -> dict[str, Any]:
    rel = ""
    try:
        rel = str(path.relative_to(root))
    except ValueError:
        rel = path.name
    return {
        "path": str(path),
        "rel": rel,
        "name": path.name,
        "container": (meta or {}).get("container", path.suffix.lstrip(".").lower()),
        "codec": (meta or {}).get("codec", ""),
        "source_kind": "unknown",
        "declared": (meta or {}).get("declared", {}),
        "track": (meta or {}).get("track", {}) or {},
        "metrics": None,
        "bitdepth": None,
        "stereo": None,
        "verdict": verdict.ERROR,
        "score": 0.0,
        "confidence": 0,
        "reasons": [message],
        "tag_issues": (meta or {}).get("tag_issues", []),
        "curve": None,
        "elapsed": 0.0,
    }


def analyze_file(path: Path, root: Path, opts: Options, t: analysis.Thresholds) -> dict[str, Any]:
    started = time.time()
    try:
        meta = metainfo.collect(path)
    except Exception as exc:  # noqa: BLE001
        return _empty_result(path, root, None, "读取元数据失败：" + str(exc))

    probe = meta.get("probe", {}) or {}
    if not probe.get("ok"):
        return _empty_result(path, root, meta, probe.get("error") or "无法解析音频流")

    if meta["codec"] in LOSSY_CODECS:
        rel = str(path.relative_to(root)) if path != root else path.name
        result = _empty_result(path, root, meta, "源文件本身是有损格式")
        result["verdict"] = "lossy"
        result["source_kind"] = "lossy"
        result["reasons"] = ["源文件本身是有损格式，不做假无损判定"]
        result["elapsed"] = round(time.time() - started, 3)
        return result

    declared = meta.get("declared", {}) or {}
    sample_rate = int(declared.get("sample_rate") or 0)
    channels = int(declared.get("channels") or 2)
    duration = float(declared.get("duration") or 0.0)

    if sample_rate <= 0:
        return _empty_result(path, root, meta, "读不到采样率")

    segments = analysis.plan_segments(duration, opts.segments, opts.segment_sec)
    if not segments:
        return _empty_result(path, root, meta, "时长异常，无法取分析段")

    dec_channels = 2 if channels >= 2 else 1
    dbs: list[np.ndarray] = []
    bitdepth: dict[str, Any] = {}
    stereo: dict[str, Any] = {}
    first = True
    decode_error = ""

    for seg in segments:
        try:
            data, _ = fftools.decode_segment(
                path, seg.start, seg.duration,
                channels=dec_channels, sample_rate=sample_rate,
            )
        except Exception as exc:  # noqa: BLE001
            decode_error = str(exc)
            continue
        if data is None or data.size == 0:
            continue
        floats = data.astype(np.float64) / 2147483648.0
        if first:
            bitdepth = analysis.detect_bit_depth(data, int(declared.get("bits") or 0))
            stereo = analysis.detect_fake_stereo(floats, channels)
            first = False
        mono = floats.mean(axis=1) if floats.ndim == 2 else floats
        psd = analysis.power_spectrum(mono, N_FFT, HOP)
        dbs.append(10.0 * np.log10(psd + 1e-24))

    if not dbs:
        return _empty_result(path, root, meta, decode_error or "解码没有拿到任何音频数据")

    freqs = np.fft.rfftfreq(N_FFT, 1.0 / sample_rate)
    db = np.median(np.stack(dbs, axis=0), axis=0)
    metrics = analysis.compute_metrics(db, freqs, sample_rate, t)

    judged = verdict.judge(
        meta, metrics, bitdepth, stereo, t,
        {
            "detect_hires": opts.detect_hires,
            "detect_depth": opts.detect_depth,
            "detect_stereo": opts.detect_stereo,
        },
    )

    want_curve = opts.spectral_mode == "all" or (
        opts.spectral_mode == "flagged" and judged["verdict"] in (verdict.FAIL, verdict.SUSPECT)
    )
    curve = _downsample_curve(db, freqs) if want_curve else None

    try:
        rel = str(path.relative_to(root))
    except ValueError:
        rel = path.name

    return {
        "path": str(path),
        "rel": rel,
        "name": path.name,
        "container": meta.get("container", ""),
        "codec": meta.get("codec", ""),
        "source_kind": "lossless",
        "declared": declared,
        "track": meta.get("track", {}) or {},
        "metrics": metrics.to_dict(),
        "bitdepth": bitdepth,
        "stereo": stereo,
        "verdict": judged["verdict"],
        "score": judged["score"],
        "confidence": judged["confidence"],
        "reasons": judged["reasons"],
        "tag_issues": judged["tag_issues"],
        "curve": curve,
        "elapsed": round(time.time() - started, 3),
    }


class Cache:
    """以 路径 + 修改时间 + 大小 + 选项指纹 为键的结果缓存。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS analysis ("
                " path TEXT NOT NULL,"
                " mtime REAL NOT NULL,"
                " size INTEGER NOT NULL,"
                " opt_key TEXT NOT NULL,"
                " result TEXT NOT NULL,"
                " PRIMARY KEY (path, opt_key))"
            )
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def get(self, path: Path, opt_key: str) -> dict[str, Any] | None:
        try:
            stat = path.stat()
        except OSError:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT mtime, size, result FROM analysis WHERE path=? AND opt_key=?",
                (str(path), opt_key),
            ).fetchone()
        if not row:
            return None
        mtime, size, payload = row
        if abs(float(mtime) - stat.st_mtime) > 1e-6 or int(size) != stat.st_size:
            return None
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            return None

    def put(self, path: Path, opt_key: str, result: dict[str, Any]) -> None:
        try:
            stat = path.stat()
        except OSError:
            return
        payload = json.dumps(result, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO analysis (path, mtime, size, opt_key, result)"
                " VALUES (?, ?, ?, ?, ?)",
                (str(path), stat.st_mtime, stat.st_size, opt_key, payload),
            )
            conn.commit()

    def clear(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM analysis")
            conn.commit()


@dataclass
class Progress:
    total: int = 0
    done: int = 0
    current: str = ""
    stage: str = "idle"
    errors: int = 0


def run_analysis(
    root: Path,
    opts: Options,
    cache: Cache | None,
    on_progress: Callable[[Progress], None] | None = None,
    cancel: threading.Event | None = None,
) -> list[dict[str, Any]]:
    """跑完整个目录，返回逐文件结果。"""
    files = scan_files(root, opts)
    t = analysis.Thresholds.for_level(opts.strictness)
    opt_key = opts.cache_key()
    progress = Progress(total=len(files), stage="running")
    results: list[dict[str, Any]] = [None] * len(files)  # type: ignore[list-item]
    pending: list[tuple[int, Path]] = []

    def emit() -> None:
        if on_progress:
            on_progress(progress)

    emit()
    for index, path in enumerate(files):
        if cancel is not None and cancel.is_set():
            progress.stage = "cancelled"
            emit()
            break
        cached = cache.get(path, opt_key) if (cache and opts.use_cache) else None
        # 旧版缓存没有 track 字段，直接判失效，让这条重新分析一次
        if cached is not None and "track" not in cached:
            cached = None
        if cached is not None:
            results[index] = cached
            progress.done += 1
            progress.current = path.name
            emit()
        else:
            pending.append((index, path))

    if pending and progress.stage != "cancelled":
        workers = max(1, min(16, int(opts.workers)))
        pool = ThreadPoolExecutor(max_workers=workers)
        futures = {
            pool.submit(analyze_file, path, root, opts, t): index
            for index, path in pending
        }
        try:
            for future in as_completed(futures):
                index = futures[future]
                path = files[index]
                if cancel is not None and cancel.is_set():
                    progress.stage = "cancelled"
                    for pending_future in futures:
                        pending_future.cancel()
                    emit()
                    break
                try:
                    item = future.result()
                except Exception as exc:  # noqa: BLE001
                    item = _empty_result(path, root, None, "分析异常：" + str(exc))
                results[index] = item
                if item["verdict"] == verdict.ERROR:
                    progress.errors += 1
                if cache is not None and opts.use_cache and item["verdict"] != verdict.ERROR:
                    cache.put(path, opt_key, item)
                progress.done += 1
                progress.current = path.name
                emit()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    if progress.stage != "cancelled":
        progress.stage = "done"
    emit()
    return [r for r in results if r is not None]
