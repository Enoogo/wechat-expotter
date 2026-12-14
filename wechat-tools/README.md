# 聊天记录和朋友圈导出

从 [项目首页](../README.md) 启动。先选择 `xwechat_files` 和账号，再选择输出目录。登录电脑版微信后，程序会在后台只读扫描微信进程内存，自动读取并校验数据库密钥，校验通过后保存为 `key.txt`；也可以在「设置」关闭自动获取或手动导入自己的密钥。聊天页支持选会话、选日期范围和调整媒体项目。朋友圈页可单独导出，也可勾选随聊天一起导出。

聊天记录和朋友圈各自按实际导出的日期范围命名。打开对应目录下的 `index.html` 浏览。保留同目录中的 `days/`、`media/`、JavaScript 和 JSON 文件，网页和 AnalysisTool 会使用它们。

## 数据库密钥

自动获取只读取本机当前登录微信进程的内存（`Weixin.exe` / `Weixin.dll`），不注入、不调试、不修改微信。候选密钥必须通过账号 `session.db` 第 1 页的 SQLCipher HMAC 校验才会写入程序目录的 `key.txt`。需要 64 位 Windows 和已登录的微信 4.x；微信版本更新后若内存特征变化，自动获取会失败并提示，此时仍可手动导入 `key.txt`。`key.txt` 是明文文件，请勿外传。

## 命令行

```powershell
py -3.11 wechat-tools/export_wechat.py --help
py -3.11 wechat-tools/export_wechat.py --data-root 'C:\path\to\xwechat_files' --out 'C:\path\to\Export' --moments-only --sns-since 2026-01-01 --sns-download none
```

命令行可用 `--key-file` 指定已有的密钥文件，优先于环境变量 `WCKEY` 和程序目录中的 `key.txt`。命令行不会另存密钥。便携版使用 `WeChatExportCLI.exe`，参数相同。`WeChatAntiRevoke.exe --help` 可查看便携版防撤回命令。`AnalysisToolCLI.exe --selftest` 使用合成数据自检。

## 加密媒体

在导出页的「图片密钥」中填写已有的 16 个 ASCII 字符的密钥并保存，或者使用命令行参数 `--image-key`。加密表情可在程序目录的 `image_key.json` 中添加 `emoticon` 字段，值为已有的 32 位十六进制 AES 密钥。保留配置文件中的其它字段。

默认只包含电脑已经同步的聊天和浏览过的朋友圈。本机缺少朋友圈媒体时可以开启 CDN 下载。部分网页格式依赖本机已有的微信组件或自选播放器。便携版已包含用于 MP3 和动态表情转码的 FFmpeg。
