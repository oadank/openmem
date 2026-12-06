<#
  openmem 临时外链（默认 60 分钟）
  用法：
    .\share.ps1 -File "C:\path\to\invoice.pdf" [-Minutes 60] [-Title "电子发票"]
  输出 JSON：{ token, url, expires_at, health }
#>
param(
  [Parameter(Mandatory=$true)][string]$File,
  [int]$Minutes = 60,
  [string]$Title = "",
  [string]$Name = "",
  [int]$Port = 18955
)

$ErrorActionPreference = "Stop"
$root = "C:\D\opt\openmem\tools"
$store = Join-Path $root "share_store"
$server = Join-Path $root "share_server.cjs"

if (-not (Test-Path $File)) { throw "文件不存在: $File" }
$src = (Resolve-Path $File).Path
$ext = [IO.Path]::GetExtension($src).ToLower()
# 展示用文件名：优先 -Name，其次 -Title，最后原文件名（预览时浏览器标题/下载名都用它）
$name = if ($Name) { $Name } elseif ($Title) { $Title + $ext } else { [IO.Path]::GetFileName($src) }

# 端口探活
$up = $false
try {
  $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/healthz" -UseBasicParsing -TimeoutSec 2
  $up = ($r.StatusCode -eq 200)
} catch { $up = $false }

if (-not $up) {
  $env:OPENMEM_SHARE_PORT = "$Port"
  $env:OPENMEM_SHARE_DIR = $store
  Start-Process -FilePath "node" -ArgumentList @($server) -WindowStyle Hidden -PassThru | Out-Null
  for ($i = 0; $i -lt 40; $i++) {
    Start-Sleep -Milliseconds 150
    try {
      $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/healthz" -UseBasicParsing -TimeoutSec 2
      if ($r.StatusCode -eq 200) { $up = $true; break }
    } catch {}
  }
  if (-not $up) { throw "分享服务启动失败（端口 $Port）" }
}

# token + 落盘
$bytes = New-Object byte[] 16
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
$token = ($bytes | ForEach-Object { $_.ToString("x2") }) -join ""
New-Item -ItemType Directory -Force -Path $store | Out-Null
$dst = Join-Path $store "$token$ext"
Copy-Item $src $dst -Force

$expires = (Get-Date).AddMinutes($Minutes)
$meta = [ordered]@{
  token      = $token
  file       = $dst
  name       = $name
  title      = $(if ($Title) { $Title } else { [IO.Path]::GetFileNameWithoutExtension($name) })
  ext        = $ext.TrimStart(".")
  bytes      = (Get-Item $dst).Length
  sha256     = (Get-FileHash $dst -Algorithm SHA256).Hash.ToLower()
  created_at = (Get-Date).ToString("o")
  expiresAt  = ([DateTimeOffset]$expires).ToUnixTimeMilliseconds()
}
[IO.File]::WriteAllText((Join-Path $store "$token.json"), ($meta | ConvertTo-Json -Depth 4), (New-Object System.Text.UTF8Encoding $false))

# 自检
$base = $null
try {
  $ts = "C:\Program Files\Tailscale\tailscale.exe"
  $dnsName = (& $ts status --json 2>$null | Out-String | ConvertFrom-Json).Self.DNSName
  if ($dnsName) { $base = "https://" + $dnsName.TrimEnd('.') }
} catch {}

[ordered]@{
  ok         = $true
  token      = $token
  exp        = "$Minutes 分钟"
  expires_at = $expires.ToString("yyyy-MM-dd HH:mm:ss")
  bytes      = $meta.bytes
  sha256     = $meta.sha256
  local_url  = "http://127.0.0.1:$Port/s/$token"
  tailnet    = $(if ($base) { "$base/s/$token" } else { $null })
} | ConvertTo-Json
