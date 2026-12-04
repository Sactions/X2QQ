param([switch]$Remove)

$ErrorActionPreference = 'Stop'
$base = $PSScriptRoot
$startup = [Environment]::GetFolderPath('Startup')
# 与启动文件夹里现有的名字保持一致，避免出现两个自启项
$lnkPath = Join-Path $startup 'X2QQ 自启.lnk'
$legacyPath = Join-Path $startup 'X2QQ Autostart.lnk'   # 旧版本用过的英文名

if ($Remove) {
    $removed = 0
    foreach ($p in @($lnkPath, $legacyPath)) {
        if (Test-Path $p) {
            Remove-Item $p -Force
            Write-Host "[OK] Autostart shortcut removed:"
            Write-Host "     $p"
            $removed++
        }
    }
    if ($removed -eq 0) {
        Write-Host "[INFO] No autostart shortcut found at:"
        Write-Host "       $lnkPath"
    }
    return
}

$vbs = Join-Path $base 'start_boot.vbs'
if (-not (Test-Path $vbs)) {
    Write-Host "[ERROR] start_boot.vbs not found next to this script:"
    Write-Host "        $vbs"
    exit 1
}

if (-not (Test-Path (Join-Path $base 'pythonw_path.txt'))) {
    Write-Host "[WARN] pythonw_path.txt is missing."
    Write-Host "       Run the config wizard first, otherwise the launcher will"
    Write-Host "       fall back to a PATH lookup of pythonw.exe."
    Write-Host ""
}

# 清掉旧英文名，避免重复自启
if (Test-Path $legacyPath) {
    Remove-Item $legacyPath -Force
    Write-Host "[INFO] Removed legacy shortcut: $legacyPath"
}

$ws = New-Object -ComObject WScript.Shell
$lnk = $ws.CreateShortcut($lnkPath)
$lnk.TargetPath = "$env:SystemRoot\System32\wscript.exe"
$lnk.Arguments = '"' + $vbs + '"'
$lnk.WorkingDirectory = $base
$lnk.Description = 'X to QQ monitor autostart'
$lnk.IconLocation = "$env:SystemRoot\System32\wscript.exe,0"
$lnk.WindowStyle = 7
$lnk.Save()

Write-Host "[OK] Autostart shortcut created:"
Write-Host "     $lnkPath"
Write-Host ""
Write-Host "     Target : $($lnk.TargetPath)"
Write-Host "     Args   : $($lnk.Arguments)"
Write-Host "     WorkDir: $($lnk.WorkingDirectory)"
Write-Host ""
Write-Host "It runs at next logon. To start right now, double-click start_boot.vbs."
