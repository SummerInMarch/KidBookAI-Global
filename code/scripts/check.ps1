param(
    [ValidateSet("test", "lint", "format", "all")]
    [string]$Task = "all"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$projectPython = Join-Path (Split-Path -Parent $root) "envs\KidBookAI\python.exe"
if (-not (Test-Path $projectPython)) { $projectPython = "python" }
$qualityPython = $projectPython
$savedErrorAction = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $qualityPython -c "import ruff" 2>$null
$ErrorActionPreference = $savedErrorAction
if ($LASTEXITCODE -ne 0) { $qualityPython = "python" }
$env:PYTHONUTF8 = "1"

function Run-Tests { & $projectPython -X utf8 -m unittest discover -s (Join-Path $root "tests") -p "test_*.py" -v }
function Run-Ruff([string[]]$Arguments) { & $qualityPython -m ruff @Arguments }

if ($Task -eq "test" -or $Task -eq "all") { Run-Tests }
if ($Task -eq "lint" -or $Task -eq "all") { Run-Ruff @("check", "backend", "tests") }
if ($Task -eq "format" -or $Task -eq "all") {
    Run-Ruff @("format", "--check", "backend/core/time_utils.py", "backend/core/redaction.py", "backend/core/privacy_files.py")
}
