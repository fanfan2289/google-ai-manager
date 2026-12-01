<#
.SYNOPSIS
    Google AI Manager 一键安装 / 环境检查（Windows + WSL2）。

.DESCRIPTION
    1. 检查 Windows 版本、WebView2、WSL2 与 Ubuntu 发行版（缺 WSL 时可代为发起 wsl --install）
    2. 找到 Python 3.11+（缺失时可用 winget 安装），创建 .venv-desktop 并安装桌面端依赖
    3. 在 WSL Ubuntu 中运行 scripts/wsl_setup_env.sh（uv + google-colab-cli + colab-ext）
    4. 在桌面创建 "Google AI Manager" 快捷方式

    脚本可重复运行：已完成的步骤会自动跳过。它不会登录任何账号、不接触任何令牌；
    账号请在应用里「账号管理 → 添加账号」自行完成 Google 授权。

.PARAMETER CheckOnly
    只检查环境并输出报告，不做任何修改。全部就绪时退出码为 0，否则为 1。
.PARAMETER SkipWsl
    跳过 WSL 后端的安装（只装桌面端）。
.PARAMETER NoShortcut
    不创建桌面快捷方式。
.PARAMETER Yes
    对所有确认提示自动回答"是"（适合 AI 代为安装时使用；仍不会自动重启电脑）。

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install.ps1
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install.ps1 -CheckOnly
#>
[CmdletBinding()]
param(
    [switch]$CheckOnly,
    [switch]$SkipWsl,
    [switch]$NoShortcut,
    [switch]$Yes
)

# Native commands report failure through $LASTEXITCODE; keep stderr from turning into terminating errors.
$ErrorActionPreference = "Continue"
$env:WSL_UTF8 = "1"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$Distro = "Ubuntu"   # the desktop shell and Invoke-GAM.ps1 expect this distro name
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvDir = Join-Path $ProjectRoot ".venv-desktop"
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
$VenvPyw = Join-Path $VenvDir "Scripts\pythonw.exe"
$Requirements = Join-Path $ProjectRoot "requirements-desktop.txt"
$AppScript = Join-Path $ProjectRoot "desktop_app\colab_gpu_tools.py"
$AppIcon = Join-Path $ProjectRoot "desktop_app\google_ai_manager.ico"
$ShortcutPath = Join-Path ([Environment]::GetFolderPath("Desktop")) "Google AI Manager.lnk"

$Report = [ordered]@{}

function Write-GamStep([string]$Text) { Write-Host "`n== $Text" -ForegroundColor Cyan }
function Write-GamOk([string]$Text) { Write-Host "  [OK]   $Text" -ForegroundColor Green }
function Write-GamWarn([string]$Text) { Write-Host "  [!]    $Text" -ForegroundColor Yellow }
function Write-GamFail([string]$Text) { Write-Host "  [X]    $Text" -ForegroundColor Red }

function Confirm-GamAction([string]$Question) {
    if ($Yes) { return $true }
    $answer = Read-Host "  $Question (y/N)"
    return ($answer -match '^(y|yes|是)$')
}

function Exit-GamInstall([int]$Code) {
    Write-Host ""
    Write-Host "================ 检查结果 ================" -ForegroundColor Cyan
    foreach ($k in $Report.Keys) {
        $v = $Report[$k]
        $color = "Yellow"
        if ($v -like "OK*") { $color = "Green" } elseif ($v -like "缺失*" -or $v -like "失败*") { $color = "Red" }
        Write-Host ("  {0,-16} {1}" -f $k, $v) -ForegroundColor $color
    }
    exit $Code
}

function Get-BackendHealth {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 -Uri "http://127.0.0.1:8765/api/health"
        return ($r.Content | ConvertFrom-Json)
    } catch {
        return $null
    }
}

function Find-DesktopPython {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        foreach ($v in @("3.12", "3.13", "3.11")) {
            $exe = & py "-$v" -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $exe) { return ([string]$exe).Trim() }
        }
    }
    foreach ($name in @("python", "python3")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -notlike "*\WindowsApps\*") {
            $ok = & $cmd.Source -c "import sys; print(sys.version_info >= (3, 11))" 2>$null
            if ("$ok".Trim() -eq "True") { return $cmd.Source }
        }
    }
    return $null
}

