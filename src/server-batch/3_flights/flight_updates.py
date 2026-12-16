"""Reuse mission infoboxes from the previous flight JSON during batch updates."""

import json
import os
import time
from datetime import datetime
from urllib.parse import unquote, urljoin, urlsplit


def article_title(link):
    path = urlsplit(urljoin("https://en.wikipedia.org/wiki/", link)).path
    return unquote(path.removeprefix("/wiki/")).replace("_", " ").strip()


def edited_titles(session, titles, since):
    """Query the latest edit of each article, following Wikipedia title aliases."""
    edited = set()
    for start in range(0, len(titles), 50):
        batch = titles[start : start + 50]
        time.sleep(1)
        response = session.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "format": "json",
                "formatversion": 2,
                "prop": "revisions",
                "rvprop": "timestamp",
                "redirects": 1,
                "titles": "|".join(batch),
            },
            timeout=(10, 30),
        )
        response.raise_for_status()
        result = response.json()
        if "query" not in result or "continue" in result:
            raise RuntimeError(
                f"Incomplete Wikipedia revision check: {result.get('error')}"
            )
        query = result["query"]
        aliases = {
            item["from"]: item["to"]
            for key in ("normalized", "redirects")
            for item in query.get(key, [])
        }
        pages = {page["title"]: page for page in query["pages"]}
        for title in batch:
            target = title
            seen = set()
            while target in aliases and target not in seen:
                seen.add(target)
                target = aliases[target]
            page = pages.get(target)
            if not page:
                raise RuntimeError(f"No revision result for {title}")
            if page.get("missing") or page.get("invalid"):
                continue  # Retain old details for deleted or inaccessible articles.
            stamp = page["revisions"][0]["timestamp"]
            edited_at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if edited_at.timestamp() >= since:
                edited.add(title)
    return edited


def missions_to_fetch(session, data, output, link_key, detail_keys, incremental):
    if not data:
        raise ValueError(
            "No flights found in Wikipedia list, refusing to replace output"
        )
    linked = [row for row in data if row[link_key]]
    if not incremental or not output.exists():
        return linked

    # Wikipedia timestamps have one-second precision.
    since = int(output.stat().st_mtime)
    previous = {
        article_title(row[link_key]): row
        for row in json.loads(output.read_text(encoding="utf-8"))
        if row.get(link_key) and row.get("spacecraft_details")
    }
    titles = {article_title(row[link_key]) for row in linked}
    changed = edited_titles(session, sorted(titles.intersection(previous)), since)
    pending = []
    for row in linked:
        title = article_title(row[link_key])
        old = previous.get(title)
        if not old or title in changed:
            pending.append(row)
            continue
        # Keep the current list's notes, status, dates and links. Only crewed
        # flights have a more precise launch time from the article.
        for key in detail_keys:
            if key in old:
                row[key] = old[key]
        if link_key == "mission_name_url" and "T" in old.get("launch_date", ""):
            row["launch_date"] = old["launch_date"]
    print(f"Reused {len(linked) - len(pending)} mission pages, fetching {len(pending)}")
    return pending


def write_flights(output, data, started, *, sort_keys=False):
    # Use the start of the run as the next cutoff so edits made during this
    # run remain visible. Publish the data and cutoff together.
    temporary = output.with_suffix(".json.tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=4, sort_keys=sort_keys)
    os.utime(temporary, (started, started))
    temporary.replace(output)
