"""Launch rsync on Unraid to publish processed web assets to InterServer."""

import argparse
import os
import shlex
import subprocess
import sys
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

# The standalone publisher also runs from the batch environment.
sys.path.insert(0, str(Path(__file__).resolve().parent / "incremental" / "incremental"))
from unraid_ssh import SSH, unraid_source, unraid_ssh


DESTINATION = "bfeist@162.246.19.235:/var/www/html/data2.issinrealtime.org/"
YEAR_FOLDERS = ("activity_summaries", "blog_articles", "comm", "photos_earth", "ephemera")
FULL_FOLDERS = ("photos_flickr", "photos_manual", "videoIa", "station_timelines")


def rsync_filters(first_year: int, last_year: int) -> list[str]:
    # The web server also keeps its own root files, including stats.html.
    filters = ["--filter=protect /*"]
    for folder in YEAR_FOLDERS:
        filters.append(f"--include=/{folder}/")
        for year in range(first_year, last_year + 1):
            filters.append(f"--include=/{folder}/{year}/***")
    filters.extend(f"--include=/{folder}/***" for folder in FULL_FOLDERS)
    # Include root files and protect every other directory on the receiver.
    return [*filters, "--exclude=/*/", "--include=/*", "--exclude=*"]


def main() -> int:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Preview changes on InterServer")
    parser.add_argument("--start-date", type=date.fromisoformat)
    parser.add_argument("--end-date", type=date.fromisoformat)
    args = parser.parse_args()
    end = args.end_date or date.today()
    start = args.start_date or date(end.year, 1, 1)
    if start > end:
        parser.error("--start-date must be on or before --end-date")
    configured = os.environ.get("WEB_ASSETS_FOLDER")
    if not configured:
        parser.error("Set WEB_ASSETS_FOLDER to the processed web assets directory")

    try:
        host, source = unraid_source(configured)
        command = [
            "rsync", "-rt", "--delete-delay", "--stats", "--timeout=300", "-e", shlex.join(SSH),
            *rsync_filters(start.year, end.year),
        ]
        if args.dry_run:
            command.extend(("--dry-run", "--itemize-changes"))
        else:
            # Lock the source directory on Unraid for the duration of a live publish.
            command = ["flock", "--nonblock", "--verbose", "--no-fork", ".", *command]
        command.extend(("--", "./", DESTINATION))
        # cd and check an aggregation output on the sender before enabling rsync's deletions.
        remote = (
            f"cd {shlex.quote(str(source))} || exit 1; "
            "test -s stats.json || { echo 'Missing or empty stats.json' >&2; exit 1; }; "
            f"exec {shlex.join(command)}"
        )
        print(f"Syncing {host}:{source} to {DESTINATION} (years {start.year}-{end.year})", flush=True)
        return subprocess.run(unraid_ssh(host, remote)).returncode
    except (OSError, ValueError) as exc:
        print(f"InterServer sync failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
