# WeChat Expotter 8.4.1

适用于 Windows x64，面向微信电脑版 4.1.15.13 的本地数据库格式。导出聊天和朋友圈后，可以在浏览器离线查看，也可以用 AnalysisTool 搜索、统计互动和导出 CSV。

## 下载和使用

1. 下载 [Windows x64 便携版](https://github.com/Enoogo/wechat-expotter/releases/latest/download/wechat-expotter-windows-x64.zip)，完整解压到自己有写入权限的文件夹。双击 `WeChatExpotter.exe`，保留同目录的 `_internal`。无需安装 Python 或 FFmpeg。
2. 在「聊天记录」页选择微信存储目录中的 `xwechat_files` 文件夹。它下面应能找到 `账号目录/db_storage/session/session.db`。有多个账号时，确认下拉框里的账号是否正确。
3. 首次使用需要自己的数据库密钥。程序会读取程序旁的 `key.txt`。如果尚未配置，会在所选 `xwechat_files` 的第一层识别同名文件。也可以点击「导入 key.txt」，或到「设置」粘贴 64 位十六进制密钥并点击「验证并保存」。从外部导入时会先验证当前账号，成功后才替换程序旁的 `key.txt` 并加载会话。切换账号后如密钥不同，请重新导入。程序不会从微信进程中获取密钥。
4. 选择会话、时间范围和输出目录，开始导出。保留整个导出目录，用浏览器打开其中的 `index.html`。分析已有导出时，直接运行 `AnalysisTool.exe` 添加目录，无需数据库密钥。

**请保护好本地文件。** `key.txt` 是明文文件。图片和表情可能另需自己的媒体密钥，见[媒体设置](wechat-tools/README.md)。请勿分享使用后的程序目录、密钥、配置、日志、备份或导出内容。需要转发程序时请使用原始 ZIP。

## 本版导出功能

- 聊天和朋友圈支持增量导出及按日期范围补档。使用「覆盖导出」需填写起止日期，范围内已有而本次未读到的记录仍保留。多个归档匹配时可以指定目标。
- 每个账号可单独保存默认会话。选好会话后点「将当前选择设为默认」。
- 朋友圈支持评论配图和本地缩略图。默认可用内容取决于本机同步情况，启用媒体下载可能会访问微信 CDN。
- 防撤回是单独的可选功能，安装触发器会更改本机数据库。日常导出无需安装。

## 从源码启动

使用带 Tkinter 的 64 位 Python 3.11。在项目根目录双击 `start.cmd`，首次运行会创建本地虚拟环境并通过 pip 安装依赖。也可在 PowerShell 中执行以下命令。

```powershell
py -3.11 -m pip install -r requirements.txt
py -3.11 wechat-tools/gui.py
```

分析器可直接运行 `AnalysisTool/启动分析工具.cmd`。更多说明见[导出工具](wechat-tools/README.md)和[分析工具](AnalysisTool/README.md)。

## 构建 Windows 便携版

```powershell
py -3.11 -m pip install -r requirements-build.txt
py -3.11 -m PyInstaller --noconfirm portable.spec
py -3.11 wechat-tools/tests/test_key_import.py dist/wechat-expotter-windows-x64/WeChatExportCLI.exe
```

构建产物位于 `dist/wechat-expotter-windows-x64`，分发时请使用干净构建并保留所有文件。上面的合成数据库测试会刻意尝试一次错误密钥，预期出现 SQLCipher 校验失败日志，最终应输出 `KEY IMPORT AND EXPORT OK`。

程序包含 SQLCipher、Zstandard、[pilk](https://github.com/foyoux/pilk)、Pillow、PyCryptodome 和 [imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg) 提供的 [FFmpeg](https://ffmpeg.org/)。部分微信专用图片格式仍依赖本机微信安装提供的组件。