function Test-WebView2 {
    $id = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    $keys = @(
        "HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\$id",
        "HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\$id",
        "HKCU:\SOFTWARE\Microsoft\EdgeUpdate\Clients\$id"
    )
    foreach ($k in $keys) {
        try {
            $pv = (Get-ItemProperty -Path $k -ErrorAction Stop).pv
            if ($pv -and $pv -ne "0.0.0.0") { return $pv }
        } catch { }
    }
    return $null
}

function Get-WslDistros {
    if (-not (Get-Command wsl.exe -ErrorAction SilentlyContinue)) { return $null }
    $out = & wsl.exe -l -q 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    return @($out | ForEach-Object { "$_".Trim([char]0, ' ', "`t") } | Where-Object { $_ })
}

function Test-WslBackend {
    & wsl.exe -d $Distro -e bash -lc 'test -x $HOME/.local/share/uv/tools/google-colab-cli/bin/python && command -v colab >/dev/null && colab dfs --help >/dev/null 2>&1'
    return ($LASTEXITCODE -eq 0)
}

Write-Host "Google AI Manager 安装程序" -ForegroundColor Cyan
Write-Host "项目目录: $ProjectRoot"
if ($CheckOnly) { Write-Host "模式: 只检查（不做任何修改）" -ForegroundColor Yellow }

# ---------------------------------------------------------------- 0. safety
$health = Get-BackendHealth
if ($health -and $health.has_active_hold) {
    Write-GamFail "检测到正在运行的后端里有锁定中的 GPU。请先在应用里释放或等它自动关机，再运行安装。"
    $Report["后端"] = "失败：有锁定中的 GPU，已中止"
    Exit-GamInstall 1
}
if ($health) { Write-GamWarn "后端 v$($health.version) 正在运行；安装不会停止它，必要时请在托盘菜单里退出后重启应用。" }

# ---------------------------------------------------------------- 1. Windows
Write-GamStep "1/5 Windows 与 WebView2"
$build = [Environment]::OSVersion.Version.Build
if ($build -lt 19041) {
    Write-GamFail "Windows 版本过旧（build $build），WSL2 需要 Windows 10 2004（build 19041）或更新。"
    $Report["Windows"] = "缺失：需要 build 19041+"
    Exit-GamInstall 1
}
Write-GamOk "Windows build $build"
$Report["Windows"] = "OK (build $build)"

$wv = Test-WebView2
if ($wv) {
    Write-GamOk "WebView2 Runtime $wv"
    $Report["WebView2"] = "OK ($wv)"
} else {
    Write-GamWarn "未检测到 WebView2 Runtime（Windows 11 自带）。请从微软官网安装 Evergreen 版：https://developer.microsoft.com/microsoft-edge/webview2/"
    $Report["WebView2"] = "未检测到（Windows 11 通常自带）"
}

# ---------------------------------------------------------------- 2. Python + venv
Write-GamStep "2/5 桌面端 Python 环境"
if (Test-Path $VenvPy) {
    Write-GamOk "已存在 .venv-desktop"
} else {
    $py = Find-DesktopPython
    if (-not $py) {
        Write-GamWarn "未找到 Python 3.11+。"
        if ($CheckOnly) {
            $Report["Python"] = "缺失：需要 Python 3.11+"
        } elseif ((Get-Command winget -ErrorAction SilentlyContinue) -and (Confirm-GamAction "用 winget 安装 Python 3.12？")) {
            & winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
            $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
            $py = Find-DesktopPython
        }
        if (-not $py -and -not $CheckOnly) {
            Write-GamFail "仍未找到 Python 3.11+。请从 https://www.python.org/downloads/ 安装（勾选 Add to PATH）后重新运行。"
            $Report["Python"] = "缺失：需要 Python 3.11+"
            Exit-GamInstall 1
        }
    }
    if ($py) {
        Write-GamOk "使用 $py"
        if (-not $CheckOnly) {
            & $py -m venv $VenvDir
            if ($LASTEXITCODE -ne 0 -or -not (Test-Path $VenvPy)) {
                Write-GamFail "创建虚拟环境失败。"
                $Report["Python"] = "失败：venv 创建失败"
                Exit-GamInstall 1
            }
            Write-GamOk "已创建 .venv-desktop"
        }
    }
}

