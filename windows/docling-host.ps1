<# The Docling reader for DocFlow (Word, Excel, PowerPoint, HTML and Outlook files), on this server.

   First run: makes hosts\docling\.venv and installs Docling's slim set (about 400 MB, no AI models), then starts.
   Then:      starts it on 127.0.0.1:8087 (DOCLING_HOST_PORT to change). DocFlow finds it there by itself; for another
              address set "Docling reader address" in DocFlow's Settings (DOCLING_HOST_URL).
   -Install:  only install or update, do not start.
#>
param([switch]$Install)
$ErrorActionPreference = "Stop"
$App = Split-Path -Parent $PSScriptRoot
$Host_ = Join-Path $App "hosts\docling"
$venv = Join-Path $Host_ ".venv"
$vpy = Join-Path $venv "Scripts\python.exe"
if ($Install -or -not (Test-Path $vpy)) {
    $py = $null
    foreach ($c in @(@("py", "-3.12"), @("py", "-3.11"), @("py", "-3.10"), @("python"))) {
        try { & $c[0] @($c | Select-Object -Skip 1) -c "import sys; assert sys.version_info >= (3, 10)" 2>$null; if ($LASTEXITCODE -eq 0) { $py = $c; break } } catch {}
    }
    if (-not $py) { throw "Python 3.10+ not found. Run windows\install.ps1 first." }
    if (-not (Test-Path $vpy)) { & $py[0] @($py | Select-Object -Skip 1) -m venv $venv }
    & $vpy -m pip install --upgrade pip
    & $vpy -m pip install -r (Join-Path $Host_ "requirements.txt")
    if ($LASTEXITCODE -ne 0) { throw "Installing the Docling reader failed - see above." }
    Write-Host "Docling reader installed in $venv" -ForegroundColor Green
    if ($Install) { return }
}
$port = if ($env:DOCLING_HOST_PORT) { $env:DOCLING_HOST_PORT } else { "8087" }
Write-Host "DocFlow's Docling reader on http://127.0.0.1:$port  (Word, Excel, PowerPoint, HTML, Outlook). Ctrl+C to stop." -ForegroundColor Green
Set-Location $Host_
& $vpy -m uvicorn app:app --host 127.0.0.1 --port $port
