# Phase 3 code metrics (cloc and lizard)

**Compared:** commit `62082c3` (the Phase 2 submission) vs branch `phase3` (HEAD `8ef48e2`).
**Files measured:** the 22 code files changed in Phase 3 (`changed_files.txt`): `src/`, `tests/`
and `scripts/`. Documentation, data and result files are not counted.
**Tools:** cloc 2.12 (lines of code) and lizard 1.26.1 (cyclomatic complexity, CCN).
**Script:** `scripts/phase3_code_metrics.ps1` (same method as Phase 2).

## 1. Lines of code (cloc)

### By area (code lines, without blanks and comments)

| Area | Files changed | New files | Lines added | Lines modified | Lines removed |
|---|---:|---:|---:|---:|---:|
| `src/paperqa` (the agent) | 9 | 2 | **1,135** | 106 | 210 |
| `tests/` (offline unit tests) | 2 | 3 | **1,152** | 2 | 0 |
| `scripts/` (evaluation runner, run and metrics scripts) | 1 | 5 | 319 | 4 | 0 |
| **Total** | **12** | **10** | **2,606** | **112** | **210** |

The whole `src/paperqa` package grew from **9,777 to 10,702 Python code lines (+925, +9.5%)**.

### By file (`src/paperqa`)

| File | Added | Modified | Removed | Feature |
|---|---:|---:|---:|---|
| `agents/tools.py` | 612 | 33 | 51 | N1 `search_past_answers` tool; N2 `search_arxiv` tool, arXiv feed parsing, download and fallbacks; slowdown fixes; `paper_search` / `gather_evidence` refactor |
| `agents/answer_reuse.py` (new) | 131 | 0 | 0 | N1: when a saved answer's evidence can be reused |
| `agents/env.py` | 103 | 9 | 58 | N1/N2 tools offered when enabled; `settings_to_tools` split into helpers |
| `trust.py` | 97 | 6 | 0 | One evidence slot per paper, retracted papers left out, unknown trust, trust saved without re-validation |
| `clients/openalex.py` | 84 | 31 | 20 | E2 trust update (top venues, published versions); `get_first_author_affiliations` simplified |
| `settings.py` | 43 | 12 | 3 | 5 new settings (N1, N2, reset limit) |
| `types.py` | 36 | 7 | 62 | Answer formatting refactor; `source_quality` merge helper |
| `docs.py` | 22 | 3 | 16 | `Docs.aquery` refactor: trust comparison moved to `_answered_trust_comparison` |
| `agents/main.py` | 4 | 5 | 0 | Configurable answers index; search reads answers indexes of any name |
| `agents/arxiv_search.py` (new) | 2 | 0 | 0 | N2 import point |
| `agents/__init__.py` | 1 | 0 | 0 | Passes the answers index name to `pqa ... search` |

### By file (`tests/` and `scripts/`)

| File | Added | Purpose |
|---|---:|---|
| `tests/test_arxiv_search.py` (new) | 507 | N2, 54 tests |
| `tests/test_trust.py` | 220 | Trust changes, revalidation fix |
| `tests/test_answer_reuse.py` (new) | 218 | N1, 27 tests |
| `tests/test_phase3_fixes.py` (new) | 177 | Slowdown fixes, 17 tests |
| `tests/test_phase2_metadata.py` | 30 | Trust changes; trust comparison paths (`Docs.aquery` refactor) |
| `scripts/run_eval.py` | 62 | N1 and N2 result columns, `--phase` and `--index` |
| `scripts/run_phase3_*.ps1` (4 new) | 179 | Slowdown, N1, N2 and integration measurements |
| `scripts/phase3_code_metrics.ps1` (new) | 78 | This measurement |

### What the numbers mean
- **N2 is the largest feature.** Most of the 612 lines added to `agents/tools.py` are the arXiv
  tool and its helpers (query, feed parsing, abstract scoring, download, duplicate check, rate
  limit, fallbacks). N1 is small by comparison (131 lines in its own module plus the tool).
- **Phase 3 also removed code** (210 lines in `src`, against 21 in Phase 2): the refactors of
  `settings_to_tools`, `paper_search`, `gather_evidence`, `Docs.aquery` and the answer formatter
  replaced long branches with helpers.
- **Tests are as large as the new agent code** (1,152 test lines for 1,135 source lines, about
  1:1, as in Phase 2). Everything is tested offline: arXiv, the answers index and the LLM are
  replaced by stand-ins.

## 2. Complexity (lizard)

