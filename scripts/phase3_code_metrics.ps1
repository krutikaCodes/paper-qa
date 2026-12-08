# Phase 3 code metrics: cloc and lizard on the code files changed since Phase 2,
# in the same way as Phase 2 (results\phase2\code_metrics\).
#
# Run from the repo root after committing (it measures commits, not unsaved changes):
#     powershell -ExecutionPolicy Bypass -File .\scripts\phase3_code_metrics.ps1
#
# Needs: Node.js (for npx cloc) and Perl (comes with Git for Windows); lizard is in .venv.
# No API key and no cost.
#
#   before = the Phase 2 submission (commit 62082c3)
#   after  = HEAD (Phase 3)
# 1. Lists the code files (.py, .ps1 in src, tests, scripts) changed between the two
#    -> changed_files.txt
# 2. Exports those files at both versions into before\ and after\ (a temporary folder)
# 3. cloc --diff (summary and by file), and the size of the whole src\paperqa package
#    at both versions
# 4. lizard -C 15 on both versions (text and CSV)
# Results: results\phase3\code_metrics\

param(
    [string]$Before = "62082c3",
    [string]$After = "HEAD",
    [switch]$SkipCloc   # only lizard (e.g. without Node.js)
)

$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo
$Python = Join-Path $Repo ".venv\Scripts\python.exe"
$Out = Join-Path $Repo "results\phase3\code_metrics"
$Work = Join-Path $env:TEMP "paperqa-phase3-metrics"

# Code files only: documentation, data and results are not counted (as in Phase 2)
$files = git diff --name-only $Before $After -- src tests scripts |
    Where-Object { $_ -match '\.(py|ps1)$' }
if (-not $files) { Write-Host "No changed code files found." -ForegroundColor Red; exit 1 }

$dirty = git status --porcelain -- $files
if ($dirty) {
    Write-Host "Warning: these files have uncommitted changes, which are NOT measured:" -ForegroundColor Yellow
    $dirty | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }
}

New-Item -ItemType Directory -Force $Out | Out-Null
Remove-Item -Recurse -Force $Work -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $Work | Out-Null
$files | Out-File -Encoding utf8 (Join-Path $Out "changed_files.txt")
Write-Host "$($files.Count) changed code files (list in changed_files.txt)" -ForegroundColor Cyan

function Export-Version([string]$Rev, [string[]]$Paths, [string]$Folder) {
    # Extract the given paths at one commit into $Work\$Folder (paths missing there are skipped)
    $ErrorActionPreference = "Continue"   # git cat-file reports a missing file on stderr
    New-Item -ItemType Directory -Force (Join-Path $Work $Folder) | Out-Null
    $existing = @($Paths | Where-Object {
        git cat-file -e "${Rev}:$_" 2>$null
        $LASTEXITCODE -eq 0
    })
    if ($existing.Count -eq 0) { return }
    git archive -o (Join-Path $Work "$Folder.tar") $Rev -- @existing
    Push-Location $Work   # relative paths: tar must not see a drive letter
    tar -xf "$Folder.tar" -C $Folder
    Remove-Item "$Folder.tar"
    Pop-Location
}

Export-Version $Before $files "before"
Export-Version $After $files "after"
Export-Version $Before @("src/paperqa") "package_before"
Export-Version $After @("src/paperqa") "package_after"

Set-Location $Work   # so the reports show before\... and after\... as in Phase 2
$ErrorActionPreference = "Continue"   # tools that write progress to stderr must not stop the script

if (-not $SkipCloc -and -not (Get-Command perl -ErrorAction SilentlyContinue)) {
    # cloc needs Perl; Git for Windows has one in Git\usr\bin, which is usually not on
    # PATH. Add it at the end of PATH for this script only.
    $gitRoot = Split-Path (Split-Path (Get-Command git).Source)
    $gitPerlDir = Join-Path $gitRoot "usr\bin"
    if (Test-Path (Join-Path $gitPerlDir "perl.exe")) {
        $env:PATH = "$env:PATH;$gitPerlDir"
        Write-Host "Using Git for Windows' Perl: $gitPerlDir" -ForegroundColor Cyan
    } else {
        Write-Host "Perl not found: install Git for Windows or Perl, or use -SkipCloc." -ForegroundColor Red
        $SkipCloc = $true
    }
}

if (-not $SkipCloc) {
    Write-Host "`n=== cloc ===" -ForegroundColor Cyan
    npx --yes cloc --diff before after | Out-File -Encoding utf8 (Join-Path $Out "cloc_diff_summary.txt")
    npx --yes cloc --diff --by-file before after | Out-File -Encoding utf8 (Join-Path $Out "cloc_diff_by_file.txt")
    npx --yes cloc --by-file after | Out-File -Encoding utf8 (Join-Path $Out "cloc_after_by_file.txt")
    npx --yes cloc package_before\src\paperqa | Out-File -Encoding utf8 (Join-Path $Out "cloc_package_before.txt")
    npx --yes cloc package_after\src\paperqa | Out-File -Encoding utf8 (Join-Path $Out "cloc_package_after.txt")
    Get-Content (Join-Path $Out "cloc_diff_summary.txt")
}

Write-Host "`n=== lizard ===" -ForegroundColor Cyan
foreach ($v in @("before", "after")) {
    & $Python -m lizard -C 15 $v | Out-File -Encoding utf8 (Join-Path $Out "lizard_$v.txt")
    & $Python -m lizard --csv $v | Out-File -Encoding utf8 (Join-Path $Out "lizard_$v.csv")
    & $Python -m lizard -C 15 -w $v | Out-File -Encoding utf8 (Join-Path $Out "lizard_${v}_warnings.txt")
}
Get-Content (Join-Path $Out "lizard_after_warnings.txt")

Set-Location $Repo
if ($SkipCloc) {
    Write-Host "`nExported files kept for checking: $Work" -ForegroundColor Green
} else {
    Remove-Item -Recurse -Force $Work -ErrorAction SilentlyContinue
}
Write-Host "`nDone. Results in results\phase3\code_metrics\" -ForegroundColor Green
