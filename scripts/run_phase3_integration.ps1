# Phase 3 integration and regression: the Phase 1 tests with every feature on together
# (E1 year filter, E2 trust score, E3 source diversity, N1 past answers, N2 arXiv search).
#
# Run from the repo root, in a PowerShell window where the key is set:
#     $env:ANTHROPIC_API_KEY = "sk-ant-api03-..."
#     powershell -ExecutionPolicy Bypass -File .\scripts\run_phase3_integration.ps1
#
# Questions: test_questions\regression_questions.txt (the Phase 1 tests), papers: my_papers.
#   1. all-off        Test 1-3, every feature off, 2 runs each
#   2. all-on         Test 1-3, every feature on,  2 runs each. Run 2 of each question
#                     should be answered by N1 from run 1's saved answer. Test 3 (not in the
#                     papers) should now be answered from arXiv (N2); Tests 1-2 should not
#                     search arXiv (the papers answer them).
#   3. all-on-steps3  Test 4: Test 2 again with a 3-step limit, every feature on except N1
#                     (a reused answer would finish before the limit is reached)
#   4. Test 5         pqa searches the saved answers of the all-on run for "PaperQA2"
#
# N2 saves arXiv downloads into the paper folder, so each run uses its own fresh copy of
# my_papers (my_papers itself is never changed) and its own new index. Each run also gets
# its own empty answers index, so answers from earlier runs cannot be reused.
# Expected cost about $0.8-1.2 (Haiku), about 20-25 minutes.
# Results: results\phase3\integration\

$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo
$Python = Join-Path $Repo ".venv\Scripts\python.exe"
$Pqa = Join-Path $Repo ".venv\Scripts\pqa.exe"

if (-not $env:ANTHROPIC_API_KEY) {
    Write-Host "Set the key first:  `$env:ANTHROPIC_API_KEY = `"sk-ant-api03-...`"" -ForegroundColor Red
    exit 1
}

$Source = Join-Path $Repo "my_papers"
$CopiesDir = Join-Path $HOME ".pqa\integration_papers"
$Indexes = Join-Path $HOME ".pqa\indexes"
$OutDir = Join-Path $Repo "results\phase3\integration"

function New-PaperCopy([string]$Label) {
    # A fresh copy of my_papers for one run (an earlier run's copy is replaced)
    $copy = Join-Path $CopiesDir $Label
    Remove-Item -Recurse -Force $copy -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force $copy | Out-Null
    Copy-Item (Join-Path $Source "*") $copy
    return $copy
}

function New-AnswersIndex([string]$Label) {
    # An empty answers index for one run; returns its name
    $name = "phase3_integration_answers_" + ($Label -replace "-", "_")
    Remove-Item -Recurse -Force (Join-Path $Indexes $name) -ErrorAction SilentlyContinue
    return $name
}

$Common = @(
    "--phase", "phase3", "--feature", "integration",
    "--questions", (Join-Path $Repo "test_questions\regression_questions.txt"),
    "--clients", "openalex,journal_quality",
    "--set", "parsing.use_doc_details=true"
)
$AllOn = @(
    "--set", "agent.apply_year_filter=true",
    "--set", "answer.use_trust_score=true",
    "--set", "agent.show_source_diversity=true",
    "--set", "agent.enable_arxiv_search=true",
    "--set", "agent.max_resets=2"
)
$Script = Join-Path $Repo "scripts\run_eval.py"

Write-Host "`n=== 1. Every feature off (Tests 1-3) ===" -ForegroundColor Cyan
$answersOff = New-AnswersIndex "all-off"
& $Python $Script @Common --label all-off --papers (New-PaperCopy "all-off") --fresh-index `
    --set "agent.answers_index_name=$answersOff" --only 1 2 3 --runs 2

Write-Host "`n=== 2. Every feature on (Tests 1-3) ===" -ForegroundColor Cyan
$answersOn = New-AnswersIndex "all-on"
$papersOn = New-PaperCopy "all-on"
& $Python $Script @Common @AllOn --label all-on --papers $papersOn --fresh-index `
    --set agent.reuse_past_answers=true `
    --set "agent.answers_index_name=$answersOn" --only 1 2 3 --runs 2

Write-Host "`n=== 3. Test 4: step limit (Test 2 with max 3 steps, N1 off) ===" -ForegroundColor Cyan
$answersSteps = New-AnswersIndex "all-on-steps3"
& $Python $Script @Common @AllOn --label all-on-steps3 --papers (New-PaperCopy "all-on-steps3") `
    --fresh-index --set agent.max_timesteps=3 `
    --set "agent.answers_index_name=$answersSteps" --only 2 --runs 1

Write-Host "`n=== 4. Test 5: search the saved answers of the all-on run ===" -ForegroundColor Cyan
$memoryLog = Join-Path $OutDir "logs\test5_answers_search.log"
"pqa --agent.answers_index_name=$answersOn -i $answersOn search PaperQA2" | Out-File -Encoding utf8 $memoryLog
$ErrorActionPreference = "Continue"   # pqa's log lines on stderr must not stop the script
& $Pqa "--agent.answers_index_name=$answersOn" -i $answersOn search "PaperQA2" 2>&1 | ForEach-Object { "$_" } | Out-File -Encoding utf8 -Append $memoryLog
$ErrorActionPreference = "Stop"
Get-Content $memoryLog

Write-Host "`nDone. Results in results\phase3\integration\" -ForegroundColor Green
Write-Host "arXiv downloads of the all-on run: $papersOn" -ForegroundColor Green
