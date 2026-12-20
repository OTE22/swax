# One-line Windows installer for swax:
#   irm https://raw.githubusercontent.com/OTE22/swax/main/scripts/install.ps1 | iex
$ErrorActionPreference = "Stop"

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "Installing uv..." -ForegroundColor Cyan
    irm https://astral.sh/uv/install.ps1 | iex
    $env:Path = "$env:USERPROFILE\.local\bin;$env:USERPROFILE\.cargo\bin;$env:Path"
}

Write-Host "Installing swax globally via uv..." -ForegroundColor Cyan
uv tool install --force git+https://github.com/OTE22/swax.git
Write-Host ""
Write-Host "swax installed! Try:" -ForegroundColor Green
Write-Host '  swax -p "explain this repo"'
Write-Host "  swax"
