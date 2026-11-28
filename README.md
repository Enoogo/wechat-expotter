# WeChat Expotter

用于 Windows 的微信本地聊天记录导出和分析工具。导出器生成可在浏览器查看的 HTML。AnalysisTool 读取导出文件，提供消息统计、搜索、朋友圈互动分析和 CSV 导出。

>名字为什么叫expotter而不是exporter呢？因为exporter已经有了。

## 从源码运行

1. 安装带 Tkinter 的 64 位 Python 3.11。安装时启用 PATH 或使用 Python Launcher。
2. 在本目录运行 `py -3.11 -m pip install -r requirements.txt`。数据库、压缩和语音解码所需的 Windows 扩展已随源码提供。
3. 双击 `wechat-tools\gui.cmd`。在「设置」中保存你已有的 64 位十六进制数据库密钥，选择微信的 `xwechat_files` 目录和导出目录，然后扫描账号并导出。
4. 双击 `AnalysisTool\启动分析工具.cmd`，添加导出目录即可开始分析。

带日期的朋友圈目录按实际导出的最早和最晚发布日期命名，例如 `朋友圈_20260103-20261120`。同一范围再次导出会创建 `朋友圈_2_20260103-20261120`。AnalysisTool 同时识别旧版的 `朋友圈` 目录。

更多参数和媒体设置见 [导出工具说明](wechat-tools/README.md) 和 [分析工具说明](AnalysisTool/README.md)。

## Windows 便携版

获取 `wechat-expotter-windows-x64.zip` 后完整解压。运行 `WeChatExpotter.exe` 导出，运行 `AnalysisTool.exe` 分析。将 `_internal` 文件夹和 EXE 保存在同一目录，程序所需的 Python 运行时已包含在包内。

从源码构建便携版时，在本目录运行：

```powershell
py -3.11 -m pip install -r requirements-build.txt
py -3.11 -m PyInstaller --noconfirm portable.spec
```

输出在 `dist\wechat-expotter-windows-x64`。将该目录整体打包。原始微信数据库、配置、密钥、日志和导出结果应放在发布包之外。

## 数据与依赖

- 分析已有导出只需 HTML/JSON 等导出文件。直接导出微信 4.x 数据需要本机账号目录和你已有的数据库密钥。
- 加密图片和表情使用你提供的媒体密钥。朋友圈原图和视频可按导出设置从微信 CDN 下载。
- Windows 版随附 SQLCipher、Zstandard 和 [pilk](https://github.com/foyoux/pilk)（GPLv3，许可文件位于 `wechat-tools/lib/pilk-0.2.4.dist-info/LICENSE`）。MP3 和部分动态表情转码用可选的 FFmpeg。没有 FFmpeg 时语音可导出为 WAV。
- 日常导出以只读方式打开数据库。防撤回是单独操作，安装触发器前会备份相关数据库。
