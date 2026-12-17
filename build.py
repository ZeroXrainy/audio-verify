"""用 PyInstaller 打包成 onedir 形式的多文件程序。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = "AudioVerify"
DIST = HERE / "dist" / NAME


def main() -> int:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("需要先安装 PyInstaller：pip install pyinstaller")
        return 1

    sep = ";" if os.name == "nt" else ":"
    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onedir",
        "--name", NAME,
        "--paths", str(HERE),
        "--add-data", str(HERE / "static") + sep + "static",
        "--collect-submodules", "mutagen",
        "--collect-submodules", "PIL",
        "--hidden-import", "numpy",
        "--exclude-module", "PyQt5",
        "--exclude-module", "PyQt6",
        "--exclude-module", "PySide2",
        "--exclude-module", "PySide6",
        "--exclude-module", "matplotlib",
        "--exclude-module", "scipy",
        "--exclude-module", "pandas",
        "--exclude-module", "IPython",
        str(HERE / "main.py"),
    ]
    print("运行：" + " ".join(args))
    code = subprocess.call(args, cwd=str(HERE))
    if code != 0:
        return code

    bin_src = HERE / "bin"
    bin_dst = DIST / "bin"
    if bin_src.is_dir():
        bin_dst.mkdir(parents=True, exist_ok=True)
        for item in bin_src.iterdir():
            if item.is_file() and not item.name.lower().endswith(".txt"):
                shutil.copy2(item, bin_dst / item.name)
            elif item.is_file():
                shutil.copy2(item, bin_dst / item.name)

    readme = HERE / "README.md"
    if readme.is_file():
        shutil.copy2(readme, DIST / "README.md")

    print()
    print("打包完成：" + str(DIST))
    print("运行：" + str(DIST / (NAME + ".exe")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
