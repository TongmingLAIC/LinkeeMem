# Regenerate integrations/mcp.json for this operating system.
$ErrorActionPreference = 'Stop'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = (Resolve-Path (Join-Path $ScriptDir '..')).Path
$Renderer = Join-Path $ScriptDir 'render_mcp_config.py'
$VenvPython = Join-Path $Root '.venv\Scripts\python.exe'
if (Test-Path -LiteralPath $VenvPython) {
    & $VenvPython $Renderer
} else {
    python $Renderer
}
exit $LASTEXITCODE
