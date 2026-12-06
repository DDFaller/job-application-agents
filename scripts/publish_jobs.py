#!/usr/bin/env python3
"""Publish selected staged openings to the configured Job Applications database."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from job_application_agents.config import resolve_data_root
from job_application_agents.plugins.notion import NotionPlugin


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jobs", nargs="*", type=Path, help="Selected job.json files or individual staging folders")
    parser.add_argument("--all", action="store_true", help="Select all job.json files under staging_job")
    parser.add_argument("--data-root", type=Path, help="Job-search data root for --all")
    parser.add_argument("--database-id", help="Target database (defaults to the configured Notion board)")
    args = parser.parse_args(argv)
    if args.all == bool(args.jobs):
        parser.error("Choose either --all or one or more staged jobs")

    paths = args.jobs
    if args.all:
        paths = sorted((resolve_data_root(args.data_root) / "staging_job").rglob("job.json"))
        if not paths:
            parser.error("No job.json files found under staging_job")
    plugin = NotionPlugin(database_id=args.database_id)
    if not plugin.is_enabled():
        parser.error("Set NOTION_TOKEN to a Notion connection token with access to the board")

    results = []
    failed = False
    for path in paths:
        path = path.expanduser()
        if path.is_dir():
            path = path / "job.json"
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(job, dict):
                raise ValueError("Expected a JSON object")
            receipt = plugin.publish_opening(job)
            results.append({"path": str(path), **receipt})
        except (OSError, RuntimeError, ValueError) as exc:
            results.append({"path": str(path), "action": "failed", "error": str(exc)})
            failed = True
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
