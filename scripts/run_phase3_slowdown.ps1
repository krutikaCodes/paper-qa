# Phase 3: measure the slowdown found in the Phase 2 feedback, and its fix.
#
# Run from the repo root, in a PowerShell window where the key is set:
#     $env:ANTHROPIC_API_KEY = "sk-ant-api03-..."
#     .\scripts\run_phase3_slowdown.ps1
#
# Part A  OLD Phase 2 code (commit 62082c3, in a git worktree), one switch at a time,
#         regression Q2 (3-paper comparison) and Q3 (out-of-corpus), 1 run each.
#         Shows which enhancement causes which slowdown.
# Part B  NEW code (with the Phase 3 fixes), all off vs all on, Q1-Q3, 2 runs each.
#
# Every run reuses the Phase 2 regression index (phase2_regression_all_on_v2), so the
# papers, their metadata and trust scores are the same as in the Phase 2 runs.
# Expected cost about $1.5-2.5 (Haiku), about 25-35 minutes.
# Results: results\phase3\regression\ (results.csv, logs\, before_fix\)

$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo
$Python = Join-Path $Repo ".venv\Scripts\python.exe"

if (-not $env:ANTHROPIC_API_KEY) {
    Write-Host "Set the key first:  `$env:ANTHROPIC_API_KEY = `"sk-ant-api03-...`"" -ForegroundColor Red
    exit 1
}

$Papers = Join-Path $Repo "my_papers"
$Common = @(
    "--feature", "regression",
    "--questions", (Join-Path $Repo "test_questions\regression_questions.txt"),
    "--papers", $Papers,
    "--index-from", "all-on-v2",
    "--clients", "openalex,journal_quality",
    "--set", "parsing.use_doc_details=true"
)
$E1 = @("--set", "agent.apply_year_filter=true")
$E2 = @("--set", "answer.use_trust_score=true")
$E3 = @("--set", "agent.show_source_diversity=true")

# ---------------------------------------------------------------- Part A: old code
$Old = Join-Path $env:TEMP "paperqa-phase2-code"
if (-not (Test-Path $Old)) {
    git worktree add --detach $Old 62082c3
}
Copy-Item (Join-Path $Repo "src\paperqa\version.py") (Join-Path $Old "src\paperqa\") -Force

$env:PYTHONPATH = Join-Path $Old "src"   # import the OLD paperqa code
$check = & $Python -c "import paperqa.trust as t; print(hasattr(t, 'select_answer_contexts'))"
if ($check -ne "False") { Write-Host "Old code not loaded, stopping." -ForegroundColor Red; exit 1 }

Write-Host "`n=== Part A: old Phase 2 code, one switch at a time ===" -ForegroundColor Cyan
$OldScript = Join-Path $Old "scripts\run_eval.py"
foreach ($run in @(
        @{ Label = "p2code-e1-only"; Sets = $E1 },
        @{ Label = "p2code-e2-only"; Sets = $E2 },
        @{ Label = "p2code-e3-only"; Sets = $E3 })) {
    & $Python $OldScript @Common @($run.Sets) --label $run.Label --only 2 3 --runs 1
}
Remove-Item Env:PYTHONPATH

# The old script writes into the worktree's results folder: copy its runs here
$OldOut = Join-Path $Old "results\phase2\regression"
$Before = Join-Path $Repo "results\phase3\regression\before_fix"
New-Item -ItemType Directory -Force (Join-Path $Before "logs") | Out-Null
Copy-Item (Join-Path $OldOut "results.csv") (Join-Path $Before "results_phase2_code.csv") -Force
Copy-Item (Join-Path $OldOut "logs\p2code-*") (Join-Path $Before "logs") -Force
Copy-Item (Join-Path $OldOut "run_config_p2code-*") $Before -Force

# ---------------------------------------------------------------- Part B: new code
Write-Host "`n=== Part B: new code with the Phase 3 fixes ===" -ForegroundColor Cyan
$Script = Join-Path $Repo "scripts\run_eval.py"
& $Python $Script @Common --phase phase3 --label fixed-all-off --only 1 2 3 --runs 2
& $Python $Script @Common @E1 @E2 @E3 --set agent.max_resets=2 `
    --phase phase3 --label fixed-all-on --only 1 2 3 --runs 2

Write-Host "`nDone. Results in results\phase3\regression\" -ForegroundColor Green
