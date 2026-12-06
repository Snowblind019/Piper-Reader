# Removes Piper Reader: the program folder, the Start Menu shortcut and the
# Settings > Apps entry. Asks before deleting your settings and the voice.
# Windows runs this when you pick Uninstall in Settings > Apps.

$ErrorActionPreference = 'Stop'

$AppName      = 'Piper Reader'
$InstallDir   = Join-Path $env:LOCALAPPDATA 'Programs\Piper Reader'
$ShortcutPath = Join-Path ([Environment]::GetFolderPath('Programs')) 'Piper Reader.lnk'
$UninstallKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\PiperReader'
$ConfigDir    = Join-Path $env:LOCALAPPDATA 'PiperReader'   # settings, saved text, log
$DataDir      = Join-Path $env:APPDATA 'PiperReader'        # downloaded voice

function Get-RunningApp {
    Get-Process -Name python, pythonw -ErrorAction SilentlyContinue | Where-Object {
        $_.Path -and $_.Path.StartsWith($InstallDir + '\', [StringComparison]::OrdinalIgnoreCase)
    }
}

Write-Host "Uninstalling $AppName"
Write-Host ''

# Ask a running Piper Reader to close itself (it listens on a named pipe).
try {
    $pipeName = 'PiperReader-' + ($env:USERNAME -replace '[^A-Za-z0-9_.-]', '_')
    $pipe = New-Object System.IO.Pipes.NamedPipeClientStream('.', $pipeName, [System.IO.Pipes.PipeDirection]::Out)
    $pipe.Connect(500)
    $writer = New-Object System.IO.StreamWriter($pipe)
    $writer.WriteLine('quit')
    $writer.Flush()
    $pipe.Dispose()
    Start-Sleep -Seconds 2
} catch { }

while (Get-RunningApp) {
    Read-Host 'Piper Reader is open. Close it, then press Enter' | Out-Null
}

Remove-Item -LiteralPath $ShortcutPath -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath $UninstallKey -Recurse -Force -ErrorAction SilentlyContinue

# Step out of the folder before deleting it (this script lives in it).
Set-Location -LiteralPath $env:TEMP
[Environment]::CurrentDirectory = $env:TEMP
if (Test-Path -LiteralPath $InstallDir) {
    try {
        Remove-Item -LiteralPath $InstallDir -Recurse -Force
    } catch {
        Write-Host "Couldn't delete everything in $InstallDir" -ForegroundColor Yellow
        Write-Host "Delete that folder by hand. ($($_.Exception.Message))"
    }
}

$answer = Read-Host 'Also delete your settings, saved text and the downloaded voice? (y/N)'
if ($answer -match '^(y|yes)$') {
    Remove-Item -LiteralPath $ConfigDir, $DataDir -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host 'Settings and voice deleted.'
}

Write-Host ''
Write-Host "$AppName has been removed." -ForegroundColor Green
Read-Host 'Press Enter to close' | Out-Null
