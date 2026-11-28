param(
  [string]$DataRoot = (Join-Path ([Environment]::GetFolderPath("MyDocuments")) "xwechat_files"),
  [string]$Out = "$env:USERPROFILE\WeChatExport",
  [ValidateSet('continuous', 'single')][string]$Format = 'continuous',
  [ValidateSet('none', 'wav', 'mp3')][string]$Voice = 'mp3',
  [switch]$NoTranscript,
  [switch]$NoImages,
  [switch]$NoVideos,
  [switch]$NoAvatars,
  [switch]$NoEmojis,
  [switch]$Files,
  [string]$Session = '',
  [string]$Account = '',
  [string]$Since = '',
  [string]$Until = '',
  [ValidateSet('', 'none', 'images', 'videos', 'all')][string]$SnsDownload = '',
  [ValidateSet('', 'strict', 'loose')][string]$SnsMatch = '',
  [string]$TimeFormat = ''
)

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:PYTHONPATH = Join-Path $here 'lib'
$env:PYTHONIOENCODING = 'utf-8'

$python = $null
$pythonOptions = @()
$cmd = Get-Command python -ErrorAction SilentlyContinue | Select-Object -First 1
if ($cmd) { $python = $cmd.Source }
if (Get-Command py -ErrorAction SilentlyContinue) {
  & py -3.11 -c 'import sys' 2>$null
  if ($LASTEXITCODE -eq 0) {
    $python = 'py'
    $pythonOptions = @('-3.11')
  }
}
if (-not $python) { Write-Host '[ERROR] Python 3.11 not found.'; exit 1 }

$cliArgs = @((Join-Path $here 'export_wechat.py'),
             '--data-root', $DataRoot, '--out', $Out, '--voice', $Voice,
             '--format', $Format)
if ($NoTranscript) { $cliArgs += '--no-transcript' }
if ($NoImages) { $cliArgs += '--no-images' }
if ($NoVideos) { $cliArgs += '--no-videos' }
if ($NoAvatars) { $cliArgs += '--no-avatars' }
if ($NoEmojis) { $cliArgs += '--no-emojis' }
if ($Files) { $cliArgs += '--files' }
if ($Session) { $cliArgs += @('--session', $Session) }
if ($Account) { $cliArgs += @('--account', $Account) }
if ($Since) { $cliArgs += @('--since', $Since) }
if ($Until) { $cliArgs += @('--until', $Until) }
if ($SnsDownload) { $cliArgs += @('--sns-download', $SnsDownload) }
if ($SnsMatch) { $cliArgs += @('--sns-match', $SnsMatch) }
if ($TimeFormat) { $cliArgs += @('--time-format', $TimeFormat) }

Write-Host "data root : $DataRoot"
Write-Host "output    : $Out"
Write-Host "format    : $Format"
& $python @pythonOptions @cliArgs
$code = $LASTEXITCODE
if ($code -ne 0) { Write-Host "导出失败，退出码 $code"; exit $code }
Write-Host "完成。打开 $Out（每个会话一个文件夹，index.html 直接就是聊天界面）"
exit 0
