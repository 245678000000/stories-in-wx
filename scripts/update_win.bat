@echo off
chcp 65001 >nul 2>&1
setlocal EnableExtensions
title Stories in WX 自动更新

set "SIWX_SCRIPT_PATH=%~f0"
set "SIWX_SCRIPT_DIR=%~dp0"
set "SIWX_APP_DIR=%~dp0.."

powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$c=[IO.File]::ReadAllText($env:SIWX_SCRIPT_PATH,[Text.Encoding]::UTF8); $m='REM === '+'SIWX_PS_PAYLOAD ==='; $i=$c.LastIndexOf($m); if($i -lt 0){throw '更新脚本内部段缺失'}; Invoke-Expression ($c.Substring($i+$m.Length))"
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo [错误] 自动更新未能完成（退出码 %RC%），请按任意键关闭窗口。
    pause
)
exit /b %RC%

REM === SIWX_PS_PAYLOAD ===
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls13
} catch {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
}

$Repo = "245678000000/stories-in-wx"
$MirrorRaw = "https://raw.gh.1s.fan/$Repo/main/version.json"
$GithubRaw = "https://raw.githubusercontent.com/$Repo/main/version.json"
$ScriptDir = [IO.Path]::GetFullPath($env:SIWX_SCRIPT_DIR)
$ParentDir = [IO.Path]::GetFullPath($env:SIWX_APP_DIR)
if ((Test-Path (Join-Path $ScriptDir "StoriesInWX.exe")) -or
    (Test-Path (Join-Path $ScriptDir "unins000.exe")) -or
    (Test-Path (Join-Path $ScriptDir "siwx-backend\siwx-backend.exe"))) {
    $AppDir = $ScriptDir
} else {
    $AppDir = $ParentDir
}
$TempDir = Join-Path $env:TEMP ("siwx_update_" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Force -Path $TempDir | Out-Null

function Download-FileWithFallback {
    param([string[]]$Urls, [string]$OutFile)
    $lastErr = $null
    foreach ($u in $Urls) {
        if ([string]::IsNullOrWhiteSpace($u)) { continue }
        try {
            Invoke-WebRequest -Uri $u -OutFile $OutFile -UseBasicParsing -TimeoutSec 120
            if ((Test-Path $OutFile) -and ((Get-Item $OutFile).Length -gt 0)) {
                return $u
            }
        } catch {
            $lastErr = $_
            Write-Host "      来源不可用，尝试回退: $u"
        }
    }
    throw "下载失败: $lastErr"
}

function Stop-SiwxProcesses {
    foreach ($name in @("StoriesInWX", "siwx-backend", "stories-in-wx")) {
        Get-Process -Name $name -ErrorAction SilentlyContinue | ForEach-Object {
            try { $_.Kill() } catch {}
        }
    }
    Start-Sleep -Milliseconds 1200
}

try {
    Write-Host "============================================"
    Write-Host "  微信记忆 · Stories in WX 自动更新"
    Write-Host "============================================"
    Write-Host ""

    # 1. 获取远程 version.json（零 python 依赖）
    Write-Host "[1/5] 检查远程最新版本..."
    $VersionJsonPath = Join-Path $TempDir "version.json"
    Download-FileWithFallback -Urls @($MirrorRaw, $GithubRaw) -OutFile $VersionJsonPath | Out-Null
    $Meta = Get-Content -Path $VersionJsonPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $NewVer = ([string]$Meta.version).TrimStart("v")
    if ([string]::IsNullOrWhiteSpace($NewVer)) {
        throw "version.json 缺少有效的 version 字段"
    }
    Write-Host "      最新版本: v$NewVer"

    # 2. 判定本地部署形态（安装包版 / 便携目录版 / 旧单文件版）并选择对应产物
    $ReleaseBase = "https://github.com/$Repo/releases/download/v$NewVer"
    $DefaultSetupName = "StoriesInWX-v$NewVer-windows-x64-setup.exe"
    $DefaultPortableName = "StoriesInWX-v$NewVer-windows-x64-portable.zip"
    $AssetsObj = if ($Meta.PSObject.Properties["assets"]) { $Meta.assets } else { $null }

    $IsInstalledApp = (Test-Path (Join-Path $AppDir "unins000.exe")) -or ($AppDir -like "*\Programs\StoriesInWX*")
    $IsPortableDir = (-not $IsInstalledApp) -and (
        (Test-Path (Join-Path $AppDir "StoriesInWX.exe")) -or
        (Test-Path (Join-Path $AppDir "siwx-backend\siwx-backend.exe"))
    )

    $CandidateUrls = @()
    $Mode = "setup"
    if ($IsPortableDir) {
        $Mode = "portable"
        if ($AssetsObj -and $AssetsObj.PSObject.Properties["windows_portable"] -and $AssetsObj.windows_portable) {
            $CandidateUrls += [string]$AssetsObj.windows_portable
        }
        $CandidateUrls += "$ReleaseBase/$DefaultPortableName"
    } elseif ($IsInstalledApp) {
        $Mode = "setup"
        if ($AssetsObj -and $AssetsObj.PSObject.Properties["windows_setup"] -and $AssetsObj.windows_setup) {
            $CandidateUrls += [string]$AssetsObj.windows_setup
        }
        $CandidateUrls += "$ReleaseBase/$DefaultSetupName"
    } else {
        # 兼容旧版单文件升级：优先引导升级为新版安装包，若未发布则回退 assets.windows
        $Mode = "setup"
        if ($AssetsObj -and $AssetsObj.PSObject.Properties["windows_setup"] -and $AssetsObj.windows_setup) {
            $CandidateUrls += [string]$AssetsObj.windows_setup
        }
        $CandidateUrls += "$ReleaseBase/$DefaultSetupName"
        if ($AssetsObj -and $AssetsObj.PSObject.Properties["windows"] -and $AssetsObj.windows) {
            $CandidateUrls += [string]$AssetsObj.windows
        }
    }

    Write-Host "[2/5] 下载更新包（模式: $Mode）..."
    $DownloadedUrl = $null
    $DownloadFile = $null
    $DownloadErr = $null
    foreach ($url in $CandidateUrls) {
        $fileName = [IO.Path]::GetFileName(([Uri]$url).AbsolutePath)
        $target = Join-Path $TempDir $fileName
        try {
            Invoke-WebRequest -Uri $url -OutFile $target -UseBasicParsing -TimeoutSec 300
            if ((Test-Path $target) -and ((Get-Item $target).Length -gt 0)) {
                $DownloadedUrl = $url
                $DownloadFile = $target
                break
            }
        } catch {
            $DownloadErr = $_
            Write-Host "      候选包暂不可用，尝试回退: $fileName"
        }
    }
    if (-not $DownloadFile) {
        throw "无法下载任何 Windows 更新包: $DownloadErr"
    }
    $AssetFileName = [IO.Path]::GetFileName($DownloadFile)
    Write-Host "      下载完成: $AssetFileName"

    # 3. 使用内置 PowerShell Get-FileHash -Algorithm SHA256 严格校验（彻底摆脱中文 certutil）
    Write-Host "[3/5] 校验 SHA-256 完整性..."
    $ShaUrls = @()
    if ($Meta.PSObject.Properties["sha256"] -and $Meta.sha256) {
        $ShaUrls += [string]$Meta.sha256
    }
    $ShaUrls += "$ReleaseBase/SHA256SUMS.txt"
    $ShaFile = Join-Path $TempDir "SHA256SUMS.txt"
    Download-FileWithFallback -Urls $ShaUrls -OutFile $ShaFile | Out-Null

    $ActualHash = (Get-FileHash -Path $DownloadFile -Algorithm SHA256).Hash.ToLowerInvariant()
    $Matched = $false
    foreach ($line in (Get-Content -Path $ShaFile -Encoding UTF8)) {
        $trimmed = $line.Trim()
        if ($trimmed -match '^([0-9a-fA-F]{64})\s+\*?(.+)$') {
            $expectedHash = $Matches[1].ToLowerInvariant()
            $listedName = [IO.Path]::GetFileName($Matches[2].Trim())
            if ($listedName -ieq $AssetFileName) {
                if ($expectedHash -ne $ActualHash) {
                    throw "SHA-256 校验不匹配！预期=$expectedHash 实际=$ActualHash"
                }
                $Matched = $true
                break
            }
        }
    }
    if (-not $Matched) {
        # 兜底：检查整份 SHA256SUMS.txt 是否存在该哈希
        $rawSums = Get-Content -Path $ShaFile -Raw -Encoding UTF8
        if ($rawSums.ToLowerInvariant() -notmatch [Regex]::Escape($ActualHash)) {
            throw "SHA256SUMS.txt 中未找到 $AssetFileName 的匹配校验值，已拒绝安装。"
        }
    }
    Write-Host "      SHA-256 校验通过: $ActualHash"

    # 4. 执行升级替换
    Write-Host "[4/5] 正在应用更新..."
    Stop-SiwxProcesses

    if ($AssetFileName -like "*-setup.exe") {
        Write-Host "      启动免 UAC 安装程序完成覆盖升级..."
        $proc = Start-Process -FilePath $DownloadFile -ArgumentList @("/SILENT", "/CLOSEAPPLICATIONS", "/NORESTART", "/NORELAUNCH") -Wait -PassThru
        if ($proc.ExitCode -ne 0) {
            throw "安装程序返回非零退出码: $($proc.ExitCode)"
        }
        $LaunchExe = Join-Path $env:LOCALAPPDATA "Programs\StoriesInWX\StoriesInWX.exe"
        if (-not (Test-Path $LaunchExe)) {
            $LaunchExe = Join-Path $AppDir "StoriesInWX.exe"
        }
    } elseif ($AssetFileName -like "*.zip") {
        $ExtractDir = Join-Path $TempDir "extracted"
        Expand-Archive -Path $DownloadFile -DestinationPath $ExtractDir -Force
        $PayloadRoot = $ExtractDir
        if (Test-Path (Join-Path $ExtractDir "StoriesInWX\StoriesInWX.exe")) {
            $PayloadRoot = Join-Path $ExtractDir "StoriesInWX"
        }
        if (-not (Test-Path (Join-Path $PayloadRoot "StoriesInWX.exe"))) {
            throw "便携包结构异常，未找到 StoriesInWX.exe"
        }
        if (Test-Path (Join-Path $AppDir "StoriesInWX.exe")) {
            Copy-Item -Force (Join-Path $AppDir "StoriesInWX.exe") (Join-Path $AppDir "StoriesInWX.backup.exe") -ErrorAction SilentlyContinue
        }
        $DestBackend = Join-Path $AppDir "siwx-backend"
        if (Test-Path $DestBackend) {
            Remove-Item -Recurse -Force $DestBackend
        }
        Copy-Item -Force (Join-Path $PayloadRoot "StoriesInWX.exe") (Join-Path $AppDir "StoriesInWX.exe")
        if (Test-Path (Join-Path $PayloadRoot "siwx-backend")) {
            Copy-Item -Recurse -Force (Join-Path $PayloadRoot "siwx-backend") $DestBackend
        }
        $LaunchExe = Join-Path $AppDir "StoriesInWX.exe"
    } else {
        # 向后兼容旧版单文件 exe 替换
        $LegacyTarget = Join-Path $AppDir "stories-in-wx.exe"
        if (Test-Path $LegacyTarget) {
            Copy-Item -Force $LegacyTarget (Join-Path $AppDir "stories-in-wx.backup.exe") -ErrorAction SilentlyContinue
        }
        Copy-Item -Force $DownloadFile $LegacyTarget
        $LaunchExe = $LegacyTarget
    }

    # 5. 清理并启动新版本
    Write-Host "[5/5] 更新完成，正在启动新版本..."
    if ($LaunchExe -and (Test-Path $LaunchExe)) {
        Start-Process -FilePath $LaunchExe
    }
    Write-Host ""
    Write-Host "============================================"
    Write-Host "  已成功升级至 v$NewVer！"
    Write-Host "============================================"
    Start-Sleep -Seconds 2
    exit 0
} finally {
    Remove-Item -Recurse -Force $TempDir -ErrorAction SilentlyContinue
}
