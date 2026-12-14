# Rebuilds .venv for Funding Terminal with Python 3.14.
# Safe to run any time: it does NOT touch PostgreSQL, .env, migrations or data.
# Typical use: after reinstalling Windows, renaming the Windows user or changing Python.
param(
    [switch]$Force
)

$ErrorActionPreference = "Continue"
$RequiredVersion = "3.14"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvDir = Join-Path $ProjectRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$Constraints = Join-Path $ProjectRoot "constraints-windows-py314.txt"

Set-Location $ProjectRoot

function Write-Step($Message) {
    Write-Host ""
    Write-Host "== $Message =="
}

function Get-PythonVersion([string]$Exe, [string[]]$PrefixArgs = @()) {
    try {
        $out = & $Exe @PrefixArgs -c "import sys; print('%d.%d' % sys.version_info[:2]); print(sys.executable)" 2>$null
    }
    catch {
        return $null
    }
    if ($LASTEXITCODE -ne 0 -or -not $out) {
        return $null
    }
    $lines = @($out)
    return [pscustomobject]@{ Version = $lines[0].Trim(); Executable = $lines[-1].Trim() }
}

function Find-Python314 {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $info = Get-PythonVersion "py" @("-$RequiredVersion")
        if ($info -and $info.Version -eq $RequiredVersion) {
            return $info.Executable
        }
    }
    foreach ($name in @("python", "python3")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        $info = Get-PythonVersion $cmd.Source
        if ($info -and $info.Version -eq $RequiredVersion) {
            return $info.Executable
        }
    }
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python314\python.exe"),
        (Join-Path $env:ProgramFiles "Python314\python.exe")
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) {
            $info = Get-PythonVersion $candidate
            if ($info -and $info.Version -eq $RequiredVersion) {
                return $info.Executable
            }
        }
    }
    return $null
}

function Test-VenvHealthy {
    if (-not (Test-Path -LiteralPath $VenvPython)) {
        return $false
    }
    $info = Get-PythonVersion $VenvPython
    if (-not $info -or $info.Version -ne $RequiredVersion) {
        return $false
    }
    & $VenvPython -c "import funding_terminal" 2>$null
    return ($LASTEXITCODE -eq 0)
}

Write-Step "Python $RequiredVersion"
$BasePython = Find-Python314
if (-not $BasePython) {
    Write-Host "ERROR: Python $RequiredVersion was not found."
    $other = $null
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $other = (& py --list 2>$null) -join "; "
    }
    if ($other) {
        Write-Host "Installed Python versions: $other"
    }
    Write-Host "This project is tested only with Python $RequiredVersion (see constraints-windows-py314.txt)."
    Write-Host "Newer versions such as 3.15 may fail to install pinned packages such as asyncpg."
    Write-Host "Install the latest Python $RequiredVersion.x for Windows 64-bit from https://www.python.org/downloads/windows/"
    Write-Host "and keep the 'py launcher' option enabled. Then run repair_venv.bat again."
    exit 1
}
Write-Host "Using: $BasePython"

Write-Step "Checking .venv"
if (-not $Force -and (Test-VenvHealthy)) {
    Write-Host ".venv is healthy. Nothing to do. Use -Force to rebuild anyway."
    exit 0
}

if (Test-Path -LiteralPath $VenvDir) {
    $cfg = Join-Path $VenvDir "pyvenv.cfg"
    if (Test-Path -LiteralPath $cfg) {
        $homeLine = (Get-Content -LiteralPath $cfg | Where-Object { $_ -match "^home\s*=" } | Select-Object -First 1)
        if ($homeLine) { Write-Host "Old .venv points to: $($homeLine.Split('=', 2)[1].Trim())" }
    }
    Write-Host "Removing old .venv ..."
    Remove-Item -LiteralPath $VenvDir -Recurse -Force -ErrorAction Stop
}

Write-Step "Creating .venv"
& $BasePython -m venv $VenvDir
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $VenvPython)) {
    Write-Host "ERROR: could not create .venv with $BasePython"
    exit 1
}

Write-Step "Installing dependencies"
& $VenvPython -m pip install --upgrade pip
& $VenvPython -m pip install -e ".[dev]" -c $Constraints
if ($LASTEXITCODE -ne 0) {
    Write-Host "ERROR: pip install failed. Check your internet connection and the messages above."
    exit 1
}

Write-Step "Verifying"
& $VenvPython -c "import funding_terminal, asyncpg, fastapi, uvicorn; print('imports OK')"
if ($LASTEXITCODE -ne 0) {
    Write-Host "ERROR: .venv was created, but the project cannot be imported."
    exit 1
}

Write-Host ""
Write-Host ".venv is ready. PostgreSQL and .env were not changed."
exit 0
