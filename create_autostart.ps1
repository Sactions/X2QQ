param([switch]$Remove)

$ErrorActionPreference = 'Stop'
$base = $PSScriptRoot
$startup = [Environment]::GetFolderPath('Startup')
$lnkPath = Join-Path $startup 'X2QQ Autostart.lnk'

if ($Remove) {
    if (Test-Path $lnkPath) {
        Remove-Item $lnkPath -Force
        Write-Host "[OK] Autostart shortcut removed:"
        Write-Host "     $lnkPath"
    } else {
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
    Write-Host "       Run 2_配置向导.bat first, otherwise the launcher will"
    Write-Host "       fall back to a PATH lookup of pythonw.exe."
    Write-Host ""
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