CCN (cyclomatic complexity) counts the independent paths through a function: 1-10 is simple,
11-15 moderate, and over 15 is hard to test (lizard's default warning level).

### Summary (changed files)

| | Before (Phase 2) | After (Phase 3) |
|---|---:|---:|
| `src` functions | 183 | 243 (+60) |
| `src` average CCN | 5.23 | **4.86** |
| `src` highest CCN | 44 (`DocDetails.__add__`, `Docs.aadd`) | 44 (`Docs.aadd`) |
| `src` functions with CCN > 15 | **12** | **5** |
| Test functions | 49 | 168 (+119) |
| `scripts` functions with CCN > 15 | 3 | 3 |

Of the 5 `src` functions still above 15, 4 are original PaperQA2 functions at their original
values (`DocDetails.__add__` 38, `DocDetails.populate_bibtex_key_citation` 28,
`Docs.aget_evidence` 18, `Docs.aadd_texts` 16); 1 is raised by our Phase 2 change
(`Docs.aadd`, original 36, now 44).

### Functions above 15 in Phase 2, now

| Function | Phase 2 | Phase 3 | How |
|---|---:|---:|---|
| `env.settings_to_tools` | 22 | **6** | Split into `_selected_tool_types`, `_tool_function` (9), `_adjust_description` (7) and two builders |
| `PaperSearch.paper_search` | 23 | **14** | Year filtering moved to `_search_within_years` (8) |
| `PQASession.populate_formatted_answers_and_bib_from_raw_answer` | 25 | **14** | Citation lookup and trust table moved to `_citations_by_name`, `_trust_table` |
| `openalex.get_doc_details_from_openalex` | 21 | **8** | Split during the E2 trust update (venue and published-version lookups in helpers) |
| `openalex.get_first_author_affiliations` | 18 | **11** | Ordered de-duplication with dicts |
| `GatherEvidence.gather_evidence` | 17 | **12** | Notes moved to `_evidence_notes` |
| `DocDetails.__add__` | 44 | **38** | Back to the original PaperQA2 value: our `source_quality` rule moved to `_merge_source_quality` (5) |
| `Docs.aquery` | 18 | **15** | Back to the original PaperQA2 value: trust comparison moved to `_answered_trust_comparison` (4), session creation to `_as_session` (2) |
| `Docs.aadd` | 44 | 44 | Phase 2 increase (original 36): front-matter affiliations and metadata-client choice. Not refactored: core indexing code whose upstream tests (`test_paperqa.py`) cannot run in our environment |
| `DocDetails.populate_bibtex_key_citation` | 28 | 28 | Original PaperQA2 code, not changed |
| `Docs.aget_evidence`, `Docs.aadd_texts` | 18, 16 | 18, 16 | Original PaperQA2 code, not changed |
| `run_eval.run_one` | 36 | 38 | Evaluation script (not the agent): +2 for the N1/N2 columns |
| `run_eval.main` | 28 | 30 | Evaluation script: +2 for `--phase`, `--index` |
| `run_eval.build_index` | 16 | 16 | Not changed |

Every refactor was checked to keep behavior: `settings_to_tools` built identical tools for 192
settings combinations; `get_first_author_affiliations` returned identical results on 40,004 random
inputs; the `source_quality` merge matched the old rule for all 72 combinations; the trust
comparison tests pass on both the old and the new `Docs.aquery`; all 203 offline Phase 2 and
Phase 3 tests pass.

### New Phase 3 functions with the highest CCN

| Function | CCN | NLOC | Feature |
|---|---:|---:|---|
| `tools.paper_search` (refactored) | 14 | 63 | E1 / slowdown fix |
| `tools.parse_arxiv_feed` | 14 | 43 | N2: reading arXiv's Atom feed |
| `answer_reuse.reusable_evidence` | 13 | 17 | N1: the reuse rules |
| `answer_reuse.find_past_answer` | 12 | 42 | N1: search, similarity and names check |
| `env._tool_function` | 9 | 36 | Tool construction |
| `tools._search_within_years` | 8 | 33 | E1 |
| `SearchArxiv.run_search` | 8 | 39 | N2 |
| `GatherEvidence._arxiv_fallback` | 8 | 20 | N2 |

No new Phase 3 function is above 15.

### Per file (`src/paperqa`)

| File | Phase 2: functions, avg / max CCN | Phase 3: functions, avg / max CCN |
|---|---|---|
| `agents/tools.py` | 17, 5.6 / 23 | 46, 4.8 / 14 |
| `agents/env.py` | 15, 4.1 / 22 | 20, 3.8 / 9 |
| `agents/answer_reuse.py` | (new) | 8, 6.1 / 13 |
| `agents/main.py` | 17, 3.2 / 10 | 17, 3.3 / 10 |
| `agents/__init__.py` | 9, 3.6 / 7 | 9, 3.6 / 7 |
| `trust.py` | 10, 5.8 / 10 | 18, 4.6 / 10 |
| `clients/openalex.py` | 12, 6.5 / 21 | 16, 5.5 / 13 |
| `settings.py` | 38, 3.7 / 15 | 38, 3.7 / 15 |
| `types.py` | 51, 5.7 / 44 | 55, 5.2 / 38 |
| `docs.py` | 14, 10.5 / 44 | 16, 9.4 / 44 |

### Compared with the original PaperQA2

Across every file changed since the original PaperQA2 (Phase 2 and Phase 3), 6 functions are
above 15, against 8 in the original code. 5 of the 6 are original PaperQA2 functions at their
original values (including `clients/__init__.py` `__init__`, 31, changed only in Phase 2 and not
measured above); the 6th is `Docs.aadd` (36 -> 44).

## 3. How to reproduce

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\phase3_code_metrics.ps1
```

The script exports the changed files at both versions into `before\` and `after\`, then runs
`npx cloc --diff before after` (summary and `--by-file`), `cloc` on the whole `src/paperqa` at both
versions, and `lizard -C 15` on both versions. It needs Node.js and Perl; if Perl is not on PATH, it
uses the one in Git for Windows (`Git\usr\bin`).

Raw outputs: `changed_files.txt`, `cloc_diff_summary.txt`, `cloc_diff_by_file.txt`,
`cloc_after_by_file.txt`, `cloc_package_before.txt` / `cloc_package_after.txt`,
`lizard_before.txt` / `.csv`, `lizard_after.txt` / `.csv`, `lizard_before_warnings.txt` /
`lizard_after_warnings.txt`.
