# Build script for the SENG 691 Group 4 PaperQA2 agent (Phase 3), for Windows PowerShell.
# The same targets exist in the Makefile for `make` users.
#
#     powershell -ExecutionPolicy Bypass -File .\build.ps1 <target>
#
# Typical first build on a new PC (see MY_SETUP_LOG.md for every step explained):
#     .\build.ps1 setup      # Python environment and pinned packages (10-20 min)
#     .\build.ps1 papers     # demo and test papers from arXiv, settings profiles
#     .\build.ps1 test       # offline tests (free)
#     $env:ANTHROPIC_API_KEY = "sk-ant-api03-..."
#     .\build.ps1 demo       # one question with every feature on (a few cents)
#
# Targets that ask questions use your own ANTHROPIC_API_KEY and cost money; the
# cost is printed before they start. All other targets are free.

param(
    [Parameter(Position = 0)][string]$Target = "help",
    [Parameter(Position = 1)][string]$Question = "How can tool-using AI agents be attacked through indirect prompt injection?"
)

$ErrorActionPreference = "Stop"
$Repo = $PSScriptRoot
Set-Location $Repo
$Venv = Join-Path $Repo ".venv"
$Python = Join-Path $Venv "Scripts\python.exe"
$env:PYTHONUTF8 = "1"

function Write-Step([string]$Text) { Write-Host "`n=== $Text ===" -ForegroundColor Cyan }

function Assert-Venv {
    if (-not (Test-Path $Python)) {
        Write-Host "No .venv yet: run  .\build.ps1 setup  first." -ForegroundColor Red
        exit 1
    }
    # pqa and the other tools of the environment, for this script only
    $env:PATH = "$(Join-Path $Venv 'Scripts');$env:PATH"
}