if (Test-Path $VenvPy) {
    if (-not $Report.Contains("Python")) { $Report["Python"] = "OK (.venv-desktop)" }
    & $VenvPy -c "import webview, pystray, PIL, websocket" 2>$null
    $depsOk = ($LASTEXITCODE -eq 0)
    if ($depsOk) {
        Write-GamOk "桌面端依赖已安装"
        $Report["桌面端依赖"] = "OK"
    } elseif ($CheckOnly) {
        Write-GamWarn "桌面端依赖未装全"
        $Report["桌面端依赖"] = "缺失：需 pip install -r requirements-desktop.txt"
    } else {
        & $VenvPy -m pip install --disable-pip-version-check -q -r $Requirements
        if ($LASTEXITCODE -ne 0) {
            Write-GamFail "pip 安装失败（网络或代理问题？）。可配置代理后重试：`$env:HTTPS_PROXY='http://127.0.0.1:7890'"
            $Report["桌面端依赖"] = "失败：pip install 出错"
            Exit-GamInstall 1
        }
        Write-GamOk "桌面端依赖安装完成"
        $Report["桌面端依赖"] = "OK"
    }
} elseif (-not $Report.Contains("Python")) {
    $Report["Python"] = "缺失：.venv-desktop 未创建"
}

# ---------------------------------------------------------------- 3. WSL2 + Ubuntu
Write-GamStep "3/5 WSL2 与 $Distro"
$wslReady = $false
if ($SkipWsl) {
    Write-GamWarn "按参数跳过 WSL 检查与安装"
    $Report["WSL2"] = "已跳过"
} else {
    $distros = Get-WslDistros
    if ($null -eq $distros) {
        Write-GamWarn "WSL 未安装或未启用。"
        $Report["WSL2"] = "缺失：未安装 WSL"
    } elseif ($distros -notcontains $Distro) {
        Write-GamWarn "WSL 已安装，但没有名为 '$Distro' 的发行版（现有：$($distros -join ', ')）。"
        $Report["WSL2"] = "缺失：没有 $Distro 发行版"
    } else {
        Write-GamOk "WSL 发行版 $Distro 已就绪"
        $Report["WSL2"] = "OK ($Distro)"
        $wslReady = $true
    }
    if (-not $wslReady -and -not $CheckOnly) {
        Write-Host "  需要执行：wsl --install -d $Distro（会弹出管理员授权，可能需要重启电脑）。"
        if (Confirm-GamAction "现在以管理员身份运行 wsl --install -d $Distro？") {
            Start-Process -FilePath "wsl.exe" -ArgumentList @("--install", "-d", $Distro) -Verb RunAs -Wait
            Write-Host ""
            Write-GamWarn "WSL 安装命令已执行。接下来请："
            Write-Host "    1) 如提示重启，请重启电脑；"
            Write-Host "    2) 从开始菜单打开 Ubuntu，按提示创建一个 Linux 用户名和密码；"
            Write-Host "    3) 再次运行本安装脚本，它会从这里继续。"
            $Report["WSL2"] = "进行中：完成 Ubuntu 首次启动后重新运行本脚本"
            Exit-GamInstall 2
        }
        $Report["WSL2"] = "缺失：请手动运行 wsl --install -d $Distro 后重试"
    }
}

