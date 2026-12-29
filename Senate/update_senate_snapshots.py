#!/usr/bin/env python3
"""
Fetch current Senate committee rosters and senator directory from senate.gov
and save as new timestamped snapshots — but only when the content has changed.

Sources
-------
  Committee rosters : https://www.senate.gov/general/committee_membership/
                        committee_memberships_{CODE}.xml
  Senator directory : https://www.senate.gov/general/contact_information/
                        senators_cfm.xml

Committee codes are auto-discovered from existing files in SenateCommittees_snapshots/.
The SenatorData XML contains a <last_updated> timestamp that changes on every
fetch; that field is stripped before comparing so it does not trigger false saves.

Output
------
  SenateCommittees_snapshots/{CODE}_{YYYYMMDDHHMMSS}.xml   (when changed)
  SenatorData_snapshots/SenatorData_{YYYYMMDDHHMMSS}.xml   (when changed)
"""

import re
import sys
import time
import requests
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

COMM_DIR    = Path("SenateCommittees_snapshots")
SENATOR_DIR = Path("SenatorData_snapshots")
README      = Path("../README.md")


def update_readme_date(marker: str, date_str: str) -> None:
    text = README.read_text(encoding="utf-8")
    updated = re.sub(
        rf"(<!-- {marker} -->)[^<]*(<!-- /{marker} -->)",
        rf"\g<1>{date_str}\g<2>",
        text,
    )
    README.write_text(updated, encoding="utf-8")

COMM_URL    = ("https://www.senate.gov/general/committee_membership/"
               "committee_memberships_{code}.xml")
SENATOR_URL = ("https://www.senate.gov/general/contact_information/"
               "senators_cfm.xml")

_LAST_UPDATED = re.compile(rb"<last_updated>[^<]*</last_updated>", re.IGNORECASE)


def normalize(raw: bytes) -> bytes:
    """Remove volatile <last_updated> so it doesn't trigger false-positive saves."""
    return _LAST_UPDATED.sub(b"", raw)


def validate(raw: bytes, root_tag: str, required: str) -> None:
    """
    Raise ValueError unless raw is the XML feed we asked for: well-formed, with
    the expected root element and at least one `required` element inside it.

    senate.gov answers a request for a feed that no longer exists (e.g. a
    committee that has expired) with an ordinary HTML page and status 200, so
    checking the status code is not enough.
    """
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError(f"not well-formed XML ({exc})") from None
    if root.tag != root_tag:
        raise ValueError(f"unexpected root element <{root.tag}>, wanted <{root_tag}>")
    found = root.find(f".//{required}")
    if found is None or not (found.text or "").strip():
        raise ValueError(f"no <{required}> in response")


def fetch(url: str, root_tag: str, required: str) -> bytes:
    """
    GET url; return raw bytes.  Raises on an HTTP or network error, or if the
    response is not the expected XML feed (see validate).
    """
    r = requests.get(url, timeout=30, headers={"User-Agent": "VoteView-updater/1.0"})
    r.raise_for_status()
    if not r.content:
        raise ValueError("Empty response")
    validate(r.content, root_tag, required)
    return r.content


def latest_snapshot(directory: Path, prefix: str):
    """Return the most recent existing snapshot Path for this prefix, or None."""
    candidates = sorted(directory.glob(f"{prefix}_*.xml"))
    return candidates[-1] if candidates else None


def save_if_changed(raw: bytes, directory: Path, prefix: str) -> str:
    """
    Compare raw (normalized) against the latest snapshot.
    Save a new file and return 'saved' if different; return 'unchanged' if same.
    """
    prev = latest_snapshot(directory, prefix)
    if prev is not None and normalize(raw) == normalize(prev.read_bytes()):
        return "unchanged"

    ts  = datetime.now().strftime("%Y%m%d%H%M%S")
    out = directory / f"{prefix}_{ts}.xml"
    out.write_bytes(raw)
    return "saved"


def discover_codes() -> list:
    """Sorted list of unique committee codes found in SenateCommittees_snapshots/."""
    codes = set()
    for path in COMM_DIR.glob("*.xml"):
        m = re.match(r"^([A-Z]+)_\d{14}\.xml$", path.name)
        if m:
            codes.add(m.group(1))
    return sorted(codes)


def main():
    codes = discover_codes()
    if not codes:
        sys.exit(f"No committee snapshot files found in {COMM_DIR}")

    today = datetime.now().strftime("%Y-%m-%d")
    update_readme_date("senate-last-attempted", today)

    print(f"Fetching {len(codes)} committee rosters + senator directory …\n")

    saved = unchanged = errors = 0

    for code in codes:
        url = COMM_URL.format(code=code)
        try:
            raw = fetch(url, "committee_membership", "committee_code")
        except Exception as exc:
            print(f"  {code:<6}  ERROR  {exc}")
            errors += 1
            time.sleep(0.3)
            continue

        status = save_if_changed(raw, COMM_DIR, code)
        marker = "✓ saved" if status == "saved" else "  —"
        print(f"  {code:<6}  {marker}")
        if status == "saved":
            saved += 1
        else:
            unchanged += 1
        time.sleep(0.3)

    print()
    try:
        raw = fetch(SENATOR_URL, "contact_information", "bioguide_id")
        status = save_if_changed(raw, SENATOR_DIR, "SenatorData")
        marker = "✓ saved" if status == "saved" else "  —"
        print(f"  {'SenatorData':<14}  {marker}")
        if status == "saved":
            saved += 1
        else:
            unchanged += 1
    except Exception as exc:
        print(f"  {'SenatorData':<14}  ERROR  {exc}")
        errors += 1

    print(f"\n  Saved: {saved}   Unchanged: {unchanged}   Errors: {errors}")
    if saved:
        update_readme_date("senate-roster-date", today)
        Path(".roster_changed").touch()


if __name__ == "__main__":
    main()
