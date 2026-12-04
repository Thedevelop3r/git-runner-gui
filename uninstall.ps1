<#
  Removes GitHub Runner Manager (shortcuts, installed files, Settings > Apps entry).
  Your runners are NOT touched.
#>
$ErrorActionPreference = 'SilentlyContinue'
$AppName = 'GitHub Runner Manager'
$AppId   = 'GitHubRunnerManager'
$Dest    = Join-Path $env:LOCALAPPDATA "Programs\$AppId"

Remove-Item (Join-Path ([Environment]::GetFolderPath('Programs')) "$AppName.lnk") -Force
Remove-Item (Join-Path ([Environment]::GetFolderPath('Desktop')) "$AppName.lnk") -Force
Remove-Item "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\$AppId" -Recurse -Force
# The script may be running from inside $Dest, so delete it after this process exits.
$escaped = $Dest.Replace("'", "''")
$cleanup = "Start-Sleep -Seconds 2; Remove-Item -LiteralPath '$escaped' -Recurse -Force -ErrorAction SilentlyContinue"
$enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($cleanup))
Start-Process powershell.exe -WindowStyle Hidden -ArgumentList '-NoProfile', '-NonInteractive', '-EncodedCommand', $enc
Write-Host "$AppName uninstalled. (Runners and settings in %APPDATA%\GitHubRunnerManager were kept.)"