# ---------------------------------------------------------------- 4. WSL backend
Write-GamStep "4/5 WSL 后端（uv + google-colab-cli + colab-ext）"
if ($SkipWsl) {
    $Report["WSL 后端"] = "已跳过"
} elseif (-not $wslReady) {
    Write-GamWarn "WSL 未就绪，跳过后端安装"
    if (-not $Report.Contains("WSL 后端")) { $Report["WSL 后端"] = "跳过：WSL 未就绪" }
} elseif (Test-WslBackend) {
    Write-GamOk "colab 命令行与 colab-ext 已安装"
    $Report["WSL 后端"] = "OK"
} elseif ($CheckOnly) {
    Write-GamWarn "colab 命令行或 colab-ext 未安装"
    $Report["WSL 后端"] = "缺失：需运行 scripts/wsl_setup_env.sh"
} else {
    $who = (& wsl.exe -d $Distro -e whoami | Out-String).Trim()
    if ($who -and $who -ne "root" -and $who -ne "ubuntu") {
        Write-GamWarn "安装脚本会在 $Distro 里创建用户 'ubuntu' 并设为默认登录用户（当前默认用户 '$who' 及其文件保持不变）。"
        if (-not (Confirm-GamAction "继续？")) {
            $Report["WSL 后端"] = "已取消"
            Exit-GamInstall 1
        }
    }
    $posix = $ProjectRoot -replace '\\', '/'
    $wslRoot = (& wsl.exe -d $Distro -e wslpath -u "$posix" | Out-String).Trim()
    if (-not $wslRoot) {
        Write-GamFail "无法通过 wslpath 解析项目路径。"
        $Report["WSL 后端"] = "失败：wslpath 出错"
        Exit-GamInstall 1
    }
    Write-Host "  正在 $Distro 中安装（需要能访问 Google 与 PyPI；代理可在应用「设置 → 网络代理」里配置）..."
    & wsl.exe -d $Distro -u root -e bash "$wslRoot/scripts/wsl_setup_env.sh"
    if ($LASTEXITCODE -ne 0) {
        Write-GamFail "WSL 后端安装失败，请查看上方输出（多半是网络 / 代理问题）。"
        $Report["WSL 后端"] = "失败：wsl_setup_env.sh 出错"
        Exit-GamInstall 1
    }
    if ($who -ne "ubuntu" -and -not $health) {
        # /etc/wsl.conf now names 'ubuntu' as the default user; it applies after the distro restarts.
        & wsl.exe --terminate $Distro | Out-Null
    } elseif ($who -ne "ubuntu") {
        Write-GamWarn "后端正在运行，未重启 $Distro。请在托盘菜单退出应用后执行：wsl --terminate $Distro"
    }
    if (Test-WslBackend) {
        Write-GamOk "WSL 后端安装完成"
        $Report["WSL 后端"] = "OK"
    } else {
        Write-GamWarn "安装脚本已完成，但校验未通过；重启 WSL（wsl --shutdown）后再运行一次本脚本确认。"
        $Report["WSL 后端"] = "待确认：重启 WSL 后再检查"
    }
}

# ---------------------------------------------------------------- 5. shortcut
Write-GamStep "5/5 桌面快捷方式"
if ($NoShortcut) {
    $Report["快捷方式"] = "已跳过"
} elseif (Test-Path $ShortcutPath) {
    Write-GamOk "已存在：$ShortcutPath"
    $Report["快捷方式"] = "OK"
} elseif ($CheckOnly) {
    $Report["快捷方式"] = "未创建"
} elseif (Test-Path $VenvPyw) {
    $shell = New-Object -ComObject WScript.Shell
    $lnk = $shell.CreateShortcut($ShortcutPath)
    $lnk.TargetPath = $VenvPyw
    $lnk.Arguments = '"' + $AppScript + '"'
    $lnk.WorkingDirectory = $ProjectRoot
    $lnk.Description = "Google AI Manager"
    if (Test-Path $AppIcon) { $lnk.IconLocation = $AppIcon }
    $lnk.Save()
    Write-GamOk "已创建：$ShortcutPath"
    $Report["快捷方式"] = "OK"
} else {
    $Report["快捷方式"] = "跳过：桌面端环境未就绪"
}

$allOk = $true
foreach ($k in @("Python", "桌面端依赖", "WSL2", "WSL 后端")) {
    if ($Report.Contains($k) -and "$($Report[$k])" -notlike "OK*" -and "$($Report[$k])" -ne "已跳过") { $allOk = $false }
}
if ($allOk -and -not $CheckOnly) {
    Write-Host ""
    Write-Host "安装完成！双击桌面上的 'Google AI Manager' 启动，然后在「账号管理 → 添加账号」里登录 Google。" -ForegroundColor Green
}
if ($allOk) { Exit-GamInstall 0 } else { Exit-GamInstall 1 }
