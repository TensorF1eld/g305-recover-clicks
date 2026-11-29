# Creates a "G305 Low Debounce" shortcut on your Desktop (handles OneDrive-redirected Desktops).
$ErrorActionPreference = "Stop"
$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Script = Join-Path $AppDir "g305_app.pyw"
$Icon = Join-Path $AppDir "g305_app.ico"

$pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pythonw) {
    throw "pythonw.exe not found. Install Python 3.11+ from python.org (tick 'Add python.exe to PATH')."
}

$Desktop = [Environment]::GetFolderPath("Desktop")
$Lnk = Join-Path $Desktop "G305 Low Debounce.lnk"

$wsh = New-Object -ComObject WScript.Shell
$sc = $wsh.CreateShortcut($Lnk)
$sc.TargetPath = $pythonw
$sc.Arguments = "`"$Script`""
$sc.WorkingDirectory = $AppDir
if (Test-Path $Icon) { $sc.IconLocation = "$Icon,0" }
$sc.Description = "G305 Hardware Low-Debounce Helper"
$sc.Save()

Write-Host "Created shortcut: $Lnk"
