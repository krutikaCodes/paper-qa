# Phase 3 new feature N1: measure "the agent reuses past answers".
#
# Run from the repo root, in a PowerShell window where the key is set:
#     $env:ANTHROPIC_API_KEY = "sk-ant-api03-..."
#     powershell -ExecutionPolicy Bypass -File .\scripts\run_phase3_n1.ps1
#
# Paper folder test_papers\e1_years (12 papers), reusing the Phase 2 index
# phase2_e1_after (same papers and metadata). Questions: test_questions\n1_questions.txt
#   1. n1-first      Q1-Q5,  N1 off: answers are saved (fresh answers index)
#   2. n1-reuse-on   Q6-Q12, N1 on:  paraphrases should reuse, near misses must not
#   3. n1-reuse-off  Q6-Q12, N1 off: the same questions without reuse, for comparison
# Step 2 runs before step 3, so the only saved answers it can reuse are Q1-Q5's
# (and its own earlier ones). The Phase 2 enhancements stay off to measure N1 alone.
# Expected cost about $0.7-1.0 (Haiku), about 15 minutes.
# Results: results\phase3\n1\

$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo
$Python = Join-Path $Repo ".venv\Scripts\python.exe"

if (-not $env:ANTHROPIC_API_KEY) {
    Write-Host "Set the key first:  `$env:ANTHROPIC_API_KEY = `"sk-ant-api03-...`"" -ForegroundColor Red
    exit 1
}

# A separate answers index, emptied first, so earlier runs cannot be reused
$AnswersIndex = "phase3_n1_answers"
Remove-Item -Recurse -Force (Join-Path $HOME ".pqa\indexes\$AnswersIndex") -ErrorAction SilentlyContinue

$Common = @(
    "--phase", "phase3", "--feature", "n1",
    "--questions", (Join-Path $Repo "test_questions\n1_questions.txt"),
    "--papers", (Join-Path $Repo "test_papers\e1_years"),
    "--index", "phase2_e1_after",
    "--clients", "openalex,journal_quality",
    "--set", "parsing.use_doc_details=true",
    "--set", "agent.answers_index_name=$AnswersIndex",
    "--runs", "1"
)
$Script = Join-Path $Repo "scripts\run_eval.py"

Write-Host "`n=== 1. First questions (N1 off, answers saved) ===" -ForegroundColor Cyan
& $Python $Script @Common --label n1-first --only 1 2 3 4 5

Write-Host "`n=== 2. Similar questions and near misses, N1 on ===" -ForegroundColor Cyan
& $Python $Script @Common --label n1-reuse-on --only 6 7 8 9 10 11 12 --set agent.reuse_past_answers=true

Write-Host "`n=== 3. The same questions, N1 off (comparison) ===" -ForegroundColor Cyan
& $Python $Script @Common --label n1-reuse-off --only 6 7 8 9 10 11 12

Write-Host "`nDone. Results in results\phase3\n1\" -ForegroundColor Green
