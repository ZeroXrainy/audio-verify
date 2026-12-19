"""把报告里判定有问题的歌曲，交给 MusicDl 的 CLI 搜索并下载，产出对照报表。

这里只做三件事：按匹配度挑候选、按候选下载、把结果写成表。
判定逻辑仍然在 analysis / verdict 里，这个模块不碰频谱。
"""
from __future__ import annotations

import csv
import difflib
import json
import os
import re
import shutil
import threading
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import fftools

CLI_ENV = "AP_MUSICDL_CLI"
CLI_DIRNAME = "MusicDl"
CLI_NAME = "musicdl-cli.exe"

# 权重：曲长与歌名权重高，歌手与专辑权重低
W_DURATION = 40.0
W_TITLE = 35.0
W_ARTIST = 15.0
W_ALBUM = 10.0

AUTO_THRESHOLD = 60.0
DURATION_FREE = 2.0
DURATION_PENALTY = 4.0

LEVEL_LABEL = {"fail": "不合格", "suspect": "可疑", "pass": "合格", "lossy": "有损格式", "error": "解码失败"}


def find_cli() -> Path | None:
    """找 musicdl-cli.exe：环境变量 -> 程序目录下的 MusicDl/ -> PATH。"""
    env = os.environ.get(CLI_ENV, "").strip()
    if env:
        candidate = Path(env).expanduser()
        if candidate.is_file():
            return candidate
    root = fftools.app_root()
    for candidate in (root / CLI_DIRNAME / CLI_NAME, root.parent / CLI_DIRNAME / CLI_NAME):
        if candidate.is_file():
            return candidate
    found = shutil.which(CLI_NAME)
    return Path(found) if found else None


def cli_status() -> dict[str, Any]:
    cli = find_cli()
    return {
        "found": cli is not None,
        "path": str(cli) if cli else "",
        "hint": "" if cli else (
            "没找到 MusicDl 的 musicdl-cli.exe。把它放在程序目录下的 MusicDl 文件夹里，"
            "或设置环境变量 " + CLI_ENV + " 指向它。"
        ),
    }


