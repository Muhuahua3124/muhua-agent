# muhua-agent · 一键发布（Windows 本地 → Linux 服务器）
#
# 只上传 Python 代码，不动服务器上的 .venv、/etc/muhua-agent/agent.env 和 SQLite 数据。
# 流程：打包 → scp → 解包到 /opt/muhua-agent → pip install（默认）→ 重启 systemd → 健康检查。
#
# 用法（在 muhua-agent 目录下）：
#   .\deploy\publish-agent.ps1 -Server root@1.2.3.4
#   .\deploy\publish-agent.ps1 -Server root@1.2.3.4 -SkipDeps        # 只改了代码，requirements 没变
#   .\deploy\publish-agent.ps1 -Server root@1.2.3.4 -PipIndexUrl https://pypi.tuna.tsinghua.edu.cn/simple
#
# 前置：
#   - 服务器已按 DEPLOY.md 完成首次安装（venv、agent.env、systemd 单元都已就绪）
#   - 本机 ssh / scp / tar 可用，且已能免密登录服务器（ssh-copy-id）
#   - 执行用户有 sudo 权限

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Server,                       # user@host

    [int]$Port = 22,
    [string]$TargetPath = '/opt/muhua-agent',
    [string]$Service = 'muhua-agent',
    [string]$VenvPath = '/opt/muhua-agent/.venv',
    [string]$WebUser = 'www-data',          # CentOS / RHEL 系改成 nginx
    [string]$HealthUrl = 'http://127.0.0.1:8787/api/auth/me',
    [string]$PipIndexUrl = '',              # 可选：国内镜像
    [switch]$SkipDeps,
    [switch]$NoRestart
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

# ---- 参数校验：绝不对未知路径执行 chown/chmod ----
if ($TargetPath -eq '/' -or $TargetPath -notmatch '^/[A-Za-z0-9._/-]+$' -or $TargetPath.Contains('..')) {
    throw "TargetPath 不安全：'$TargetPath'（必须是 / 开头的普通绝对路径，且不能是 /）"
}
if ($Server -notmatch '^[A-Za-z0-9._-]+@[A-Za-z0-9._:-]+$') {
    throw "Server 格式应为 user@host，收到：'$Server'"
}
foreach ($cmd in 'ssh', 'scp', 'tar') {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
        throw "本机找不到命令：$cmd（Windows 自带 OpenSSH 客户端需要启用）"
    }
}

$repoRoot = Split-Path -Parent $PSScriptRoot
$files = @('app.py', 'agent.py', 'config.py', 'tools.py', 'requirements.txt')
foreach ($f in $files) {
    if (-not (Test-Path (Join-Path $repoRoot $f))) {
        throw "找不到文件：$f（应在 $repoRoot）"
    }
}

$archive = Join-Path ([System.IO.Path]::GetTempPath()) 'muhua-agent-src.tar.gz'
$remoteArchive = '/tmp/muhua-agent-src.tar.gz'

# ---- 1. 打包（只带代码文件，不带 .venv / *.sqlite / __pycache__）----
Write-Host '==> 打包代码' -ForegroundColor Cyan
if (Test-Path $archive) { Remove-Item $archive -Force }
tar -czf $archive -C $repoRoot $files
if ($LASTEXITCODE -ne 0) { throw "tar 打包失败（exit $LASTEXITCODE）" }

# ---- 2. 上传 ----
Write-Host "==> scp → ${Server}:$remoteArchive" -ForegroundColor Cyan
scp -P $Port $archive "${Server}:$remoteArchive"
if ($LASTEXITCODE -ne 0) { throw "scp 上传失败（exit $LASTEXITCODE），检查网络、端口、密钥" }

# ---- 3. 远端解包 + 权限 + 装依赖 + 重启 ----
$steps = @(
    'set -e'
    "sudo mkdir -p '$TargetPath'"
    "sudo tar -xzf '$remoteArchive' -C '$TargetPath'"
    "rm -f '$remoteArchive'"
    "sudo chown -R root:$WebUser '$TargetPath'"
    "sudo chmod -R g+rX,o-rwx '$TargetPath'"
)
if (-not $SkipDeps) {
    $pip = "sudo '$VenvPath/bin/pip' install --quiet --disable-pip-version-check -r '$TargetPath/requirements.txt'"
    if ($PipIndexUrl) { $pip += " -i '$PipIndexUrl'" }
    $steps += $pip
}
if (-not $NoRestart) {
    $steps += "sudo systemctl restart '$Service'"
}

Write-Host "==> 远端部署到 $TargetPath 并重启 $Service" -ForegroundColor Cyan
ssh -p $Port $Server ($steps -join ' && ')
if ($LASTEXITCODE -ne 0) {
    throw "远端部署失败（exit $LASTEXITCODE）—— 用 ssh $Server 'sudo journalctl -u $Service -n 50 --no-pager' 看日志"
}

# ---- 4. 健康检查：未带 token 访问 /api/auth/me 应返回 401，说明服务已起来 ----
if (-not $NoRestart) {
    Start-Sleep -Seconds 2
    $check = @(
        'set -e'
        'sleep 2'
        ('code=$(curl -s -o /dev/null -w %{http_code} ' + $HealthUrl + ')')
        '[ $code = 401 ] || { echo health check failed: HTTP $code; exit 1; }'
        'echo health check OK: HTTP $code'
    ) -join ' && '
    ssh -p $Port $Server $check
    if ($LASTEXITCODE -ne 0) {
        throw "健康检查失败，用 ssh $Server 'sudo journalctl -u $Service -n 80 --no-pager' 看日志"
    }
}

Remove-Item $archive -Force -ErrorAction SilentlyContinue
Write-Host '==> 完成' -ForegroundColor Green
