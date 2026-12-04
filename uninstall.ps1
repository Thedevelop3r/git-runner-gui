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
Start-Process cmd.exe -WindowStyle Hidden -ArgumentList '/c', "timeout /t 2 >nul & rmdir /s /q `"$Dest`""
Write-Host "$AppName uninstalled. (Runners were not modified.)"
