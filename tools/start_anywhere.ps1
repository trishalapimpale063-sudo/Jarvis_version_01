param([string]$Python = "python", [switch]$Check)

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Push-Location $root
$previousPath = $env:PYTHONPATH
try {
    # Use the same dependency order for the relay and the rest of JARVIS.
    $deps = Join-Path $root ".test-deps"
    if (Test-Path -LiteralPath $deps -PathType Container) {
        $env:PYTHONPATH = (@($deps, $previousPath) -ne "") -join [IO.Path]::PathSeparator
    }
    $bootstrap = @'
import os
import runpy
import site
import sys

if os.path.isdir('.test-deps'):
    site.addsitedir(os.path.abspath('.test-deps'))
import fastapi, uvicorn
if sys.argv[1] == 'check':
    from anywhere.private import PrivateRelay
    from anywhere.relay import create_app
    print('Anywhere relay imports passed.')
else:
    runpy.run_path('main.py', run_name='__main__')
'@
    $mode = if ($Check) { "check" } else { "start" }
    & $Python -c $bootstrap $mode
    exit $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $previousPath
    Pop-Location
}
