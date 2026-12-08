$ErrorActionPreference = 'Stop'
try {
  $dest = Join-Path $env:LOCALAPPDATA 'SugarSheetStudio'
  New-Item -ItemType Directory -Force -Path (Join-Path $dest 'lib') | Out-Null
  Copy-Item -Path (Join-Path $PSScriptRoot 'sugar-sheet-studio.html'), (Join-Path $PSScriptRoot 'sugar-sheet-studio.ico'), (Join-Path $PSScriptRoot 'logo.jpg'), (Join-Path $PSScriptRoot 'logo-mark.jpg') -Destination $dest -Force
  Copy-Item -Path (Join-Path $PSScriptRoot 'lib\*') -Destination (Join-Path $dest 'lib') -Force

  $candidates = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe"
  )
  $browser = $candidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
  if (-not $browser) { throw 'Chrome was not found on this computer.' }

  $url = ([System.Uri](Join-Path $dest 'sugar-sheet-studio.html')).AbsoluteUri
  $ws = New-Object -ComObject WScript.Shell
  $name = 'סטודיו דפי סוכר.lnk'
  foreach ($folder in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))) {
    $lnk = $ws.CreateShortcut((Join-Path $folder $name))
    $lnk.TargetPath = $browser
    $lnk.Arguments = "--app=`"$url`""
    $lnk.IconLocation = (Join-Path $dest 'sugar-sheet-studio.ico')
    $lnk.WorkingDirectory = $dest
    $lnk.Description = 'סטודיו דפי סוכר'
    $lnk.Save()
  }
  Write-Host ''
  Write-Host 'ההתקנה הסתיימה! בשולחן העבודה יש סמל חדש: סטודיו דפי סוכר' -ForegroundColor Green
  Start-Process -FilePath $browser -ArgumentList "--app=`"$url`""
} catch {
  Write-Host ('שגיאה: ' + $_.Exception.Message) -ForegroundColor Red
}