function Assert-Key([string]$Cost) {
    if (-not $env:ANTHROPIC_API_KEY) {
        Write-Host "Set your key first:  `$env:ANTHROPIC_API_KEY = `"sk-ant-api03-...`"" -ForegroundColor Red
        exit 1
    }
    Write-Host "This uses your Anthropic API key: about $Cost." -ForegroundColor Yellow
}

function Invoke-Script([string]$Path, [string[]]$Arguments = @()) {
    & powershell -ExecutionPolicy Bypass -File (Join-Path $Repo $Path) @Arguments
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
}

function Invoke-Python([string[]]$Arguments) {
    & $Python @Arguments
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
}

# Offline tests of the Phase 2 and Phase 3 features (no API key, no network)
$FeatureTests = @(
    "tests/test_year_filter.py", "tests/test_trust.py", "tests/test_diversity.py",
    "tests/test_phase2_metadata.py", "tests/test_phase3_fixes.py",
    "tests/test_answer_reuse.py", "tests/test_arxiv_search.py"
)

switch ($Target) {
    "help" {
        Write-Host @"
Targets (free unless marked with a cost):
  setup             create .venv (Python 3.12) and install paper-qa with pinned packages
  papers            download the papers from arXiv and save the settings profiles
                    (claude_cheap, claude_demo, phase2_all/off, phase3_all/off)
  test              offline tests of the Phase 2 and Phase 3 features (about 2 min)
  test-all          also the original project's offline tests (some fail on Windows, see MY_SETUP_LOG.md)
  metrics           cloc and lizard vs the Phase 2 submission (needs Node.js)
  demo [question]   ask one question with every feature on       (~`$0.02-0.10)
  demo-off [q.]     the same question with every feature off      (~`$0.02-0.10)
  eval-n1           N1 measurement, results\phase3\n1              (~`$0.7-1.0)
  eval-n2           N2 measurement, results\phase3\n2_v2           (~`$0.5-0.9)
  eval-integration  Phase 1 tests with every feature on/off        (~`$0.6)
  eval-slowdown     Phase 2 slowdown before/after the fixes         (~`$1.5-2.5)
  lock              rewrite requirements-lock.txt from the installed packages
  clean             remove caches (__pycache__, .pytest_cache)
"@
    }
    "setup" {
        Write-Step "Python environment"
        if (-not (Test-Path $Python)) { py -3.12 -m venv $Venv }
        Invoke-Python @("-m", "pip", "install", "--upgrade", "pip")
        Write-Step "paper-qa and pinned packages (10-20 minutes the first time)"
        Invoke-Python @("-m", "pip", "install", "-e", ".[local]",
            "-r", "team-requirements.txt", "-c", "requirements-lock.txt")
        Assert-Venv
        pqa --help | Select-Object -First 1
        Write-Host "`nSetup done. Next:  .\build.ps1 papers" -ForegroundColor Green
    }
    "papers" {
        Assert-Venv
        Write-Step "Phase 1 papers and profiles claude_cheap, claude_demo"
        Invoke-Script "team_setup.ps1"
        Write-Step "Phase 2 test papers"
        Invoke-Script "scripts\get_phase2_papers.ps1"
        Write-Step "Profiles phase2_all, phase2_off, phase3_all, phase3_off"
        Invoke-Python @("scripts\make_phase2_profiles.py")
        Invoke-Python @("scripts\make_phase3_profiles.py")
        Write-Host "`nPapers and profiles ready. Next:  .\build.ps1 test" -ForegroundColor Green
    }
    { $_ -in "test", "test-all" } {
        Assert-Venv
        # The tests replay recorded web answers: no key and no email may be set
        $env:ANTHROPIC_API_KEY = $null; $env:OPENAI_API_KEY = $null
        $env:CROSSREF_MAILTO = $null; $env:OPENALEX_MAILTO = $null
        $tests = $FeatureTests
        if ($Target -eq "test-all") { $tests += @("tests/test_configs.py", "tests/test_utils.py") }
        Write-Step "Offline tests"
        Invoke-Python (@("-m", "pytest") + $tests + @("-q", "-p", "no:cacheprovider", "--record-mode=none"))
    }
    "metrics" {
        Assert-Venv
        Invoke-Script "scripts\phase3_code_metrics.ps1"
    }
    { $_ -in "demo", "demo-off" } {
        Assert-Venv
        Assert-Key "`$0.02-0.10 for one question"
        $profileName = if ($Target -eq "demo") { "phase3_all" } else { "phase3_off" }
        Write-Step "pqa -s $profileName ask `"$Question`""
        pqa -s $profileName ask $Question
    }
    "eval-n1" { Assert-Venv; Assert-Key "`$0.7-1.0"; Invoke-Script "scripts\run_phase3_n1.ps1" }
    "eval-n2" { Assert-Venv; Assert-Key "`$0.5-0.9"; Invoke-Script "scripts\run_phase3_n2.ps1" @("-Set", "v2") }
    "eval-integration" { Assert-Venv; Assert-Key "`$0.6"; Invoke-Script "scripts\run_phase3_integration.ps1" }
    "eval-slowdown" { Assert-Venv; Assert-Key "`$1.5-2.5"; Invoke-Script "scripts\run_phase3_slowdown.ps1" }
    "lock" {
        Assert-Venv
        $header = @(
            "# Exact versions of every package in the environment the Phase 3 results were made with",
            "# ($(& $Python --version), Windows, $(Get-Date -Format 'd MMMM yyyy')). Used as a constraints file by build.ps1:",
            "#   python -m pip install -e `".[local]`" -r team-requirements.txt -c requirements-lock.txt",
            "# paper-qa itself is installed from this folder (-e), so it is not listed.",
            "# Regenerate after changing packages:  .\build.ps1 lock"
        )
        $packages = & $Python -m pip freeze --exclude-editable
        ($header + $packages) | Out-File -Encoding ascii requirements-lock.txt
        Write-Host "requirements-lock.txt: $($packages.Count) packages" -ForegroundColor Green
    }
    "clean" {
        Get-ChildItem -Recurse -Directory -Filter __pycache__ -Path src, tests, scripts |
            Remove-Item -Recurse -Force
        Remove-Item -Recurse -Force .pytest_cache -ErrorAction SilentlyContinue
        Write-Host "Caches removed." -ForegroundColor Green
    }
    default {
        Write-Host "Unknown target '$Target'. Run  .\build.ps1 help" -ForegroundColor Red
        exit 1
    }
}
