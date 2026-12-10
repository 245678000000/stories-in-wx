<#
.SYNOPSIS
    编译 Windows 原生 WebView2 桌面壳（StoriesInWX.exe）。
.DESCRIPTION
    1. 自动从 siwx/__init__.py 读取版本号（或使用 -Version 显式指定）；
    2. 自动从 NuGet 官方源下载并缓存 Microsoft.Web.WebView2（提取 WebView2.h + WebView2LoaderStatic.lib）；
    3. 使用 CMake + MSVC Release 编译轻量级原生可执行文件（静态链接 CRT /MT 与 WebView2LoaderStatic.lib）；
    4. 将编译完成的 StoriesInWX.exe 复制到输出目录并校验产物存在。
#>
[CmdletBinding()]
param(
    [string]$Configuration = "Release",
    [ValidateSet("x64", "ARM64", "Win32")]
    [string]$Arch = "x64",
    [string]$Version = "",
    [string]$WebView2Version = "1.0.2903.40",
    [string]$IconPath = "",
    [string]$OutDir = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$WinAppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $WinAppDir

# 1. 解析版本号（唯一来源：siwx/__init__.py）
if ([string]::IsNullOrWhiteSpace($Version)) {
    $InitPy = Join-Path $RepoRoot "siwx\__init__.py"
    if (Test-Path $InitPy) {
        $Match = Select-String -Path $InitPy -Pattern '__version__\s*=\s*["'']([^"'']+)["'']' | Select-Object -First 1
        if ($Match) {
            $Version = $Match.Matches[0].Groups[1].Value
        }
    }
}
if ([string]::IsNullOrWhiteSpace($Version)) {
    $Version = "5.13.0"
}
$Version = $Version.TrimStart("v")
Write-Host "[win-app] 目标版本: v$Version ($Configuration / $Arch)"

# 2. 解析并校验图标路径（优先 win-app/stories-in-wx.ico，其次 packaging/app.ico）
if ([string]::IsNullOrWhiteSpace($IconPath)) {
    $Candidate1 = Join-Path $WinAppDir "stories-in-wx.ico"
    $Candidate2 = Join-Path $RepoRoot "packaging\app.ico"
    if (Test-Path $Candidate1) {
        $IconPath = $Candidate1
    } elseif (Test-Path $Candidate2) {
        $IconPath = $Candidate2
    } else {
        throw "未找到 Windows 应用图标 (.ico)：请先生成 win-app/stories-in-wx.ico 或保留 packaging/app.ico"
    }
}
$IconPath = (Resolve-Path $IconPath).Path
Write-Host "[win-app] 使用图标: $IconPath"

# 3. 下载并缓存官方 Microsoft.Web.WebView2 NuGet 包
$CacheRoot = Join-Path $WinAppDir ".cache\webview2"
$NugetExtractDir = Join-Path $CacheRoot $WebView2Version
$WebView2ArchDir = switch ($Arch) {
    "ARM64" { "arm64" }
    "Win32" { "x86" }
    default { "x64" }
}
$ExpectedHeader = Join-Path $NugetExtractDir "build\native\include\WebView2.h"
$ExpectedLib = Join-Path $NugetExtractDir "build\native\$WebView2ArchDir\WebView2LoaderStatic.lib"

if (-not ((Test-Path $ExpectedHeader) -and (Test-Path $ExpectedLib))) {
    New-Item -ItemType Directory -Force -Path $CacheRoot | Out-Null
    $NupkgUrl = "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/$WebView2Version/microsoft.web.webview2.$WebView2Version.nupkg"
    $TmpZip = Join-Path $CacheRoot "webview2-$WebView2Version.zip"

    Write-Host "[win-app] 正在下载 Microsoft.Web.WebView2 $WebView2Version ..."
    try {
        Invoke-WebRequest -Uri $NupkgUrl -OutFile $TmpZip -UseBasicParsing
    } catch {
        # 若固定版本不可达，动态查询 NuGet 索引获取最新稳定版
        Write-Warning "[win-app] 固定版本 $WebView2Version 下载失败，尝试查询 NuGet 最新稳定版..."
        $Index = Invoke-RestMethod -Uri "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/index.json" -UseBasicParsing
        $Latest = ($Index.versions | Where-Object { $_ -notmatch "-" } | Select-Object -Last 1)
        if (-not $Latest) {
            throw "无法从 NuGet 获取 Microsoft.Web.WebView2 版本列表"
        }
        $WebView2Version = $Latest
        $NugetExtractDir = Join-Path $CacheRoot $WebView2Version
        $ExpectedHeader = Join-Path $NugetExtractDir "build\native\include\WebView2.h"
        $ExpectedLib = Join-Path $NugetExtractDir "build\native\$WebView2ArchDir\WebView2LoaderStatic.lib"
        $TmpZip = Join-Path $CacheRoot "webview2-$WebView2Version.zip"
        $NupkgUrl = "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/$WebView2Version/microsoft.web.webview2.$WebView2Version.nupkg"
        Write-Host "[win-app] 回退下载 Microsoft.Web.WebView2 $WebView2Version ..."
        Invoke-WebRequest -Uri $NupkgUrl -OutFile $TmpZip -UseBasicParsing
    }

    if (Test-Path $NugetExtractDir) {
        Remove-Item -Recurse -Force $NugetExtractDir
    }
    Expand-Archive -Path $TmpZip -DestinationPath $NugetExtractDir -Force
    Remove-Item -Force $TmpZip -ErrorAction SilentlyContinue
}

if (-not ((Test-Path $ExpectedHeader) -and (Test-Path $ExpectedLib))) {
    throw "WebView2 NuGet 包结构异常：缺少 WebView2.h 或 WebView2LoaderStatic.lib ($NugetExtractDir)"
}
Write-Host "[win-app] WebView2 SDK 就绪: $NugetExtractDir"

# 4. 使用 CMake + MSVC 构建
$BuildDir = Join-Path $WinAppDir "build-$Arch"
$CmakeArgs = @(
    "-S", $WinAppDir,
    "-B", $BuildDir,
    "-A", $Arch,
    "-DSIWX_VERSION=$Version",
    "-DWEBVIEW2_NUGET_DIR=$NugetExtractDir",
    "-DSIWX_ICON_PATH=$IconPath"
)

# 在安装了 VS2022 的环境（如 GitHub Actions windows-latest）显式指定生成器
$VsWhere = Join-Path ${env:ProgramFiles(x86)} "Microsoft Visual Studio\Installer\vswhere.exe"
if (Test-Path $VsWhere) {
    $Vs2022 = & $VsWhere -version "[17.0,18.0)" -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath | Select-Object -First 1
    if ($Vs2022) {
        $CmakeArgs = @("-G", "Visual Studio 17 2022") + $CmakeArgs
    }
}

Write-Host "[win-app] 配置 CMake 工程..."
& cmake @CmakeArgs
if ($LASTEXITCODE -ne 0) {
    throw "CMake 配置失败（退出码 $LASTEXITCODE）"
}

Write-Host "[win-app] 编译原生壳 ($Configuration)..."
& cmake --build $BuildDir --config $Configuration --parallel
if ($LASTEXITCODE -ne 0) {
    throw "CMake 编译失败（退出码 $LASTEXITCODE）"
}

$BuiltExe = Join-Path $BuildDir "$Configuration\StoriesInWX.exe"
if (-not (Test-Path $BuiltExe)) {
    $BuiltExe = Join-Path $BuildDir "StoriesInWX.exe"
}
if (-not (Test-Path $BuiltExe)) {
    throw "未找到编译产物 StoriesInWX.exe（目录：$BuildDir）"
}

# 5. 输出到目标目录
if ([string]::IsNullOrWhiteSpace($OutDir)) {
    $OutDir = Join-Path $RepoRoot "dist\StoriesInWX"
}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$DestExe = Join-Path $OutDir "StoriesInWX.exe"
Copy-Item -Force $BuiltExe $DestExe

$SizeKB = [Math]::Round((Get-Item $DestExe).Length / 1KB, 1)
Write-Host "[win-app] 构建完成: $DestExe ($SizeKB KB)"
