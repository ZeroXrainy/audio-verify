"""报告落盘：JSON、自包含 HTML、CSV 与频谱图。"""
from __future__ import annotations

import csv
import json
import secrets
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import fftools
from pipeline import Options
from verdict import ERROR, VERDICT_LABEL

LOSSY = "lossy"
LABELS = dict(VERDICT_LABEL)
LABELS[LOSSY] = "有损格式"


def new_report_id() -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{secrets.token_hex(3)}"


def summarize(results: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"total": len(results), "pass": 0, "suspect": 0, "fail": 0, "error": 0, "lossy": 0}
    for item in results:
        key = item.get("verdict", ERROR)
        if key in counts:
            counts[key] += 1
    return counts


def _format_khz(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if number <= 0:
        return ""
    return f"{number / 1000.0:.1f}k"


def render_spectrum(curve: dict[str, list[float]], target: Path, cut_hz: float) -> bool:
    """把降采样后的频谱曲线画成 PNG。失败时返回 False，不影响主流程。"""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return False
    freqs = curve.get("freqs") or []
    dbs = curve.get("db") or []
    if len(freqs) < 4 or len(freqs) != len(dbs):
        return False

    scale = 2
    width, height = 900, 300
    w, h = width * scale, height * scale
    margin_l, margin_r, margin_t, margin_b = 54, 16, 18, 30
    plot_w = w - margin_l - margin_r
    plot_h = h - margin_t - margin_b
    top_db, bottom_db = 6.0, -132.0
    nyq = max(freqs)

    image = Image.new("RGB", (w, h), (16, 17, 20))
    draw = ImageDraw.Draw(image)

    def font_of(size: int):
        try:
            return ImageFont.load_default(size=size)
        except Exception:  # noqa: BLE001
            return ImageFont.load_default()

    tiny = font_of(11 * scale)
    label = font_of(12 * scale)

    def x_of(freq: float) -> float:
        return margin_l + (freq / nyq) * plot_w if nyq else margin_l

    def y_of(db_value: float) -> float:
        ratio = (db_value - bottom_db) / (top_db - bottom_db)
        ratio = max(0.0, min(1.0, ratio))
        return margin_t + plot_h * (1.0 - ratio)

    # 网格
    tick_step = 5000 if nyq <= 50000 else 10000
    for tick in range(0, int(nyq) + 1, tick_step):
        x = x_of(float(tick))
        draw.line([(x, margin_t), (x, margin_t + plot_h)], fill=(38, 40, 46), width=scale)
        draw.text((x, margin_t + plot_h + 4 * scale), _format_khz(tick), fill=(120, 124, 132), font=tiny, anchor="ma")
    for db_value in range(-120, 1, 20):
        y = y_of(float(db_value))
        draw.line([(margin_l, y), (margin_l + plot_w, y)], fill=(30, 32, 38), width=scale)
        draw.text((margin_l - 6 * scale, y), str(db_value), fill=(120, 124, 132), font=tiny, anchor="rm")

    # 曲线面积与折线
    points = [(x_of(f), y_of(d)) for f, d in zip(freqs, dbs)]
    if points:
        base_y = margin_t + plot_h
        polygon = [(points[0][0], base_y)] + points + [(points[-1][0], base_y)]
        draw.polygon(polygon, fill=(24, 42, 38))
        draw.line(points, fill=(92, 214, 156), width=2 * scale, joint="curve")

    # 截止频率标记
    if cut_hz and 0 < cut_hz < nyq:
        cx = x_of(cut_hz)
        draw.line([(cx, margin_t), (cx, margin_t + plot_h)], fill=(232, 96, 92), width=2 * scale)
        draw.text(
            (min(cx + 5 * scale, w - 60 * scale), margin_t + 4 * scale),
            "cut " + _format_khz(cut_hz),
            fill=(232, 96, 92),
            font=label,
        )

    draw.text((margin_l + plot_w, 2 * scale), "dB rel. peak", fill=(120, 124, 132), font=tiny, anchor="ra")
    image = image.resize((width, height), Image.LANCZOS)
    target.parent.mkdir(parents=True, exist_ok=True)
    image.save(target, format="PNG", optimize=True)
    return True


CSV_HEADERS = [
    "文件名",
    "相对路径",
    "容器",
    "编码",
    "源类型",
    "声明采样率",
    "实际采样率",
    "声明位深",
    "有效位深",
    "声道",
    "比特率",
    "时长(秒)",
    "截止频率(Hz)",
    "截止比",
    "断崖(dB)",
    "死区差(dB)",
    "静音比",
    "判定",
    "置信度",
    "说明",
    "标签问题",
]


def _csv_row(item: dict[str, Any]) -> list[Any]:
    declared = item.get("declared") or {}
    metrics = item.get("metrics") or {}
    bitdepth = item.get("bitdepth") or {}
    return [
        item.get("name", ""),
        item.get("rel", ""),
        item.get("container", ""),
        item.get("codec", ""),
        {"lossless": "无损", "lossy": "有损"}.get(item.get("source_kind", ""), item.get("source_kind", "")),
        declared.get("sample_rate", ""),
        metrics.get("sample_rate", ""),
        declared.get("bits", ""),
        bitdepth.get("effective_bits", ""),
        declared.get("channels", ""),
        declared.get("bitrate", ""),
        round(float(declared.get("duration") or 0), 2) if declared.get("duration") else "",
        round(metrics.get("f_cut", 0), 1) if metrics else "",
        round(metrics.get("cut_ratio", 0), 4) if metrics else "",
        round(metrics.get("cliff_drop", 0), 1) if metrics else "",
        round(metrics.get("dead_gap", 0), 1) if metrics else "",
        round(metrics.get("dead_silence_ratio", 0), 3) if metrics else "",
        LABELS.get(item.get("verdict", ""), item.get("verdict", "")),
        item.get("confidence", ""),
        " | ".join(item.get("reasons") or []),
        " | ".join(item.get("tag_issues") or []),
    ]


def write_csv(results: list[dict[str, Any]], target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(CSV_HEADERS)
        for item in results:
            writer.writerow(_csv_row(item))


def write_report(
    report_dir: Path,
    report_id: str,
    root: Path,
    results: list[dict[str, Any]],
    options: Options,
    thresholds: Any,
    make_images: bool = True,
) -> dict[str, Any]:
    """写出一次分析的全部产物，返回报告头信息。"""
    report_dir.mkdir(parents=True, exist_ok=True)
    spectra_dir = report_dir / "spectra"

    for index, item in enumerate(results):
        curve = item.get("curve")
        item["spectrum"] = None
        if not curve or not make_images:
            continue
        name = f"f{index:05d}.png"
        target = spectra_dir / name
        metrics = item.get("metrics") or {}
        if render_spectrum(curve, target, float(metrics.get("f_cut") or 0.0)):
            item["spectrum"] = "spectra/" + name

    payload = {
        "id": report_id,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "root": str(root),
        "options": asdict(options),
        "thresholds": asdict(thresholds) if thresholds is not None else {},
        "summary": summarize(results),
        "files": results,
    }

    json_path = report_dir / "report.json"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    template = fftools._resource_dir() / "static" / "report.html"
    html = ""
    if template.is_file():
        html = template.read_text(encoding="utf-8")
    data_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    if "__REPORT_DATA__" in html:
        html = html.replace("__REPORT_DATA__", data_json)
    (report_dir / "report.html").write_text(html, encoding="utf-8")

    write_csv(results, report_dir / "report.csv")
    return payload


def list_reports(reports_dir: Path) -> list[dict[str, Any]]:
    """列出历史报告，按时间倒序。"""
    out: list[dict[str, Any]] = []
    if not reports_dir.is_dir():
        return out
    for entry in sorted(reports_dir.iterdir(), reverse=True):
        if not entry.is_dir():
            continue
        data_file = entry / "report.json"
        if not data_file.is_file():
            continue
        try:
            data = json.loads(data_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        out.append({
            "id": entry.name,
            "created_at": data.get("created_at", ""),
            "root": data.get("root", ""),
            "summary": data.get("summary", {}),
        })
    return out