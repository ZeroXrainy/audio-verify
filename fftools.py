"""ffmpeg / ffprobe 的定位、调用与许可证自检。

查找顺序：环境变量 AP_BIN_DIR -> 程序同级的 bin/ -> 源码目录的 bin/ -> 系统 PATH。
任何一步失败都抛 ToolMissing，不做静默降级。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class ToolMissing(RuntimeError):
    """找不到 ffmpeg / ffprobe 时抛出。"""


def app_root() -> Path:
    """返回程序根目录，打包后指向 exe 所在目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _resource_dir() -> Path:
    """静态资源目录：打包后是 _MEIPASS，源码时是项目目录。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent


def _candidate_dirs() -> list[Path]:
    dirs: list[Path] = []
    env = os.environ.get("AP_BIN_DIR", "").strip()
    if env:
        dirs.append(Path(env))
    dirs.append(app_root() / "bin")
    dirs.append(_resource_dir() / "bin")
    return dirs


def find_tool(name: str) -> str | None:
    exe = name + (".exe" if os.name == "nt" else "")
    for d in _candidate_dirs():
        cand = d / exe
        if cand.is_file():
            return str(cand)
    found = shutil.which(name)
    return found


FFMPEG = find_tool("ffmpeg")
FFPROBE = find_tool("ffprobe")


def require_tools() -> None:
    missing = []
    if not FFMPEG:
        missing.append("ffmpeg")
    if not FFPROBE:
        missing.append("ffprobe")
    if missing:
        raise ToolMissing(
            "找不到 " + "、".join(missing) + 
            "。请把它们放进程序目录下的 bin/ 文件夹，"
            "或加入系统 PATH，或设置环境变量 AP_BIN_DIR 指向所在目录。",
        )


def run(args: list[str], timeout: float = 180.0) -> subprocess.CompletedProcess[bytes]:
    """运行外部命令并捕获字节输出，Windows 下不弹黑框。"""
    return subprocess.run(
        args,
        capture_output=True,
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )


def detect_license() -> dict[str, str]:
    """读取 ffmpeg 自身打印的构建配置，判断其许可证类别。"""
    info: dict[str, str] = {
        "version": "",
        "configuration": "",
        "license": "unknown",
        "path": FFMPEG or "",
    }
    if not FFMPEG:
        return info
    try:
        proc = run([FFMPEG, "-hide_banner", "-version"], timeout=20)
    except Exception as exc:  # noqa: BLE001
        info["license"] = "error: " + str(exc)
        return info
    text = proc.stdout.decode("utf-8", "replace")
    lines = text.splitlines()
    if lines:
        info["version"] = lines[0].strip()
    for line in lines:
        if line.strip().startswith("configuration:"):
            info["configuration"] = line.strip()
            break
    cfg = info["configuration"]
    if "--enable-nonfree" in cfg:
        info["license"] = "nonfree"
    elif "--enable-gpl" in cfg:
        info["license"] = "GPL"
    elif cfg:
        info["license"] = "LGPL"
    return info


def probe(path: str | Path) -> dict[str, Any]:
    """用 ffprobe 读取容器与音频流参数。"""
    require_tools()
    proc = run(
        [
            FFPROBE, "-hide_banner", "-v", "error",
            "-print_format", "json",
            "-show_format", "-show_streams",
            str(path),
        ],
        timeout=90,
    )
    if proc.returncode != 0:
        msg = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(msg or "ffprobe 返回非零退出码")
    try:
        return json.loads(proc.stdout.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError("ffprobe 输出无法解析：" + str(exc)) from exc


def first_audio_stream(probed: dict[str, Any]) -> dict[str, Any]:
    for st in probed.get("streams", []):
        if st.get("codec_type") == "audio":
            return st
    return {}


def decode_segment(
    path: str | Path,
    start: float,
    duration: float,
    channels: int = 2,
    sample_rate: int | None = None,
) -> tuple[np.ndarray, int]:
    """解码一段音频为 32 位有符号整数 PCM。

    返回 (samples, sample_rate)，samples 形状为 (帧数, 声道数)。
    刻意用整数而不是 float32：低位的零值分布能反映原始有效位深。
    """
    require_tools()
    channels = max(1, min(2, int(channels)))
    args = [
        FFMPEG, "-hide_banner", "-nostdin", "-v", "error",
        "-ss", f"{max(0.0, start):.3f}",
        "-t", f"{max(0.0, duration):.3f}",
        "-i", str(path),
        "-map", "0:a:0", "-vn", "-sn", "-dn",
        "-f", "s32le", "-acodec", "pcm_s32le",
        "-ac", str(channels),
    ]
    if sample_rate:
        args += ["-ar", str(int(sample_rate))]
    args += ["-"]
    proc = run(args, timeout=300)
    if proc.returncode != 0:
        msg = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(msg or "ffmpeg 解码失败")
    raw = proc.stdout
    if not raw:
        return np.zeros((0, channels), dtype=np.int32), int(sample_rate or 0)
    data = np.frombuffer(raw, dtype="<i4")
    usable = (len(data) // channels) * channels
    data = data[:usable].reshape(-1, channels)
    return data.astype(np.int32, copy=False), int(sample_rate or 0)


def system_status() -> dict[str, Any]:
    """给界面用的环境自检信息。"""
    lic = detect_license()
    return {
        "ffmpeg": FFMPEG,
        "ffprobe": FFPROBE,
        "ready": bool(FFMPEG and FFPROBE),
        "license": lic["license"],
        "version": lic["version"],
        "license_warning": lic["license"] in ("GPL", "nonfree"),
    }