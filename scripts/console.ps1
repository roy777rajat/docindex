# Operations console (temporary, this PC only): upload, live progress, pause/stop/restart, delete. See docs/console.md
#   .\scripts\console.ps1            asks for the service secret, opens http://127.0.0.1:8800
# The secret stays in the memory of this process. Nothing is written to disk.
param([string]$Region = "eu-west-1", [int]$Port = 8800)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)
$env:PYTHONIOENCODING = "utf-8"
$typed = $false
if (-not $env:SERVICE_AUTH_SECRET) {
  $s = Read-Host "SERVICE_AUTH_SECRET" -AsSecureString
  $env:SERVICE_AUTH_SECRET = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($s))
  $typed = $true
}
try {
  Start-Job -ArgumentList $Port -ScriptBlock { param($p) for ($i = 0; $i -lt 90; $i++) { try { Invoke-WebRequest "http://127.0.0.1:$p/" -UseBasicParsing | Out-Null; Start-Process "http://127.0.0.1:$p/"; return } catch { Start-Sleep 1 } } } | Out-Null
  uv run --python 3.12 --with "boto3>=1.40" --with "neo4j>=5.20,<6" --with "fastapi>=0.110,<1" --with "uvicorn>=0.29,<1" --with "httpx>=0.27,<1" --with "python-multipart>=0.0.9" --with-editable shared python scripts\console\server.py --region $Region --port $Port
} finally { if ($typed) { Remove-Item Env:\SERVICE_AUTH_SECRET -ErrorAction SilentlyContinue }; Get-Job | Remove-Job -Force -ErrorAction SilentlyContinue }
