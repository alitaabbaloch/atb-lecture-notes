"""Usage: python addons/notes/make_notes.py <transcript.md> [more files...]
Writes <NN>-<lesson>-notes.md and .json next to each transcript, with the notes AI named in secrets.env.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent.parent / "server"), str(HERE)]

import config  # noqa: E402
import llm  # noqa: E402
import summarize  # noqa: E402


def review_line(out: Path) -> str:
    """One more output line in a review run (read from the record the run just wrote); nothing in a plain run."""
    try:
        record = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if "reviewed" not in record:
        return ""
    done = [s for s in record["sections"] if s["ok"]]
    n = sum(1 for s in done if s.get("reviewed"))
    if not n:
        return "  not reviewed"
    return f"  reviewed by {record['reviewer']}: {n} of {len(done)} parts, {len(record['corrections'])} corrections"


def main(args: list[str]) -> int:
    if not args:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    cfg = config.load()
    llm.set_provider(cfg.notes_provider)
    llm.set_review(cfg.notes_review)
    try:
        for arg in args:
            p = Path(arg)
            out = summarize.summarize(p)
            print(f"{p.name} -> {out.name}")
            extra = review_line(out)
            if extra:
                print(extra)
    except llm.NoProviderError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
