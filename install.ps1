<#
  Installs GitHub Runner Manager for the current user (no admin needed):
    - copies the app to %LOCALAPPDATA%\Programs\GitHubRunnerManager
    - creates a Start Menu shortcut (and optionally a desktop shortcut)
    - registers it under Settings > Apps so it can be uninstalled from there

  Usage (from this folder):
    powershell -ExecutionPolicy Bypass -File .\install.ps1            # Start Menu only
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -Desktop   # + desktop shortcut
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -RunAsAdmin
        # shortcut always starts elevated: one UAC prompt at launch instead of one per service action
#>
param(
    [switch]$Desktop,
    [switch]$RunAsAdmin
)
$ErrorActionPreference = 'Stop'

$AppName   = 'GitHub Runner Manager'
$AppId     = 'GitHubRunnerManager'
$Src       = $PSScriptRoot
$Dest      = Join-Path $env:LOCALAPPDATA "Programs\$AppId"
$StartMenu = Join-Path ([Environment]::GetFolderPath('Programs')) "$AppName.lnk"
$DeskLnk   = Join-Path ([Environment]::GetFolderPath('Desktop')) "$AppName.lnk"

# --- find a GUI Python (pythonw.exe) with tkinter -----------------------------
$python = $null
foreach ($cand in @('py', 'python', 'python3')) {
    $cmd = Get-Command $cand -ErrorAction SilentlyContinue
    if (-not $cmd) { continue }
    $exe = & $cmd.Source -c "import sys, tkinter; print(sys.executable)" 2>$null
    if ($LASTEXITCODE -eq 0 -and $exe) { $python = $exe.Trim(); break }
}
if (-not $python) { throw 'Python 3 with tkinter was not found. Install it from python.org (tick "tcl/tk").' }
$pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { $pythonw = $python }
Write-Host "Using Python: $pythonw"

# --- copy files (keep an existing settings file) ------------------------------
New-Item -ItemType Directory -Force -Path $Dest | Out-Null
foreach ($f in @('runner_manager.py', 'rm_core.py', 'rm_platform.py', 'uninstall.ps1', 'README.md')) {
    $p = Join-Path $Src $f
    if (Test-Path $p) { Copy-Item $p $Dest -Force }
}
$Script = Join-Path $Dest 'runner_manager.py'
$Icon   = Join-Path $Dest 'runner_manager.ico'
& $python $Script --write-icon $Icon
if ($LASTEXITCODE -ne 0) { throw "Failed to generate icon at $Icon" }
Write-Host "Installed to: $Dest"

# --- shortcuts ------------------------------------------------------------------
function New-Shortcut([string]$Path) {
    $sh  = New-Object -ComObject WScript.Shell
    $lnk = $sh.CreateShortcut($Path)
    $lnk.TargetPath       = $pythonw
    $lnk.Arguments        = "`"$Script`""
    $lnk.WorkingDirectory = $Dest
    $lnk.IconLocation     = "$Icon,0"
    $lnk.Description      = 'Manage GitHub Actions self-hosted runners'
    $lnk.Save()
    if ($RunAsAdmin) {
        # set the "Run as administrator" flag (byte 0x15, bit 0x20) in the .lnk header
        $bytes = [IO.File]::ReadAllBytes($Path)
        $bytes[0x15] = $bytes[0x15] -bor 0x20
        [IO.File]::WriteAllBytes($Path, $bytes)
    }
    Write-Host "Shortcut: $Path"
}
New-Shortcut $StartMenu
if ($Desktop) { New-Shortcut $DeskLnk }

# --- Settings > Apps entry (per-user) -------------------------------------------
$key = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\$AppId"
New-Item -Path $key -Force | Out-Null
$un = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$Dest\uninstall.ps1`""
Set-ItemProperty $key -Name DisplayName     -Value $AppName
Set-ItemProperty $key -Name DisplayIcon     -Value $Icon
Set-ItemProperty $key -Name Publisher       -Value 'local'
$verOut = & $python $Script --version
if ($LASTEXITCODE -ne 0) { throw "Failed to query application version" }
$ver = ($verOut | Select-Object -First 1) -replace '.*\s', ''
Set-ItemProperty $key -Name DisplayVersion  -Value $ver
Set-ItemProperty $key -Name InstallLocation -Value $Dest
Set-ItemProperty $key -Name UninstallString -Value $un
Set-ItemProperty $key -Name NoModify -Value 1 -Type DWord
Set-ItemProperty $key -Name NoRepair -Value 1 -Type DWord

Write-Host "`nDone. Press Start and type 'GitHub Runner Manager'." -ForegroundColor Green
