param(
  [int]$Port = 8765,
  [switch]$Offline
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)

$script:PyExe = $null
$script:PyArg = $null
foreach ($pair in @(@("py", "-3.13"), @("py", "-3.12"), @("python", ""))) {
  $exe = $pair[0]; $verArg = $pair[1]
  try {
    if ($verArg) { & $exe $verArg -c "import sys; assert sys.version_info >= (3, 12)" 2>$null }
    else { & $exe -c "import sys; assert sys.version_info >= (3, 12)" 2>$null }
    if ($LASTEXITCODE -eq 0) { $script:PyExe = $exe; $script:PyArg = $verArg; break }
  } catch {}
}
if (-not $script:PyExe) { throw "需要 Python 3.12+，请先安装后重试。" }

function Invoke-Py([string[]]$Arguments) {
  if ($script:PyArg) { & $script:PyExe $script:PyArg @Arguments }
  else { & $script:PyExe @Arguments }
}

$Venv = Join-Path $Root ".venv"
if (-not (Test-Path (Join-Path $Venv "Scripts/python.exe"))) {
  Invoke-Py @("-m", "venv", $Venv)
}
$VP = Join-Path $Venv "Scripts/python.exe"
& $VP -c "import cryptography" 2>$null
if ($LASTEXITCODE -ne 0) {
  if ($Offline) {
    $Wheels = Join-Path $Root "wheels"
    if (-not (Test-Path $Wheels)) { throw "离线包缺少 wheels/ 目录，请使用对应平台的完整离线包。" }
    & $VP -m pip install --no-index --find-links $Wheels -r (Join-Path $Root "requirements.txt")
  } else {
    & $VP -m pip install -r (Join-Path $Root "requirements.txt")
  }
}

$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTHONUNBUFFERED = "1"
if (-not $env:QWQ_DATA_DIR) { $env:QWQ_DATA_DIR = Join-Path $Root "data" }
$env:QWQ_AUTH_DISABLED = "0"
$env:QWQ_MCP_ALLOW_MEMBERS = "0"
$env:QWQ_EXPORT_LOCAL_CORS = "0"
New-Item -ItemType Directory -Force -Path $env:QWQ_DATA_DIR | Out-Null

Write-Host "启动本地 QwQ：http://127.0.0.1:$Port（多用户登录模式）"
& $VP (Join-Path $Root "src/web/server.py") --host 127.0.0.1 --port $Port
