# 音频假无损检测

批量扫描音乐文件夹，用频谱分析判断文件是不是"假无损"——也就是拿有损文件转码冒充的无损，
再把判定结果和容器标签做交叉比对，最后生成一份可以筛选、可以导出 CSV 的报告。

## 它做什么

1. 递归扫描目录，按扩展名收集音频文件
2. 用 ffprobe 读真实流参数，用 mutagen 读容器标签
3. 在曲目中段均匀取 6 段、每段 5 秒，解码后做短时傅里叶变换
4. 把各段功率谱按 dB 取中位，得到这条曲子的长时平均频谱
5. 找频谱里的断崖、死区、数字静音，对照常见有损编码器的低通位置打分
6. 输出四档结论：合格 / 可疑 / 不合格 / 解码失败，外加"有损格式"这一档单独归类
7. 写成报告目录，包含 JSON、自包含 HTML 和 CSV

## 快速开始

    pip install -r requirements.txt
    python main.py

浏览器会自动打开本地界面。选好文件夹，点"开始分析"。

终端模式：

    python main.py --cli D:\Music
    python main.py --cli D:\Music --csv out.csv --strictness loose

## 目录结构

    audio_verify/
      bin/               ffmpeg.exe / ffprobe.exe 放这里，优先于系统 PATH
      static/            界面文件，打包时一起带上
      reports/           每次分析一个子目录，含 report.html / report.json / report.csv
      cache/             分析缓存，SQLite
      main.py            入口，默认起 Web，带参数走 CLI
      fftools.py         ffmpeg 定位、调用、许可证自检
      metainfo.py        标签与流参数读取
      analysis.py        STFT、频谱指标、位深与立体声检测
      verdict.py         证据汇总与判定
      pipeline.py        扫描、并发、缓存
      reporter.py        报告与频谱图生成
      webui.py           本地 HTTP 服务
      build.py           PyInstaller 打包脚本

## 判定逻辑

硬证据，命中直接判不合格：

- 伪 Hi-Res：声明 88.2k 以上，频谱却在 28k 以下断崖
- 伪位深：声明 24bit，实测有效位只有 16 位
- 假立体声：左右声道相关系数大于 0.9999 且差值能量低于 -70 dB

软证据，加权成 0-100 分：

- 断崖落差：1000 Hz 跨度内的最大能量台阶
- 死区落差：截止点以上和以下的电平差
- 数字静音比：截止点以上精确为零的频点比例
- 截止比：截止频率占奈奎斯特频率的比例
- 特征频率命中：是否落在 16k / 17k / 18.5k / 19.5k / 20k / 20.5k 附近

分数达到 70 判不合格，35 到 70 判可疑，低于 35 判合格。严格度和宽松度只改这几个阈值。

## ffmpeg 与许可证

程序查找顺序：环境变量 AP_BIN_DIR，程序目录下的 bin\，系统 PATH。

只调用 ffmpeg 做解码，LGPL 构建就够。启动时程序会读 ffmpeg -version 的
configuration 行，打印它属于 LGPL / GPL / nonfree 哪一类。

Windows 上要 LGPL 版，去 BtbN 的 FFmpeg-Builds 发行页，下文件名带 win64-lgpl 的包。
gyan.dev 的构建是 GPL，自己用没问题，随程序分发要留意源码义务。

## 打包成多文件程序

    pip install pyinstaller
    python build.py

产物在 dist\AudioVerify\，是可整体拷贝的 onedir 目录。
把 ffmpeg.exe 和 ffprobe.exe 放进 dist\AudioVerify\bin\ 即可分发。

## 已知局限

- 频谱法只对"有损转无损"这一类有效。模拟母带转录、DSD 转 PCM 这类，
  高频本来就少，会被判成可疑而不是不合格，需要人工看图确认。
- 音源本身高频就弱的录音（老唱片、单声道历史录音）建议切到宽松档。
- 320 kbps 且低通设在 20.5 kHz 以上的文件，可能只落在可疑区间。
- APE / DSF / DFF 依赖 ffmpeg 编译时带的解码器，缺了就记为解码失败，不会算成假无损。
