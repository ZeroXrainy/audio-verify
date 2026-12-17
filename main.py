"""音频假无损检测：默认启动本地 Web 界面，加 --cli 走终端模式。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import fftools
import pipeline
import reporter
from analysis import Thresholds

APP_TITLE = "音频假无损检测"


def _print_banner() -> None:
    status = fftools.system_status()
    print(f"== {APP_TITLE} ==")
    if not status["ready"]:
        print("找不到 ffmpeg / ffprobe，请把它们放进程序目录下的 bin/ 文件夹。")
        print("当前查找位置：", fftools.app_root() / "bin")
        return
    print(f"ffmpeg：{status['ffmpeg']}")
    print(f"版本　：{status['version']}")
    print(f"许可　：{status['license']}")
    if status["license_warning"]:
        print("提示　：当前 ffmpeg 为 GPL/nonfree 构建，分发前请换成 LGPL 版。")


def run_web(args: argparse.Namespace) -> int:
    import webui

    _print_banner()
    webui.serve(port=args.port, open_browser=not args.no_browser)
    return 0


def run_cli(args: argparse.Namespace) -> int:
    _print_banner()
    root = Path(args.path).expanduser()
    if not root.exists():
        print(f"路径不存在：{root}")
        return 2

    try:
        from rich.console import Console
        from rich.table import Table
        has_rich = True
    except ImportError:
        Console = None  # type: ignore[assignment]
        Table = None  # type: ignore[assignment]
        has_rich = False

    opts = pipeline.Options(
        strictness=args.strictness,
        workers=args.workers,
        segments=args.segments,
        segment_sec=args.segment_sec,
        use_cache=not args.no_cache,
        recursive=not args.no_recursive,
        spectral_mode=args.spectral,
    )
    thresholds = Thresholds.for_level(opts.strictness)
    cache = None
    if not args.no_cache:
        cache = pipeline.Cache(fftools.app_root() / "cache" / "analysis.db")

    last = {"done": -1}

    def on_progress(p: pipeline.Progress) -> None:
        if p.total == 0:
            return
        if p.done == last["done"]:
            return
        last["done"] = p.done
        width = 28
        filled = int(width * p.done / p.total)
        bar = "#" * filled + "-" * (width - filled)
        sys.stdout.write("\r[" + bar + "] " + str(p.done) + "/" + str(p.total) + "  " + p.current[:40].ljust(40))
        sys.stdout.flush()

    print(f"扫描：{root}")
    results = pipeline.run_analysis(root, opts, cache, on_progress=on_progress)
    print()

    report_id = reporter.new_report_id()
    report_dir = fftools.app_root() / "reports" / report_id
    payload = reporter.write_report(
        report_dir,
        report_id,
        root,
        results,
        opts,
        thresholds,
        make_images=opts.spectral_mode != "none",
    )

    summary = payload["summary"]
    order = {"fail": 0, "suspect": 1, "error": 2, "lossy": 3}
    ranked = sorted(results, key=lambda r: (order.get(r["verdict"], 4), r["rel"]))

    if has_rich:
        console = Console()
        table = Table(title="分析结果（共 " + str(summary["total"]) + " 个文件）")
        for column in ("文件", "容器", "声明", "截止", "判定", "说明"):
            width = 46 if column == "说明" else None
            table.add_column(column, overflow="fold", max_width=width)
        for item in ranked:
            declared = item.get("declared") or {}
            metrics = item.get("metrics") or {}
            rate = declared.get("sample_rate") or "?"
            bits = declared.get("bits") or "?"
            declared_text = str(rate) + "Hz/" + str(bits) + "bit"
            cut = str(round(metrics.get("f_cut", 0) / 1000.0, 1)) + "k" if metrics else "-"
            style = {"fail": "bold red", "suspect": "yellow", "lossy": "grey62"}.get(item["verdict"], "")
            table.add_row(
                item["name"],
                item.get("container", ""),
                declared_text,
                cut,
                reporter.LABELS.get(item["verdict"], item["verdict"]),
                "；".join(item.get("reasons") or [])[:80],
                style=style,
            )
        console.print(table)
    else:
        for item in ranked:
            verdict_text = reporter.LABELS.get(item["verdict"], item["verdict"])
            reason = "；".join(item.get("reasons") or [])[:90]
            print("[" + verdict_text + "] " + item["rel"] + "  " + reason)

    print(
        "合计 " + str(summary["total"])
        + "：合格 " + str(summary["pass"])
        + "，可疑 " + str(summary["suspect"])
        + "，不合格 " + str(summary["fail"])
        + "，有损源 " + str(summary["lossy"])
        + "，失败 " + str(summary["error"])
    )
    print("报告：" + str(report_dir / "report.html"))

    if args.csv:
        target = Path(args.csv).expanduser()
        reporter.write_csv(results, target)
        print("CSV ：" + str(target))
    if args.json:
        target = Path(args.json).expanduser()
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        print("JSON：" + str(target))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="audio_verify",
        description=APP_TITLE + "：检测假无损与标签不符",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python main.py                     启动 Web 界面\n"
            "  python main.py --cli D:\\Music      终端模式分析整个目录\n"
            "  python main.py --cli D:\\Music --csv out.csv\n"
        ),
    )
    parser.add_argument("path", nargs="?", help="音乐文件夹路径；一旦给出就进入终端模式")
    parser.add_argument("--cli", action="store_true", help="强制使用终端模式")
    parser.add_argument("--port", type=int, default=8765, help="Web 服务端口，默认 8765")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--strictness", choices=["strict", "standard", "loose"], default="standard")
    parser.add_argument("--workers", type=int, default=4, help="并发分析的文件数")
    parser.add_argument("--segments", type=int, default=6, help="每个文件取几段做频谱")
    parser.add_argument("--segment-sec", type=float, default=5.0, help="每段时长（秒）")
    parser.add_argument(
        "--spectral",
        choices=["flagged", "all", "none"],
        default="flagged",
        help="频谱图生成范围：flagged 只给可疑和不合格，all 全部，none 不生成",
    )
    parser.add_argument("--csv", help="把结果额外导出为 CSV")
    parser.add_argument("--json", help="把完整报告额外导出为 JSON")
    parser.add_argument("--no-cache", action="store_true", help="忽略缓存，全部重新分析")
    parser.add_argument("--no-recursive", action="store_true", help="不递归子目录")
    return parser


def _configure_stdio() -> None:
    """输出被重定向时统一走 UTF-8，避免管道和文件里出现乱码。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            encoding = (getattr(stream, "encoding", "") or "").lower()
            if not stream.isatty() and encoding not in ("utf-8", "utf8"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    args = build_parser().parse_args(argv)
    if args.path or args.cli:
        if not args.path:
            print("终端模式需要给出音乐文件夹路径")
            return 2
        return run_cli(args)
    return run_web(args)


if __name__ == "__main__":
    raise SystemExit(main())
