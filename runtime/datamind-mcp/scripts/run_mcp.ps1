# Start the bundled MCP server. Stdout is reserved for JSON-RPC.
$ErrorActionPreference = 'Stop'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = (Resolve-Path (Join-Path $ScriptDir '..')).Path
$Runner = Join-Path $ScriptDir 'run_mcp.py'

if ($env:DATAMIND_PYTHON -and (Test-Path -LiteralPath $env:DATAMIND_PYTHON)) {
    & $env:DATAMIND_PYTHON $Runner
    exit $LASTEXITCODE
}

$VenvPython = Join-Path $Root '.venv\Scripts\python.exe'
if (Test-Path -LiteralPath $VenvPython) {
    & $VenvPython $Runner
    exit $LASTEXITCODE
}

$Python = Get-Command python -ErrorAction SilentlyContinue
if ($Python) {
    & $Python.Source $Runner
    exit $LASTEXITCODE
}

$Py = Get-Command py -ErrorAction SilentlyContinue
if ($Py) {
    & $Py.Source -3 $Runner
    exit $LASTEXITCODE
}

[Console]::Error.WriteLine('datamind-mcp: no Python interpreter found. Set DATAMIND_PYTHON.')
exit 1
