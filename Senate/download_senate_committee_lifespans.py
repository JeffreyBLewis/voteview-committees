#!/usr/bin/env python3
"""
Record when each Senate and joint committee existed, from the congress.gov API.

Roster snapshots are saved only when a roster changes, so a committee whose
membership is unchanged across a congress boundary has no snapshot in the new
congress.  build_senate_committee_spells.py carries the old roster forward in
that case — but only while the committee still exists, which is what this file
establishes independently of the roster pages.

Committee codes are discovered from the files in SenateCommittees_snapshots/.

Usage:
    CONGRESS_GOV_API_KEY=<key> python download_senate_committee_lifespans.py

Output: senate_committee_lifespans.csv
    committee_code, name, type, is_current, start_date, end_date,
    establishing_authority
  start_date is the earliest date in the committee's history; end_date is blank
  while the committee is current.
"""

import csv
import io
import os
import sys
import time
import requests
from pathlib import Path

API_KEY  = os.environ.get("CONGRESS_GOV_API_KEY", "")
BASE_URL = "https://api.congress.gov/v3"

COMM_DIR   = Path("SenateCommittees_snapshots")
OUTPUT_CSV = Path("senate_committee_lifespans.csv")

FIELDS = ["committee_code", "name", "type", "is_current",
          "start_date", "end_date", "establishing_authority"]


def api_get(path):
    """GET a congress.gov API path; returns parsed JSON, or None if not found."""
    url = f"{BASE_URL}/{path}"
    params = {"api_key": API_KEY, "format": "json"}
    for attempt in range(4):
        try:
            r = requests.get(url, params=params, timeout=30)
            if r.status_code == 404:
                return None
            if r.status_code == 429:
                time.sleep(int(r.headers.get("Retry-After", 5)))
                continue
            r.raise_for_status()
            return r.json()
        except requests.RequestException:
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)
    return None


def lifespan(code: str):
    """Row for one committee code (e.g. "SCNC00"), or None if congress.gov has none."""
    chamber = "joint" if code.startswith("J") else "senate"
    data = api_get(f"committee/{chamber}/{code.lower()}")
    committee = (data or {}).get("committee")
    if not committee:
        return None

    history = committee.get("history") or []
    starts = sorted(h["startDate"][:10] for h in history if h.get("startDate"))
    ends   = sorted(h["endDate"][:10]   for h in history if h.get("endDate"))
    current = bool(committee.get("isCurrent"))
    # The newest history entry carries the committee's present name.
    latest = max(history, key=lambda h: h.get("startDate") or "", default={})

    return {
        "committee_code":         code,
        "name":                   latest.get("officialName")
                                  or latest.get("libraryOfCongressName") or "",
        "type":                   committee.get("type", ""),
        "is_current":             current,
        "start_date":             starts[0] if starts else "",
        "end_date":               "" if current else (ends[-1] if ends else ""),
        "establishing_authority": latest.get("establishingAuthority", ""),
    }


def main():
    if not API_KEY:
        sys.exit("Error: set the CONGRESS_GOV_API_KEY environment variable")

    codes = sorted({p.name.split("_")[0] + "00" for p in COMM_DIR.glob("*.xml")})
    if not codes:
        sys.exit(f"No committee snapshots found in {COMM_DIR}")

    # Keep what we already know about a committee if the API has no answer today.
    previous = {}
    if OUTPUT_CSV.exists():
        with open(OUTPUT_CSV, newline="", encoding="utf-8") as f:
            previous = {row["committee_code"]: row for row in csv.DictReader(f)}

    rows, missing = [], []
    for code in codes:
        row = lifespan(code)
        if row is None:
            missing.append(code)
            row = previous.get(code)
        if row:
            rows.append(row)
        time.sleep(0.15)

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    text = buf.getvalue()

    if OUTPUT_CSV.exists() and OUTPUT_CSV.read_text(encoding="utf-8") == text:
        print(f"  {len(rows)} committees — unchanged")
    else:
        OUTPUT_CSV.write_text(text, encoding="utf-8")
        print(f"  {len(rows)} committees → {OUTPUT_CSV}")
    if missing:
        print(f"  Not found on congress.gov: {', '.join(missing)}")


if __name__ == "__main__":
    main()
