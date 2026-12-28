# Sets up msgb on Windows. Run it again to update.
#   .\install.ps1            (or double-click install.cmd)
# Creates %USERPROFILE%\.msgb\venv, the command .msgb\bin\msgb.exe, and the skill for your agents, and adds
# .msgb\bin to your user PATH (skip that with -NoPath). No administrator rights needed.
param([switch]$NoPath)
$ErrorActionPreference = 'Stop'
$root = Join-Path $env:USERPROFILE '.msgb'
$bin = Join-Path $root 'bin'
$venv = Join-Path $root 'venv'

function Invoke-Checked([string]$what, [string]$exe, [string[]]$arguments) {
    & $exe @arguments
    if ($LASTEXITCODE -ne 0) { throw "$what failed. If msgb is running, close it and try again." }
}

# The "python" that Windows ships only opens the Store, so try each one before using it.
$python = $null
foreach ($candidate in @(@('py', '-3'), @('python'), @('python3'))) {
    if (-not (Get-Command $candidate[0] -ErrorAction SilentlyContinue)) { continue }
    $extra = @($candidate | Select-Object -Skip 1)
    $found = $null
    try {
        $ErrorActionPreference = 'Continue'
        $code = 'import sys, sqlite3, venv, ensurepip; print(sys.executable if sys.version_info >= (3, 10) else str())'
        $found = & $candidate[0] @extra -c $code 2>$null
    } catch { } finally { $ErrorActionPreference = 'Stop' }
    if ($LASTEXITCODE -eq 0 -and $found) { $python = "$found".Trim(); break }
}
if (-not $python) {
    Write-Host 'msgb needs Python 3.10 or later. Install it from https://www.python.org/downloads/ or run:'
    Write-Host '  winget install Python.Python.3.13'
    exit 1
}

# Its own Python environment, so a project's active one can't get in the way.
New-Item -ItemType Directory -Force $root, $bin | Out-Null
Invoke-Checked 'Creating the Python environment' $python @('-m', 'venv', '--clear', $venv)
Invoke-Checked 'Installing msgb' (Join-Path $venv 'Scripts\python.exe') `
    @('-m', 'pip', 'install', '--quiet', '--disable-pip-version-check', $PSScriptRoot)
# Only msgb.exe goes on the PATH, not this environment's python.exe.
Copy-Item -Force (Join-Path $venv 'Scripts\msgb.exe') $bin
$exe = Join-Path $bin 'msgb.exe'
Invoke-Checked 'Running msgb' $exe @('who') | Out-Null
Write-Host "Installed the command  $exe"

# Claude Code reads the first folder; Codex and Gemini CLI read the second.
foreach ($skills in '.claude\skills', '.agents\skills') {
    $target = Join-Path $env:USERPROFILE "$skills\msgb"
    New-Item -ItemType Directory -Force $target | Out-Null
    Copy-Item -Force (Join-Path $PSScriptRoot 'skills\msgb\SKILL.md') $target
    Write-Host "Installed the skill    $target"
}

if (-not $NoPath) {
    # Read and write it unexpanded, so entries like %SystemRoot% stay as they are.
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')
    $path = [string]$key.GetValue('Path', '', 'DoNotExpandEnvironmentNames')
    if (($path -split ';') -notcontains $bin) {
        $key.SetValue('Path', (@($path.TrimEnd(';'), $bin) | Where-Object { $_ }) -join ';', 'ExpandString')
        # Setting any variable this way tells Windows that the environment changed.
        [Environment]::SetEnvironmentVariable('MSGB_INSTALL', $null, 'User')
        Write-Host "`nAdded $bin to your PATH. Open a new terminal to use msgb."
    }
    $key.Close()
}
Write-Host "`nStart with:  msgb create myproject  and then  msgb chat myproject"
