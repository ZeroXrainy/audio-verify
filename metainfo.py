"""容器与标签读取：ffprobe 拿真实流参数，mutagen 拿标签文本。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import fftools

# 无损容器里出现这些字样，说明大概率是拿有损文件转的
LOSSY_HINTS = ("lame", "fhg", "fraunhofer", "gogo", "helix", "shine")

LOSSLESS_FORMATS = {
    "flac", "alac", "ape", "wavpack", "wv", "wav", "aiff", "aif", "dsf", "dff", "tta",
}


def _num(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> int | None:
    v = _num(value)
    return int(v) if v is not None else None


def _iter_tag_values(tags: Any):
    if tags is None:
        return
    try:
        keys = list(tags.keys())
    except Exception:  # noqa: BLE001
        return
    for key in keys:
        try:
            value = tags.get(key)
        except Exception:  # noqa: BLE001
            continue
        values = value if isinstance(value, list) else [value]
        for item in values:
            try:
                text = str(item)
            except Exception:  # noqa: BLE001
                continue
            if text:
                yield str(key), text


def read_mutagen(path: str | Path) -> dict[str, Any]:
    out: dict[str, Any] = {
        "available": False,
        "sample_rate": None,
        "bits": None,
        "channels": None,
        "bitrate": None,
        "duration": None,
        "tags": {},
        "encoder_text": "",
    }
    try:
        from mutagen import File as MutagenFile
    except ImportError:
        return out
    try:
        handle = MutagenFile(str(path))
    except Exception:  # noqa: BLE001
        return out
    if handle is None:
        return out
    out["available"] = True
    info = getattr(handle, "info", None)
    if info is not None:
        out["sample_rate"] = _int(getattr(info, "sample_rate", None))
        out["bits"] = _int(getattr(info, "bits_per_sample", None))
        out["channels"] = _int(getattr(info, "channels", None))
        out["bitrate"] = _int(getattr(info, "bitrate", None))
        out["duration"] = _num(getattr(info, "length", None))
    collected: dict[str, str] = {}
    for key, value in _iter_tag_values(getattr(handle, "tags", None)):
        collected.setdefault(key, value)
    out["tags"] = collected
    blobs = " ".join(collected.values()).lower()
    extra = " ".join(
        str(getattr(info, attr, "") or "")
        for attr in ("encoder_info", "encoder_settings", "codec")
    ).lower()
    out["encoder_text"] = (blobs + " " + extra).strip()
    return out


def read_probe(path: str | Path) -> dict[str, Any]:
    """ffprobe 的结论，失败时返回空壳而不是抛异常。"""
    out: dict[str, Any] = {
        "ok": False,
        "format_name": "",
        "codec": "",
        "sample_rate": None,
        "bits": None,
        "channels": None,
        "bitrate": None,
        "duration": None,
        "error": "",
    }
    try:
        probed = fftools.probe(path)
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)
        return out
    stream = fftools.first_audio_stream(probed)
    if not stream:
        out["error"] = "文件里没有音频流"
        return out
    fmt = probed.get("format", {}) or {}
    out["ok"] = True
    out["format_name"] = str(fmt.get("format_name", ""))
    out["codec"] = str(stream.get("codec_name", ""))
    out["sample_rate"] = _int(stream.get("sample_rate"))
    bits = stream.get("bits_per_raw_sample") or stream.get("bits_per_sample")
    bits_int = _int(bits)
    out["bits"] = bits_int if bits_int and bits_int > 0 else None
    out["channels"] = _int(stream.get("channels"))
    out["bitrate"] = _int(stream.get("bit_rate")) or _int(fmt.get("bit_rate"))
    out["duration"] = _num(stream.get("duration")) or _num(fmt.get("duration"))
    return out


def pick_track_tags(tags: dict[str, Any]) -> dict[str, str]:
    """从容器标签里取歌名/歌手/专辑，兼容 Vorbis、ID3、MP4 几套键名。"""
    lowered: dict[str, str] = {}
    for key, value in (tags or {}).items():
        try:
            text = str(value).strip()
        except Exception:  # noqa: BLE001
            continue
        if key and text:
            lowered.setdefault(str(key).lower(), text)

    def pick(*names: str) -> str:
        for name in names:
            value = lowered.get(name.lower(), "")
            if value:
                return value
        return ""

    return {
        "title": pick("title", "tit2", "tt2", "©nam", "songname", "tracktitle"),
        "artist": pick("artist", "tpe1", "©art", "author", "performer", "albumartist"),
        "album": pick("album", "talb", "©alb", "albumtitle"),
    }


def collect(path: str | Path) -> dict[str, Any]:
    """合并两路信息，产出统一的元数据视图。"""
    p = Path(path)
    probe = read_probe(p)
    muta = read_mutagen(p)
    suffix = p.suffix.lower().lstrip(".")
    container = (probe["format_name"].split(",")[0] or suffix).strip().lower()
    codec = (probe["codec"] or suffix).lower()

    declared = {
        "sample_rate": probe["sample_rate"] or muta["sample_rate"],
        "bits": probe["bits"] or muta["bits"],
        "channels": probe["channels"] or muta["channels"],
        "bitrate": probe["bitrate"] or muta["bitrate"],
        "duration": probe["duration"] or muta["duration"],
    }

    issues: list[str] = []
    if not probe["ok"]:
        issues.append("ffprobe 无法解析：" + (probe["error"] or "未知原因"))
    if probe["ok"] and muta["available"]:
        for field, label in (("sample_rate", "采样率"), ("channels", "声道数"), ("bits", "位深")):
            a, b = probe[field], muta[field]
            if a and b and a != b:
                issues.append(f"{label}不一致：ffprobe {a}，mutagen {b}")

    lossy_hint = ""
    if container in LOSSLESS_FORMATS or suffix in LOSSLESS_FORMATS:
        text = muta.get("encoder_text", "")
        for hint in LOSSY_HINTS:
            if hint in text:
                lossy_hint = hint.upper()
                break
    if lossy_hint:
        issues.append("无损容器内出现有损编码器标记：" + lossy_hint)

    return {
        "path": str(p),
        "name": p.name,
        "suffix": suffix,
        "container": container,
        "codec": codec,
        "is_dsd": codec.startswith("dsd") or suffix in ("dsf", "dff"),
        "declared": declared,
        "track": pick_track_tags(muta.get("tags") or {}),
        "mutagen": {k: v for k, v in muta.items() if k != "encoder_text"},
        "probe": probe,
        "lossy_hint": lossy_hint,
        "tag_issues": issues,
    }
