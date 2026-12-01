# ININ 6005 -- Windows bootstrap for the four-factor experiment.
# Requires Windows 11 with WinGet (App Installer). Run from PowerShell.
$ErrorActionPreference = 'Stop'

$runner = Join-Path $PSScriptRoot 'ININ6005_runner_commented.py'
if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) {
    throw "Runner not found beside this script: $runner"
}

function Test-Python312([string]$candidate) {
    if (-not $candidate -or -not (Test-Path -LiteralPath $candidate -PathType Leaf)) {
        return $false
    }
    try {
        & $candidate -c 'import sys; assert sys.version_info[:2] == (3, 12); import tkinter' 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Find-Python312 {
    # Check the standard locations for the python.org WinGet package.
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'),
        (Join-Path $env:ProgramFiles 'Python312\python.exe'),
        (Join-Path ${env:ProgramFiles(x86)} 'Python312\python.exe')
    )
    foreach ($candidate in $candidates) {
        if (Test-Python312 $candidate) { return $candidate }
    }

    # An existing launcher may know about a nonstandard installation.
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        try {
            $candidate = (& py.exe -3.12 -c 'import sys; print(sys.executable)' 2>$null | Select-Object -First 1)
            if ($candidate -and (Test-Python312 $candidate.Trim())) {
                return $candidate.Trim()
            }
        } catch { }
    }
    return $null
}

function Find-7Zip {
    $candidates = @(
        (Join-Path $env:ProgramFiles '7-Zip\7z.exe'),
        (Join-Path ${env:ProgramFiles(x86)} '7-Zip\7z.exe')
    )
    $onPath = Get-Command 7z.exe -ErrorAction SilentlyContinue
    if ($onPath) { $candidates += $onPath.Source }
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return $candidate
        }
    }
    return $null
}

function Assert-7Zip2600([string]$candidate) {
    $output = (& $candidate i 2>&1) -join "`n"
    if ($LASTEXITCODE -ne 0 -or
        $output -notmatch '7-Zip[^\r\n]*26\.00' -or
        $output -notmatch 'LZMA2') {
        throw "Wrong or unusable 7-Zip at '$candidate'. Required: 26.00 with LZMA2."
    }
}

$python = Find-Python312
$zip = Find-7Zip

if (-not $python -or -not $zip) {
    if (-not (Get-Command winget.exe -ErrorAction SilentlyContinue)) {
        throw 'WinGet is unavailable. Install/enable Windows App Installer first.'
    }
}

if (-not $python) {
    Write-Host 'Installing Python 3.12 (including Tkinter)...'
    & winget.exe install --id Python.Python.3.12 --exact --source winget `
        --silent --accept-package-agreements --accept-source-agreements
    if ($LASTEXITCODE -ne 0) { throw "Python installation failed (code $LASTEXITCODE)." }
    $python = Find-Python312
    if (-not $python) { throw 'Python 3.12 with Tkinter could not be verified after installation.' }
}

if (-not $zip) {
    Write-Host 'Installing 7-Zip 26.00 (Windows may ask for administrator approval)...'
    & winget.exe install --id 7zip.7zip --exact --version 26.00 --source winget `
        --silent --accept-package-agreements --accept-source-agreements
    if ($LASTEXITCODE -ne 0) { throw "7-Zip installation failed (code $LASTEXITCODE)." }
    $zip = Find-7Zip
    if (-not $zip) { throw '7-Zip could not be found after installation.' }
}

# If a different version is installed, stop rather than silently changing it.
Assert-7Zip2600 $zip

# The runner searches 7zz before 7z. Refuse an incompatible 7zz on PATH.
$other7zz = Get-Command 7zz.exe -ErrorAction SilentlyContinue
if ($other7zz) { Assert-7Zip2600 $other7zz.Source }

# Ensure the Python GUI finds the verified 7z.exe before another 7z.exe.
$env:PATH = "$(Split-Path -Parent $zip);$env:PATH"
Write-Host "Python: $python"
Write-Host "7-Zip:  $zip"
Write-Host 'Starting the four-factor experiment GUI...'
& $python $runner
if ($LASTEXITCODE -ne 0) { throw "Experiment runner failed (code $LASTEXITCODE)." }
