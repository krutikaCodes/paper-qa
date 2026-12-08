# Phase 3 new feature N2: measure "the agent searches arXiv when its papers do not answer".
#
# Run from the repo root, in a PowerShell window where the key is set:
#     $env:ANTHROPIC_API_KEY = "sk-ant-api03-..."
#     powershell -ExecutionPolicy Bypass -File .\scripts\run_phase3_n2.ps1
#
# Questions: test_questions\n2_questions.txt (physics questions; the papers are on
# NLP/ML, so they do not answer them). Each run uses its own fresh copy of
# test_papers\e1_years (12 papers) and its own index, built new each time:
# arXiv downloads are saved in the paper folder and added to the index, so this
# keeps test_papers\e1_years unchanged and both runs start from the same papers.
#   1. n2-off  arXiv search off
#   2. n2-on   arXiv search on (agent.enable_arxiv_search=true)
# In the n2-on run, papers downloaded for one question stay for the next ones.
# Recorded per question in results.csv: supported_answer (yes/no), arxiv_downloaded
# (and arxiv_downloaded_ids), time_s, cost_usd. The downloaded PDFs stay in the copy:
#     $HOME\.pqa\n2_papers\n2-on
# Expected cost about $0.3-0.6 (Haiku), about 10-15 minutes.
# Results: results\phase3\n2\
#
# Question set 2 (clear topics arXiv covers well, plus two control questions):
#     powershell -ExecutionPolicy Bypass -File .\scripts\run_phase3_n2.ps1 -Set v2
# Questions: test_questions\n2_questions_v2.txt. Results: results\phase3\n2_v2\
# (the set-1 results in results\phase3\n2\ are kept). About $0.5-0.9, 15-20 minutes.

param([ValidateSet("v1", "v2")][string]$Set = "v1")

$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo
$Python = Join-Path $Repo ".venv\Scripts\python.exe"

if (-not $env:ANTHROPIC_API_KEY) {
    Write-Host "Set the key first:  `$env:ANTHROPIC_API_KEY = `"sk-ant-api03-...`"" -ForegroundColor Red
    exit 1
}

$Source = Join-Path $Repo "test_papers\e1_years"
if ($Set -eq "v2") {
    $Feature = "n2_v2"
    $QuestionFile = "test_questions\n2_questions_v2.txt"
} else {
    $Feature = "n2"
    $QuestionFile = "test_questions\n2_questions.txt"
}
$CopiesDir = Join-Path $HOME ".pqa\${Feature}_papers"

function New-PaperCopy([string]$Label) {
    # A fresh copy of the source papers for one run (an earlier run's copy is replaced)
    $copy = Join-Path $CopiesDir $Label
    Remove-Item -Recurse -Force $copy -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force $copy | Out-Null
    Copy-Item (Join-Path $Source "*") $copy
    return $copy
}

$Common = @(
    "--phase", "phase3", "--feature", $Feature,
    "--questions", (Join-Path $Repo $QuestionFile),
    "--clients", "openalex,journal_quality",
    "--set", "parsing.use_doc_details=true",
    "--fresh-index",
    "--runs", "1"
)
$Script = Join-Path $Repo "scripts\run_eval.py"

Write-Host "`n=== 1. arXiv search off ===" -ForegroundColor Cyan
& $Python $Script @Common --label n2-off --papers (New-PaperCopy "n2-off") --set agent.enable_arxiv_search=false

Write-Host "`n=== 2. arXiv search on ===" -ForegroundColor Cyan
& $Python $Script @Common --label n2-on --papers (New-PaperCopy "n2-on") --set agent.enable_arxiv_search=true

Write-Host "`nDone. Results in results\phase3\$Feature\" -ForegroundColor Green
