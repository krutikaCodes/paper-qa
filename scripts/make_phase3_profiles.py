"""Make the two Phase 3 settings profiles, based on claude_cheap (see MY_SETUP_LOG.md).

    phase3_all  every feature on: E1 year filter, E2 trust score, E3 source diversity,
                N1 past-answer reuse, N2 arXiv search (and a reset limit of 2)
    phase3_off  every feature off, i.e. the original behavior on the same papers

Papers: the folder phase3_papers (PaperQA2, ReAct, Toolformer: the Phase 1 papers). It is
made here from my_papers and papers_later if it does not exist yet. N2 saves arXiv
downloads into this folder, so my_papers itself is never changed. Each profile has its own
paper index and its own answers index.

Then ask like in Phase 1:   pqa -s phase3_all ask "your question"

Existing profiles are kept; use --force to overwrite them.
"""

import argparse
import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SETTINGS_DIR = Path.home() / ".pqa" / "settings"
PAPERS = REPO / "phase3_papers"
PHASE1_PAPERS = ("2409.13740v2.pdf", "2210.03629v3.pdf", "2302.04761v1.pdf")


def make_paper_folder() -> None:
    """Copy the three Phase 1 papers into phase3_papers (once)."""
    if PAPERS.exists():
        print(f"kept     {PAPERS}")
        return
    PAPERS.mkdir()
    for name in PHASE1_PAPERS:
        source = next(
            (
                folder / name
                for folder in (REPO / "my_papers", REPO / "papers_later")
                if (folder / name).exists()
            ),
            None,
        )
        if source is None:
            sys.exit(f"{name} not found in my_papers or papers_later: run .\\team_setup.ps1 first.")
        shutil.copy2(source, PAPERS / name)
    print(f"made     {PAPERS} ({len(PHASE1_PAPERS)} papers)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--force", action="store_true", help="overwrite existing profiles")
    args = parser.parse_args()

    base_path = SETTINGS_DIR / "claude_cheap.json"
    if not base_path.exists():
        sys.exit(f"{base_path} not found: run .\\team_setup.ps1 first (Step 5).")
    base = json.loads(base_path.read_text(encoding="utf-8"))
    base.pop("md5", None)
    make_paper_folder()

    for name, on in (("phase3_all", True), ("phase3_off", False)):
        target = SETTINGS_DIR / f"{name}.json"
        if target.exists() and not args.force:
            print(f"kept     {target} (use --force to overwrite)")
            continue
        profile = json.loads(json.dumps(base))  # deep copy
        profile["parsing"]["use_doc_details"] = True
        profile["parsing"]["metadata_clients"] = ["openalex", "journal_quality"]
        profile["agent"]["apply_year_filter"] = on  # E1
        profile["answer"]["use_trust_score"] = on  # E2
        profile["agent"]["show_source_diversity"] = on  # E3
        profile["agent"]["reuse_past_answers"] = on  # N1
        profile["agent"]["enable_arxiv_search"] = on  # N2
        profile["agent"]["max_resets"] = 2 if on else None
        profile["agent"]["answers_index_name"] = f"{name}_answers"
        profile["agent"]["index"]["paper_directory"] = str(PAPERS)
        profile["agent"]["index"]["name"] = f"pqa_{name}"
        target.write_text(json.dumps(profile, indent=2), encoding="utf-8")
        print(f"written  {target}")


if __name__ == "__main__":
    main()
