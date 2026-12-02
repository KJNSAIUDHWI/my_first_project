# -*- coding: utf-8 -*-
# 编译原生轻量启动器「自动改卷工作台.exe」并在桌面创建快捷方式
$ErrorActionPreference = "Stop"

$ToolDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent (Split-Path -Parent $ToolDir)
$CsFile  = Join-Path $ToolDir "launcher.cs"
$ExeFile = Join-Path $RootDir "自动改卷工作台.exe"
$TmpExe  = Join-Path $RootDir "自动改卷工作台.exe.new"
$OldExe  = Join-Path $RootDir "自动改卷工作台.exe.old"

$csc = Get-ChildItem "C:\Windows\Microsoft.NET\Framework64\v4*\csc.exe" -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullName
if (-not $csc) {
    $csc = Get-ChildItem "C:\Windows\Microsoft.NET\Framework\v4*\csc.exe" -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullName
}
if (-not $csc) {
    throw "未找到 Windows 内置 csc.exe (.NET 4.x)"
}

Write-Host "正在编译启动器：$ExeFile"
$wvCandidates = @(
    (Join-Path $ToolDir "webview2"),
    $RootDir
)
try {
    $pyWv = & python -c "import webview, pathlib; print(pathlib.Path(webview.__file__).parent / 'lib')" 2>$null
    if ($pyWv) { $wvCandidates += $pyWv.Trim() }
} catch {}
$wvDir = $wvCandidates | Where-Object {
    $_ -and (Test-Path (Join-Path $_ "Microsoft.Web.WebView2.Core.dll")) -and (Test-Path (Join-Path $_ "Microsoft.Web.WebView2.WinForms.dll"))
} | Select-Object -First 1
if (-not $wvDir) {
    throw "未找到 Microsoft.Web.WebView2.*.dll（可先 pip install pywebview 或将 WebView2 DLL 放入 apps\workbench\webview2）"
}
if (Test-Path $TmpExe) { Remove-Item $TmpExe -Force -ErrorAction SilentlyContinue }
& $csc /nologo /target:winexe /platform:x64 /optimize+ /utf8output `
    /r:System.Windows.Forms.dll /r:System.Drawing.dll /r:System.Web.Extensions.dll `
    /r:"$wvDir\Microsoft.Web.WebView2.Core.dll" /r:"$wvDir\Microsoft.Web.WebView2.WinForms.dll" `
    /out:$TmpExe $CsFile
if ($LASTEXITCODE -ne 0) { throw "编译 launcher.cs 失败" }

try {
    Move-Item -Path $TmpExe -Destination $ExeFile -Force -ErrorAction Stop
} catch {
    if (Test-Path $OldExe) { Remove-Item $OldExe -Force -ErrorAction SilentlyContinue }
    if (Test-Path $ExeFile) { Rename-Item -Path $ExeFile -NewName "自动改卷工作台.exe.old" -Force }
    Move-Item -Path $TmpExe -Destination $ExeFile -Force
    Write-Host "提示：检测到旧版启动器正在运行，已安全热替换为新版（旧文件将在下次启动自动清理）"
}

$Desktop = [Environment]::GetFolderPath("Desktop")
$LnkPath = Join-Path $Desktop "自动改卷工作台.lnk"
$Wsh = New-Object -ComObject WScript.Shell
$Sc = $Wsh.CreateShortcut($LnkPath)
$Sc.TargetPath = $ExeFile
$Sc.WorkingDirectory = $RootDir
$Sc.Description = "启动自动改卷工作台（环境自检、数据入库、多人协作总览）"
$Sc.Save()

Write-Host "已完成："
Write-Host "  启动器：$ExeFile"
Write-Host "  桌面快捷方式：$LnkPath"
