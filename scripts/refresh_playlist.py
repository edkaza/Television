"""Update the stream URLs in the shared AbbaTV playlist from IPTV-org metadata."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import os
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


UPSTREAM = "https://iptv-org.github.io/api/streams.json"
MAX_METADATA_BYTES = 8 * 1024 * 1024
FEED_ID = re.compile(r'\btvg-id="([^"@]+)@([^"@]+)"')


def read_upstream(validators):
    headers = {"Accept": "application/json", "Cache-Control": "no-cache"}
    if validators.get("etag"):
        headers["If-None-Match"] = validators["etag"]
    if validators.get("last_modified"):
        headers["If-Modified-Since"] = validators["last_modified"]
    request = Request(UPSTREAM, headers=headers)
    try:
        with urlopen(request, timeout=25) as response:
            data = response.read(MAX_METADATA_BYTES + 1)
            updated_validators = {
                "etag": response.headers.get("ETag"),
                "last_modified": response.headers.get("Last-Modified"),
            }
    except HTTPError as error:
        if error.code == 304 and (validators.get("etag") or validators.get("last_modified")):
            error.close()
            return None, validators
        raise
    if len(data) > MAX_METADATA_BYTES:
        raise ValueError("The upstream response exceeds the metadata size limit.")
    rows = json.loads(data)
    if not isinstance(rows, list):
        raise ValueError("The upstream response did not contain a stream list.")
    return rows, updated_validators


def https_origin(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
        return None
    return parsed.hostname, parsed.port or 443


def eligible(row, origin):
    url = row["url"]
    parsed = urlsplit(url)
    return (
        https_origin(url) == origin and not parsed.query and not parsed.fragment
        and "hevc" not in parsed.path.lower() and not row.get("referrer")
        and not row.get("user_agent") and isinstance(row.get("labels"), list)
        and all(label.lower() == "not 24/7" for label in row["labels"])
        and not any(ch.isspace() for ch in url)
    )


def rank(row):
    quality = re.fullmatch(r"(\d{3,4})[pi]", row.get("quality") or "")
    if not quality:
        return 400
    height = int(quality[1])
    return abs(540 - height) if height <= 720 else 500 + height


def refresh_playlist(lines, rows):
    if not lines or not lines[0].lstrip("\ufeff").startswith("#EXTM3U"):
        raise ValueError("The file is not an extended M3U playlist.")
    if not isinstance(rows, list) or not rows:
        raise ValueError("The IPTV-org stream list is empty or invalid.")
    feeds = defaultdict(list)
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("url"), str):
            raise ValueError("The IPTV-org response contains an invalid stream.")
        feeds[row.get("channel"), row.get("feed")].append(row)

    matched = changed = 0
    current_feed = None
    for index, line in enumerate(lines):
        value = line.strip()
        if value.startswith("#EXTINF:"):
            match = FEED_ID.search(value)
            current_feed = match.groups() if match else None
        elif value and not value.startswith("#") and current_feed:
            candidates = feeds.get(current_feed, [])
            matched += bool(candidates)
            origin = https_origin(value)
            if origin:
                rejected = {row["url"] for row in candidates if not eligible(row, origin)}
                options = [row for row in candidates if row["url"] not in rejected]
                if options:
                    best = min(options, key=lambda row: (rank(row), row["url"] != value, row["url"]))
                    replacement = best["url"]
                    if replacement != value:
                        lines[index] = replacement + line[len(line.rstrip("\r\n")):]
                        changed += 1
            current_feed = None
    if not matched:
        raise ValueError("No exact channel and feed IDs matched the upstream response.")
    return matched, changed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("playlist", type=Path)
    parser.add_argument("--metadata", type=Path, help="Use a saved IPTV-org metadata snapshot")
    parser.add_argument("--validators", type=Path, help="Store the upstream ETag and Last-Modified values")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    validators = {}
    if args.validators and args.validators.exists():
        validators = json.loads(args.validators.read_text(encoding="utf-8"))
    if args.metadata:
        rows = json.loads(args.metadata.read_text(encoding="utf-8-sig"))
    else:
        rows, validators = read_upstream(validators)
        if rows is None:
            print("Upstream metadata is unchanged (HTTP 304).")
            return
    lines = args.playlist.read_bytes().decode("utf-8").splitlines(keepends=True)
    matched, changed = refresh_playlist(lines, rows)
    if changed and not args.dry_run:
        pending = args.playlist.with_suffix(".m3u.pending")
        pending.write_bytes("".join(lines).encode("utf-8"))
        pending.replace(args.playlist)
    if not args.metadata and not args.dry_run and args.validators and any(validators.values()):
        args.validators.parent.mkdir(parents=True, exist_ok=True)
        args.validators.write_text(json.dumps(validators), encoding="utf-8")
        if output := os.environ.get("GITHUB_OUTPUT"):
            with open(output, "a", encoding="utf-8") as results:
                results.write("save_validators=true\n")
    print(f"{matched} entries matched by exact channel and feed ID. {changed} stream URLs to update.")


if __name__ == "__main__":
    main()