def _decode(raw: bytes) -> str:
    for encoding in ("utf-8", "gbk", "utf-16"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _extract_json(text: str) -> dict[str, Any] | None:
    """CLI 可能夹带日志行，从后往前找第一个能解析的 JSON 对象。"""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    try:
        data = json.loads(text.strip())
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _call(cli: Path, args: list[str], timeout: float = 180.0) -> dict[str, Any]:
    proc = fftools.run([str(cli), *args], timeout=timeout)
    text = _decode(proc.stdout)
    if proc.returncode != 0:
        stderr = _decode(proc.stderr).strip()
        if "UnicodeEncodeError" in stderr or "'gbk' codec" in stderr:
            return {
                "ok": False,
                "error": "CLI 打印结果时编码失败（GBK 装不下歌名里的日文/特殊字符），"
                         "换用 UTF-8 版本的 musicdl-cli 即可",
            }
        message = stderr or text.strip() or ("CLI 返回码 " + str(proc.returncode))
        return {"ok": False, "error": message[:300]}
    data = _extract_json(text)
    if data is None:
        return {"ok": False, "error": "CLI 输出无法解析：" + text.strip()[:200]}
    return data


def search(cli: Path, title: str, artist: str = "", limit: int = 10, source: str = "") -> dict[str, Any]:
    args = ["search", "--title", title, "--limit", str(int(limit))]
    if artist:
        args += ["--artist", artist]
    if source:
        args += ["--source", source]
    return _call(cli, args)


def download(cli: Path, item: dict[str, Any], quality: str = "best",
             mode: str = "fallback", organize: str = "flat") -> dict[str, Any]:
    args = ["download", "--source", str(item.get("source") or ""), "--id", str(item.get("id") or "")]
    for key, flag in (("title", "--title"), ("artist", "--artist"), ("album", "--album")):
        value = item.get(key)
        if value:
            args += [flag, str(value)]
    if item.get("duration"):
        args += ["--duration", str(float(item["duration"]))]
    extra = item.get("extra")
    if extra:
        try:
            args += ["--extra", json.dumps(extra, ensure_ascii=False)]
        except (TypeError, ValueError):
            pass
    args += ["--quality", quality, "--mode", mode, "--organize", organize]
    return _call(cli, args, timeout=600.0)


_TRACK_NO = re.compile(r"^\s*(\d{1,3})[.\-\s]+")
_BRACKETS = re.compile(r"[（(\[【].*?[）)\]】]")


def _clean(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").strip()


def _norm(text: str, drop_brackets: bool = True) -> str:
    value = _clean(text).lower()
    if drop_brackets:
        value = _BRACKETS.sub(" ", value)
    value = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", value)
    return re.sub(r"\s+", "", value)


def _split_artists(text: str) -> list[str]:
    parts = re.split(r"\s*[_/、&＆]+\s*", _clean(text))
    return [p for p in (x.strip() for x in parts) if p]


def parse_track_name(filename: str) -> dict[str, str]:
    """从 歌手 - 歌名 (别名).flac 里拆出歌手与歌名，拆不出就整体当歌名。"""
    stem = Path(filename).stem
    stem = _TRACK_NO.sub("", stem)
    artist = ""
    title = stem
    if " - " in stem:
        head, tail = stem.split(" - ", 1)
        if head.strip() and tail.strip():
            artist, title = head.strip(), tail.strip()
    return {"artist": artist, "title": title, "raw": stem}


def _ratio(a: str, b: str) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def _artist_score(want: str, got: str) -> float:
    """歌手按集合重叠算，A _ B 对上 A/B 也能拿满分。"""
    want_set = {_norm(x) for x in _split_artists(want) if _norm(x)}
    got_set = {_norm(x) for x in _split_artists(got) if _norm(x)}
    if not want_set or not got_set:
        return 0.5
    if want_set & got_set:
        return 1.0
    best = 0.0
    for a in want_set:
        for b in got_set:
            if a in b or b in a:
                best = max(best, 0.85)
            else:
                best = max(best, _ratio(a, b) * 0.8)
    return best


def score_candidate(item: dict[str, Any], cand: dict[str, Any]) -> dict[str, Any]:
    """曲长、歌名、歌手、专辑四路打分，返回明细与总分。"""
    want_dur = float(item.get("duration") or 0)
    got_dur = float(cand.get("duration") or 0)
    if want_dur > 0 and got_dur > 0:
        diff = abs(want_dur - got_dur)
        if diff <= DURATION_FREE:
            dur_pts = W_DURATION
        else:
            dur_pts = max(0.0, W_DURATION - (diff - DURATION_FREE) * DURATION_PENALTY)
    else:
        diff = None
        dur_pts = W_DURATION * 0.5

    title_pts = W_TITLE * _ratio(_norm(item.get("title") or ""), _norm(cand.get("title") or ""))
    artist_pts = W_ARTIST * _artist_score(item.get("artist") or "", cand.get("artist") or "")

    want_album = item.get("album") or ""
    got_album = cand.get("album") or ""
    if want_album and got_album:
        album_pts = W_ALBUM * _ratio(_norm(want_album), _norm(got_album))
    else:
        album_pts = W_ALBUM * 0.5

    total = dur_pts + title_pts + artist_pts + album_pts
    return {
        "total": round(total, 1),
        "duration_diff": None if diff is None else round(diff, 1),
        "parts": {
            "duration": round(dur_pts, 1),
            "title": round(title_pts, 1),
            "artist": round(artist_pts, 1),
            "album": round(album_pts, 1),
        },
    }


def load_report(report_dir: Path) -> dict[str, Any]:
    data_file = report_dir / "report.json"
    if not data_file.is_file():
        raise FileNotFoundError("报告缺少 report.json：" + str(data_file))
    return json.loads(data_file.read_text(encoding="utf-8"))


def load_candidates(report_dir: Path, levels: list[str]) -> list[dict[str, Any]]:
    """把报告里指定判定档位的条目变成可下载的任务列表。"""
    payload = load_report(report_dir)
    wanted = {lv for lv in levels if lv}
    out: list[dict[str, Any]] = []
    for index, entry in enumerate(payload.get("files") or []):
        verdict = str(entry.get("verdict") or "")
        if wanted and verdict not in wanted:
            continue
        name = str(entry.get("name") or Path(str(entry.get("rel") or "")).name)
        parsed = parse_track_name(name)
        declared = entry.get("declared") or {}
        track = entry.get("track") or {}
        tag_title = str(track.get("title") or "").strip()
        tag_artist = str(track.get("artist") or "").strip()
        tag_album = str(track.get("album") or "").strip()
        if tag_title and tag_artist:
            basis = "标签"
        elif tag_title or tag_artist:
            basis = "标签+文件名"
        else:
            basis = "文件名"
        out.append({
            "index": index,
            "rel": str(entry.get("rel") or name),
            "name": name,
            "duration": float(declared.get("duration") or 0.0),
            "sample_rate": declared.get("sample_rate"),
            "bits": declared.get("bits"),
            "verdict": verdict,
            "verdict_label": LEVEL_LABEL.get(verdict, verdict),
            "artist": tag_artist or parsed["artist"],
            "title": tag_title or parsed["title"],
            "album": tag_album,
            "basis": basis,
            "file_artist": parsed["artist"],
            "file_title": parsed["title"],
        })
    return out


def pick_best(cli: Path, item: dict[str, Any], limit: int = 10,
              source: str = "", threshold: float = AUTO_THRESHOLD) -> dict[str, Any]:
    """搜索一条，返回候选、最佳项与是否达到阈值。"""
    title = item.get("title") or item.get("name") or ""
    artist = item.get("artist") or ""
    query = title + (" " + artist if artist else "")
    resp = search(cli, title, artist, limit, source)
    # 分开搜没结果时，把歌手并进关键词再试一次：平台对「歌名 歌手」这种整句更容易命中
    if resp.get("ok") and not (resp.get("items") or []) and artist:
        retry = search(cli, query.strip(), "", limit, source)
        if retry.get("ok") and (retry.get("items") or []):
            resp = retry
    if not resp.get("ok"):
        return {"ok": False, "error": str(resp.get("error") or "搜索失败"),
                "candidates": [], "best": None, "query": query}
    raw_items = resp.get("items") or []
    scored: list[dict[str, Any]] = []
    for cand in raw_items:
        scored.append({"candidate": cand, "score": score_candidate(item, cand)})
    scored.sort(key=lambda x: x["score"]["total"], reverse=True)
    best = scored[0] if scored else None
    accepted = best is not None and best["score"]["total"] >= threshold
    return {
        "ok": True,
        "error": "",
        "candidates": scored,
        "best": best,
        "accepted": accepted,
        "threshold": threshold,
        "query": query,
    }


def run(items: list[dict[str, Any]], options: dict[str, Any] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        cancel: threading.Event | None = None) -> dict[str, Any]:
    """逐条搜索、打分、下载，返回整体结果。"""
    options = options or {}
    cli = find_cli()
    if cli is None:
        raise RuntimeError(cli_status()["hint"])

    limit = int(options.get("limit", 10) or 10)
    source = str(options.get("source", "") or "")
    quality = str(options.get("quality", "lossless") or "lossless")
    # 默认不降级：拿不到无损就算失败，避免用有损音源去修假无损
    if options.get("mode"):
        mode = str(options["mode"])
    elif options.get("allow_fallback"):
        mode = "fallback"
    else:
        mode = "strict"
    organize = str(options.get("organize", "flat") or "flat")
    threshold = float(options.get("threshold", AUTO_THRESHOLD) or AUTO_THRESHOLD)
    do_download = bool(options.get("download", True))

    results: list[dict[str, Any]] = []
    started = time.time()

    def emit(event: dict[str, Any]) -> None:
        if on_event:
            on_event(event)

    for position, item in enumerate(items, start=1):
        if cancel is not None and cancel.is_set():
            break
        record: dict[str, Any] = {
            "item": item,
            "status": "pending",
            "error": "",
            "candidates": 0,
            "chosen": None,
            "score": None,
            "download": None,
        }
        emit({"type": "item", "phase": "start", "index": position, "total": len(items),
              "title": item.get("name") or item.get("rel")})
        try:
            found = pick_best(cli, item, limit, source, threshold)
            if not found["ok"]:
                record["status"] = "search_failed"
                record["error"] = found["error"]
            else:
                record["candidates"] = len(found["candidates"])
                if found["best"] is None:
                    record["status"] = "no_match"
                else:
                    record["chosen"] = found["best"]["candidate"]
                    record["score"] = found["best"]["score"]
                    if not found["accepted"]:
                        record["status"] = "low_score"
                    elif not do_download:
                        record["status"] = "matched"
                    else:
                        emit({"type": "item", "phase": "downloading", "index": position,
                              "total": len(items), "title": record["chosen"].get("title")})
                        downloaded = download(cli, record["chosen"], quality, mode, organize)
                        record["download"] = downloaded
                        if downloaded.get("ok"):
                            record["status"] = "downloaded"
                        else:
                            record["status"] = "download_failed"
                            record["error"] = str(downloaded.get("error") or "下载失败")
        except Exception as exc:  # noqa: BLE001
            record["status"] = "error"
            record["error"] = str(exc)
        results.append(record)
        emit({"type": "item", "phase": "done", "index": position, "total": len(items),
              "status": record["status"],
              "score": record["score"]["total"] if record["score"] else None,
              "title": (record["chosen"] or {}).get("title") or item.get("name")})

    # 中途停止时，没轮到的条目补成「未处理」，否则报表的合计和表格行数会对不上
    for item in items[len(results):]:
        results.append({
            "item": item,
            "status": "pending",
            "error": "",
            "candidates": 0,
            "chosen": None,
            "score": None,
            "download": None,
        })

    processed = sum(1 for r in results if r["status"] != "pending")
    summary: dict[str, Any] = {
        "total": len(items),
        "processed": processed,
        "elapsed": round(time.time() - started, 1),
    }
    for key in ("downloaded", "download_failed", "low_score", "no_match",
                "search_failed", "error", "matched", "pending"):
        summary[key] = sum(1 for r in results if r["status"] == key)
    return {
        "ok": True,
        "options": {"limit": limit, "source": source, "quality": quality, "mode": mode,
                    "organize": organize, "threshold": threshold, "download": do_download},
        "summary": summary,
        "results": results,
    }


STATUS_LABEL = {
    "downloaded": "已下载",
    "matched": "已匹配",
    "low_score": "分数不足",
    "no_match": "无结果",
    "search_failed": "搜索失败",
    "download_failed": "下载失败",
    "error": "出错",
    "pending": "未处理",
}
STATUS_CLASS = {
    "downloaded": "ok",
    "matched": "ok",
    "pending": "",
    "low_score": "warn",
    "no_match": "warn",
    "search_failed": "bad",
    "download_failed": "bad",
    "error": "bad",
}


def _fmt_seconds(value: Any) -> str:
    try:
        sec = float(value)
    except (TypeError, ValueError):
        return "—"
    if sec <= 0:
        return "—"
    return str(int(sec // 60)) + ":" + str(int(sec % 60)).zfill(2)


def _esc(text: Any) -> str:
    return (str(text if text is not None else "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


CSV_HEADERS = ["原文件", "原时长", "判定", "状态", "搜索依据", "搜索歌名", "搜索歌手", "候选数",
               "选中平台", "选中歌名", "选中歌手", "选中专辑", "选中时长",
               "曲长分", "歌名分", "歌手分", "专辑分", "总分", "音质", "落盘路径", "说明"]


def write_csv(payload: dict[str, Any], target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(CSV_HEADERS)
        for record in payload.get("results") or []:
            item = record.get("item") or {}
            chosen = record.get("chosen") or {}
            score = record.get("score") or {}
            parts = score.get("parts") or {}
            dl = record.get("download") or {}
            writer.writerow([
                item.get("rel", ""),
                _fmt_seconds(item.get("duration")),
                item.get("verdict_label", ""),
                STATUS_LABEL.get(record.get("status"), record.get("status", "")),
                item.get("basis", ""),
                item.get("title", ""),
                item.get("artist", ""),
                record.get("candidates", 0),
                chosen.get("platform") or chosen.get("source", ""),
                chosen.get("title", ""),
                chosen.get("artist", ""),
                chosen.get("album", ""),
                _fmt_seconds(chosen.get("duration")),
                parts.get("duration", ""),
                parts.get("title", ""),
                parts.get("artist", ""),
                parts.get("album", ""),
                score.get("total", ""),
                dl.get("quality", ""),
                dl.get("path", ""),
                record.get("error", ""),
            ])


def render_html(payload: dict[str, Any], report_id: str, source_report: str) -> str:
    summary = payload.get("summary") or {}
    pending = str(summary.get("pending", 0))
    rows: list[str] = []
    for record in payload.get("results") or []:
        item = record.get("item") or {}
        chosen = record.get("chosen") or {}
        score = record.get("score") or {}
        parts = score.get("parts") or {}
        status = str(record.get("status") or "")
        cls = STATUS_CLASS.get(status, "")
        dl = record.get("download") or {}
        rows.append(
            "<tr>"
            "<td class='file'><div>" + _esc(item.get("name")) + "</div>"
            "<div class='sub'>" + _esc(item.get("verdict_label")) + " · " + _fmt_seconds(item.get("duration")) + "</div></td>"
            "<td class='query'><div>" + _esc(item.get("title")) + "</div>"
            "<div class='sub'>" + _esc(item.get("artist") or "（无歌手）")
            + ("　·　" + _esc(item.get("basis")) if item.get("basis") else "") + "</div></td>"
            "<td><div>" + _esc(chosen.get("title") or "—") + "</div>"
            "<div class='sub'>" + _esc(chosen.get("artist") or "") + "</div>"
            "<div class='sub'>" + _esc(chosen.get("platform") or chosen.get("source") or "") + " · "
            + _fmt_seconds(chosen.get("duration")) + "</div></td>"
            "<td class='score'><b>" + str(score.get("total", "—")) + "</b>"
            "<div class='sub'>" + str(parts.get("duration", 0)) + " / " + str(parts.get("title", 0)) + " / "
            + str(parts.get("artist", 0)) + " / " + str(parts.get("album", 0)) + "</div></td>"
            "<td class='" + cls + "'>" + _esc(STATUS_LABEL.get(status, status)) + "</td>"
            "<td class='path'>" + _esc(dl.get("path") or "") + "</td>"
            "</tr>"
        )
    if not rows:
        rows.append("<tr><td colspan='6' class='empty'>没有记录</td></tr>")

    options = payload.get("options") or {}
    total = str(summary.get("total", 0))
    done_ok = str(summary.get("downloaded", 0))
    not_matched = str(summary.get("low_score", 0) + summary.get("no_match", 0))
    failed = str(summary.get("download_failed", 0) + summary.get("search_failed", 0) + summary.get("error", 0))
    elapsed = str(summary.get("elapsed", 0))

    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<title>修复下载报告 · " + _esc(report_id) + "</title><style>"
        ":root{color-scheme:dark}*{box-sizing:border-box}"
        "body{margin:0;background:#0f1014;color:#e6e8ee;font:14px/1.55 'Segoe UI','Microsoft YaHei',system-ui,sans-serif}"
        "header{padding:20px 24px;border-bottom:1px solid #23262f;background:#14161c}"
        "h1{margin:0 0 6px;font-size:19px;font-weight:600}"
        ".sub{color:#8b90a0;font-size:12px}"
        ".wrap{padding:18px 24px 40px;overflow:auto}"
        ".stats{display:flex;gap:10px;flex-wrap:wrap;margin:0 0 16px}"
        ".stat{background:#171a21;border:1px solid #23262f;border-radius:8px;padding:9px 14px;min-width:104px}"
        ".stat b{display:block;font-size:19px;line-height:1.2}.stat span{color:#8b90a0;font-size:12px}"
        "table{width:100%;border-collapse:collapse;min-width:1000px}"
        "th,td{padding:9px 10px;text-align:left;vertical-align:top;border-bottom:1px solid #1e2129}"
        "th{position:sticky;top:0;background:#161922;color:#a9aec0;font-weight:600;font-size:12px;z-index:1}"
        "tr:hover td{background:#14171e}"
        "td.file div:first-child{max-width:280px;word-break:break-all}"
        "td.query{max-width:220px;word-break:break-all}"
        "td.score b{font-size:16px}"
        "td.path{max-width:300px;word-break:break-all;color:#8b90a0;font-size:12px}"
        ".ok{color:#5cd49c}.warn{color:#f0b955}.bad{color:#f06a66}"
        ".empty{text-align:center;color:#8b90a0;padding:28px}"
        "</style></head><body>"
        "<header><div class='sub'>来源报告：" + _esc(source_report) + " · 生成于 "
        + datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "</div>"
        "<h1>修复下载报告</h1><div class='sub'>阈值 " + str(options.get("threshold", AUTO_THRESHOLD))
        + " 分 · 搜索上限 " + str(options.get("limit", 10)) + " 条 · 音质 "
        + _esc(options.get("quality", "best")) + " · 模式 " + _esc(options.get("mode", "fallback"))
        + "</div></header><div class='wrap'><div class='stats'>"
        "<div class='stat'><b>" + total + "</b><span>共处理</span></div>"
        "<div class='stat'><b class='ok'>" + done_ok + "</b><span>已下载</span></div>"
        "<div class='stat'><b class='warn'>" + not_matched + "</b><span>未匹配</span></div>"
        "<div class='stat'><b class='bad'>" + failed + "</b><span>失败</span></div>"
        "<div class='stat'><b>" + pending + "</b><span>未处理</span></div>"
        "<div class='stat'><b>" + elapsed + "s</b><span>耗时</span></div>"
        "</div><table><thead><tr><th>原文件</th><th>搜索词</th><th>选中候选</th>"
        "<th>匹配分（曲长/歌名/歌手/专辑）</th><th>状态</th><th>落盘路径</th></tr></thead><tbody>"
        + "".join(rows) +
        "</tbody></table></div></body></html>"
    )


def write_report(report_dir: Path, payload: dict[str, Any], report_id: str, source_report: str) -> Path:
    """写一份自包含 HTML 报表与 CSV，返回 HTML 路径。"""
    out_dir = report_dir / "download"
    out_dir.mkdir(parents=True, exist_ok=True)
    write_csv(payload, out_dir / "report.csv")
    target = out_dir / "report.html"
    target.write_text(render_html(payload, report_id, source_report), encoding="utf-8")
    return target
