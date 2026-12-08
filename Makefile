# Makefile for the SENG 691 Group 4 PaperQA2 agent (Phase 3).
# Same targets as build.ps1. On Windows every target runs build.ps1. On Linux and macOS
# the setup, test, demo and lock targets run directly; `papers` needs PowerShell 7 (`pwsh`);
# the evaluation and metrics scripts were written for Windows (they use .venv\Scripts) and
# are not available there.
#
#   make setup      # Python environment and pinned packages
#   make papers     # papers from arXiv and settings profiles
#   make test       # offline tests (free)
#   make demo       # one question with every feature on (needs ANTHROPIC_API_KEY)
#
# Run `make help` for all targets.

QUESTION ?= How can tool-using AI agents be attacked through indirect prompt injection?

FEATURE_TESTS = tests/test_year_filter.py tests/test_trust.py tests/test_diversity.py \
	tests/test_phase2_metadata.py tests/test_phase3_fixes.py \
	tests/test_answer_reuse.py tests/test_arxiv_search.py

TARGETS = help setup papers test test-all metrics demo demo-off eval-n1 eval-n2 \
	eval-integration eval-slowdown lock clean

.PHONY: $(TARGETS)

ifeq ($(OS),Windows_NT)

# Windows: one implementation, in build.ps1
$(TARGETS):
	powershell -ExecutionPolicy Bypass -File build.ps1 $@ "$(QUESTION)"

else

PYTHON = .venv/bin/python
PQA = .venv/bin/pqa
PWSH = pwsh -File

help:
	@echo "Targets: setup papers test test-all metrics demo demo-off"
	@echo "         eval-n1 eval-n2 eval-integration eval-slowdown lock clean"
	@echo "demo, demo-off and eval-* use ANTHROPIC_API_KEY and cost money (see build.ps1 help)"
	@echo "Ask your own question: make demo QUESTION=\"...\""

setup:
	test -x $(PYTHON) || python3.12 -m venv .venv
	$(PYTHON) -m pip install --upgrade pip
	$(PYTHON) -m pip install -e ".[local]" -r team-requirements.txt -c requirements-lock.txt
	$(PQA) --help | head -1

papers:
	PATH="$(CURDIR)/.venv/bin:$$PATH" $(PWSH) team_setup.ps1
	$(PWSH) scripts/get_phase2_papers.ps1
	$(PYTHON) scripts/make_phase2_profiles.py
	$(PYTHON) scripts/make_phase3_profiles.py

test:
	env -u ANTHROPIC_API_KEY -u OPENAI_API_KEY -u CROSSREF_MAILTO -u OPENALEX_MAILTO \
		$(PYTHON) -m pytest $(FEATURE_TESTS) -q -p no:cacheprovider --record-mode=none

test-all:
	env -u ANTHROPIC_API_KEY -u OPENAI_API_KEY -u CROSSREF_MAILTO -u OPENALEX_MAILTO \
		$(PYTHON) -m pytest $(FEATURE_TESTS) tests/test_configs.py tests/test_utils.py \
		-q -p no:cacheprovider --record-mode=none

metrics eval-n1 eval-n2 eval-integration eval-slowdown:
	@echo "'$@' runs a Windows PowerShell script (scripts/*.ps1 use .venv\\Scripts): run it on Windows with build.ps1 $@"
	@exit 1

demo:
	$(PQA) -s phase3_all ask "$(QUESTION)"

demo-off:
	$(PQA) -s phase3_off ask "$(QUESTION)"

lock:
	$(PYTHON) -m pip freeze --exclude-editable > requirements-lock.txt

clean:
	find src tests scripts -name __pycache__ -type d -prune -exec rm -rf {} +
	rm -rf .pytest_cache

endif
