"""Have Claude catalogue banked memes again, so older ones get the fuller picture descriptions it writes now.

    python -m scripts.retag --env-file .env.azure [--only 12,40-45] [--dry-run]

The same as `hey meme bank, retag #N` for each meme, but nothing is posted in Slack: Claude looks at the picture
again and rewrites its title, description, text and tags. Tags people added are kept; a tag someone removed from
Claude's own may come back. Forgotten memes are left alone. Each meme is saved as soon as it's done, so a run that
stops part way can be finished with --only. The bot picks the changes up within a minute; it needn't be stopped.
"""
from __future__ import annotations

import argparse
import logging

from memebank.config import Config, load_env, make_store
from memebank.core import MemeBank
from memebank.tagger import ClaudeTagger

COST_EACH = 0.01  # dollars, roughly: one picture and a few hundred words back from Claude Sonnet


def parse_numbers(spec: str) -> set[int]:
    """--only "12,40-45" as {12, 40, 41, 42, 43, 44, 45}."""
    numbers: set[int] = set()
    for part in filter(None, (p.strip() for p in spec.split(","))):
        first, _, last = part.partition("-")
        numbers.update(range(int(first), int(last or first) + 1))
    return numbers


def retag_all(bank: MemeBank, only: set[int] | None = None, dry_run: bool = False) -> dict:
    numbers = [m.number for m in bank.store.all() if only is None or m.number in only]
    counts = {"retagged": 0, "failed": 0, "gone": 0, "planned": len(numbers)}
    if dry_run:
        print(f"Would retag {len(numbers)} memes (about ${len(numbers) * COST_EACH:.2f}): "
              + ", ".join(f"#{n}" for n in numbers))
        return counts
    for n in numbers:
        meme = bank.store.get(n)  # read again now, not at the start, so tags added during the run aren't lost
        if meme is None:
            counts["gone"] += 1
            print(f"  #{n} was forgotten meanwhile, so it's left alone")
            continue
        before = meme.title
        try:
            bank.retag(meme)
        except Exception as e:  # noqa: BLE001  (a refusal, a picture that won't load: carry on with the rest)
            counts["failed"] += 1
            print(f"  #{n} FAILED ({e}); retry with --only {n}")
            continue
        counts["retagged"] += 1
        title = before if before == meme.title else f"{before} -> {meme.title}"
        print(f"  #{n} {title}\n      {meme.description}")
    return counts


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--only", default="", help="meme numbers, e.g. 12,40-45 (default: every meme in the bank)")
    p.add_argument("--dry-run", action="store_true", help="list what would be retagged and the rough cost")
    p.add_argument("--env-file", default=None, help="settings file (default .env); the deploy script writes .env.azure")
    args = p.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    load_env(args.env_file)
    cfg = Config.from_env()
    bank = MemeBank(make_store(cfg), ClaudeTagger(cfg.anthropic_api_key, cfg.tag_model, cfg.search_model))
    counts = retag_all(bank, parse_numbers(args.only) if args.only else None, args.dry_run)
    if not args.dry_run:
        print(f"Done: {counts['retagged']} retagged, {counts['failed']} failed, {counts['gone']} forgotten meanwhile")


if __name__ == "__main__":
    main()
