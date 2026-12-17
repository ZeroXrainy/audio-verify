这个目录放 ffmpeg.exe 和 ffprobe.exe，程序优先使用它们。

当前版本
--------
ffmpeg N-130073-g2a475454f8（2026-12-16 构建）
来源：https://github.com/BtbN/FFmpeg-Builds
包名：ffmpeg-master-latest-win64-lgpl.zip
许可证：LGPL，全文见同目录 LICENSE.txt

程序查找顺序
------------
1. 环境变量 AP_BIN_DIR 指向的目录
2. 本目录
3. 系统 PATH

怎么更换版本
------------
去上面的仓库下 ffmpeg-master-latest-win64-lgpl.zip，解压后把
bin\ffmpeg.exe、bin\ffprobe.exe 和根目录的 LICENSE.txt 复制到这里覆盖。

别用 gyan.dev 的构建，那是 GPL，随程序分发要承担源码义务。
本程序只调用 ffmpeg 做解码，LGPL 版完全够用。
