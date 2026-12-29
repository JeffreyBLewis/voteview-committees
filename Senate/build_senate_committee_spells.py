#!/usr/bin/env python3
"""
Build senate_committee_spells.csv — one row per senator × committee × congress.

Sources
-------
  SenateCommittees_snapshots/<CODE>_<timestamp>.xml   committee rosters
  SenatorData_snapshots/SenatorData_<timestamp>.xml   bioguide_id, senator_class
  senate_elections.csv                                 S.Res resolution numbers/dates
  senate_committee_lifespans.csv                       when each committee existed

Logic
-----
  A spell is created for every (senator, committee_code, congress) that is
  either observed in at least one committee roster snapshot or named in an
  agreed-to election resolution (S.Res).  Roster snapshots of a given committee
  are sparse (often one a year), so resolutions are what catch senators who
  left a committee, or the Senate, before the first snapshot of a congress.

  Senators are identified by bioguide_id.  Roster snapshots and resolutions
  give only names, so each is resolved against the SenatorData snapshots using
  last name, state, first name and — when two senators share a last name and
  state — whoever was serving closest to the date in question.

  start_date: date of the earliest S.Res naming the senator to the committee;
              otherwise the date of the first roster snapshot (imputed).

  end_date:   the earliest of
                • the senator's departure from the Senate (known date, or the
                  last SenatorData snapshot they appear in);
                • the day before a later full-roster S.Res for the committee
                  and party side that omits the senator;
                • the day before the first later roster snapshot of the same
                  committee that omits the senator;
                • the last day of the congress (blank if ongoing).

  Roster snapshots are saved only when a roster changes, so a committee whose
  membership is unchanged across a congress boundary has no snapshot in the new
  congress.  For committees not filled by S.Res (joint committees, commissions,
  the narcotics caucus), the roster in force when a congress opens is therefore
  carried into it — provided senate_committee_lifespans.csv, which comes from
  congress.gov and not from the roster pages, shows the committee still existed.

  Roster-only spells seen no later than a few days after the congress's first
  resolution for that committee are holdovers from the previous congress and
  are dropped, as are spells of people who were no longer senators.

  party_designation is derived from the senator's party and the party holding
  the majority (independents are counted with the Democratic caucus).

Output: senate_committee_spells.csv
"""

import csv
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

SENATE_COMM_DIR  = Path("SenateCommittees_snapshots")
SENATOR_DATA_DIR = Path("SenatorData_snapshots")
ELECTIONS_CSV    = Path("senate_elections.csv")
LIFESPANS_CSV    = Path("senate_committee_lifespans.csv")

# congress_calendar.py lives in the repository root, one level up.
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import congress_calendar
OUTPUT_CSV       = Path("senate_committee_spells.csv")

# First congress the pipeline knows about (SenatorData snapshots begin in 2004).
FIRST_CONGRESS = 108

# Congress start (inclusive) and end (exclusive) dates, through the current
# congress, whose end is None.  Computed from today's date: see congress_calendar.py.
CONGRESS_DATES = congress_calendar.congress_dates(FIRST_CONGRESS)

# Which party held the Senate majority in each congress.  A congress missing
# from this table is filled in from the <majority_party> tag of the committee
# roster snapshots, so a new congress needs no entry.  An entry here takes
# precedence, which matters when control changes hands and the rosters are slow
# to say so.
MAJORITY_PARTY = {
    108: "R", 109: "R", 110: "D", 111: "D",
    112: "D", 113: "D", 114: "R", 115: "R",
    116: "R", 117: "D", 118: "D", 119: "R",
    120: "D",
}

OUTPUT_FIELDS = [
    "congress", "start_date", "start_date_imputed", "end_date", "departure_reason",
    "bioguide_id", "member_name", "state", "senator_class", "party", "party_designation",
    "committee_name", "committee_code", "resolution_rank", "roster_snapshot_rank", "position",
    "resolution", "resolution_date",
]

# Senators who left the Senate before the end of a congress:
# bioguide_id → (last day of Senate service, reason).
# Reason is one of "died", "resigned", "temporary appointment".
# A senator missing from this table still gets an end date, approximated by the
# last SenatorData snapshot they appear in, with reason "departed".
DEPARTURES: dict[str, tuple[str, str]] = {
    "E000194": ("2011-05-03", "resigned"),               # John Ensign
    "I000025": ("2012-12-17", "died"),                   # Daniel Inouye
    "D000595": ("2013-01-01", "resigned"),               # Jim DeMint → Heritage Foundation
    "K000148": ("2013-02-01", "resigned"),               # John Kerry → Secretary of State
    "L000123": ("2013-06-03", "died"),                   # Frank Lautenberg
    "C001099": ("2013-07-16", "temporary appointment"),  # William Cowan, filled Kerry seat
    "C001100": ("2013-10-16", "temporary appointment"),  # Jeff Chiesa, filled Lautenberg seat
    "B000243": ("2014-02-07", "resigned"),               # Max Baucus → Ambassador to China
    "S001141": ("2017-02-08", "resigned"),               # Jeff Sessions → Attorney General
    "F000457": ("2018-01-02", "resigned"),               # Al Franken
    "S001202": ("2018-01-03", "temporary appointment"),  # Luther Strange, filled Sessions seat
    "C000567": ("2018-04-01", "resigned"),               # Thad Cochran (health)
    "M000303": ("2018-08-25", "died"),                   # John McCain
    "K000352": ("2018-12-31", "resigned"),               # Jon Kyl, filled McCain seat
    "I000055": ("2019-12-31", "resigned"),               # Johnny Isakson (Parkinson's)
    "M001197": ("2020-12-02", "temporary appointment"),  # Martha McSally, filled McCain seat
    "H001075": ("2021-01-18", "resigned"),               # Kamala Harris → Vice President
    "L000594": ("2021-01-20", "temporary appointment"),  # Kelly Loeffler, filled Isakson seat
    "S001197": ("2023-01-08", "resigned"),               # Ben Sasse → University of Florida
    "F000062": ("2023-09-29", "died"),                   # Dianne Feinstein
    "M000639": ("2024-08-20", "resigned"),               # Robert Menendez (post-conviction)
    "B001320": ("2024-12-08", "temporary appointment"),  # Laphonza Butler, filled Feinstein seat
    "H001097": ("2024-12-08", "temporary appointment"),  # George Helmy, filled Menendez seat
    "V000137": ("2025-01-10", "resigned"),               # JD Vance → Vice President
    "R000595": ("2025-01-20", "resigned"),               # Marco Rubio → Secretary of State
}

# Committee rosters on senate.gov can lag a new congress's resolutions by a few
# days; a senator seen no later than this after the first resolution, and not
# named in it, is a leftover from the previous congress.
HOLDOVER_LAG = timedelta(days=7)
# For committees not filled by S.Res, the equivalent window from the start of
# the congress.
HOLDOVER_WINDOW = timedelta(days=120)

# A resolution listing at least this many senators for a committee is treated
# as restating that party's full roster, so a senator it omits has left.
FULL_ROSTER_MIN = 4

_STATE_NAMES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas",
    "CA": "california", "CO": "colorado", "CT": "connecticut", "DE": "delaware",
    "FL": "florida", "GA": "georgia", "HI": "hawaii", "ID": "idaho",
    "IL": "illinois", "IN": "indiana", "IA": "iowa", "KS": "kansas",
    "KY": "kentucky", "LA": "louisiana", "ME": "maine", "MD": "maryland",
    "MA": "massachusetts", "MI": "michigan", "MN": "minnesota", "MS": "mississippi",
    "MO": "missouri", "MT": "montana", "NE": "nebraska", "NV": "nevada",
    "NH": "new hampshire", "NJ": "new jersey", "NM": "new mexico", "NY": "new york",
    "NC": "north carolina", "ND": "north dakota", "OH": "ohio", "OK": "oklahoma",
    "OR": "oregon", "PA": "pennsylvania", "RI": "rhode island", "SC": "south carolina",
    "SD": "south dakota", "TN": "tennessee", "TX": "texas", "UT": "utah",
    "VT": "vermont", "VA": "virginia", "WA": "washington", "WV": "west virginia",
    "WI": "wisconsin", "WY": "wyoming",
}
_STATE_BY_NAME = {v: k for k, v in _STATE_NAMES.items()}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SMART_APOS = re.compile(r"[''`]")
_WS         = re.compile(r"\s+")
_COMM_PREFIX = re.compile(r"^Committee (?:on|of)(?: the| The)?\s+", re.IGNORECASE)

_COMM_ALIASES = {
    "governmental affairs":                        "homeland security and governmental affairs",
    "labor and human resources":                   "health, education, labor, and pensions",
    "indian affairs":                              "indian affairs",
    "small business":                              "small business and entrepreneurship",
    "agriculture":                                 "agriculture, nutrition, and forestry",
    "aging":                                       "aging",
    "special committee on aging":                  "aging",
    "select committee on intelligence":            "intelligence",
    "ethics":                                      "ethics",
    "select committee on ethics":                  "ethics",
    "energy":                                      "energy and natural resources",
}


def ascii_fold(s: str) -> str:
    """Decompose accented characters to ASCII equivalents (é→e, ñ→n, etc.)."""
    return "".join(
        c for c in unicodedata.normalize("NFD", s)
        if unicodedata.category(c) != "Mn"
    )


def strip_comm_prefix(s: str) -> str:
    s = _SMART_APOS.sub("'", s.strip().rstrip(":"))
    s = _WS.sub(" ", s)
    return _COMM_PREFIX.sub("", s).strip()


def norm_comm(s: str) -> str:
    s = strip_comm_prefix(s).lower()
    s = _SMART_APOS.sub("'", _WS.sub(" ", s)).strip()
    return _COMM_ALIASES.get(s, s)


_TITLE_PREFIX   = re.compile(r"^(Mr\.|Ms\.|Mrs\.|Miss\.|Dr\.)\s+", re.IGNORECASE)
_PARENTHETICAL  = re.compile(r"\(.*?\)")
_OF_STATE       = re.compile(r"\s+of\s+\S.*$", re.IGNORECASE)

# Typos found in source resolutions: election-record last name → canonical last name
_MEMBER_TYPOS = {
    "fisher": "fischer",   # S.Res.16 119th: "Mrs. Fisher" should be "Mrs. Fischer"
}


def lastname_variants(name: str) -> set[str]:
    name = _TITLE_PREFIX.sub("", name.strip())
    name = _PARENTHETICAL.sub("", name)
    name = _OF_STATE.sub("", name)
    name = name.strip().rstrip(".,")
    parts = name.split()
    if not parts:
        return set()
    variants = {parts[-1].lower(), name.lower()}
    if len(parts) >= 2:
        variants.add(" ".join(parts[-2:]).lower())
    # Expand with known typo corrections
    corrected = {_MEMBER_TYPOS[v] for v in variants if v in _MEMBER_TYPOS}
    variants |= corrected
    return variants


def snap_date_from_path(path: Path) -> date:
    m = re.search(r"(\d{14}|\d{8})", path.name)
    ts = m.group(1)
    return datetime.strptime(ts[:8], "%Y%m%d").date()


def date_to_congress(d: date):
    cong = congress_calendar.date_to_congress(d)
    return cong if cong in CONGRESS_DATES else None


# ---------------------------------------------------------------------------
# Senators (SenatorData snapshots)
# ---------------------------------------------------------------------------

# A SenatorData snapshot with fewer members than this is treated as incomplete
# and is not used as evidence that a senator has left.
MIN_COMPLETE_SNAPSHOT = 95

# A senator is a candidate for a name appearing on a given date only if they
# appear in a SenatorData snapshot within this many days of it.
ACTIVE_WINDOW_DAYS = 370


class Senators:
    """Everything known about senators from the SenatorData snapshots."""

    def __init__(self):
        self.info: dict[str, dict] = {}                 # bioguide → latest record
        self.dates: dict[str, list] = defaultdict(list)  # bioguide → snapshot dates
        self.by_last: dict[str, set] = defaultdict(set)  # last-name variant → bioguides
        self.complete_snaps: list = []                   # dates of complete snapshots
        self._load()

    def _load(self):
        files = sorted(SENATOR_DATA_DIR.glob("SenatorData_*.xml"))
        print(f"  Parsing {len(files)} SenatorData snapshots …", flush=True)
        latest: dict[str, date] = {}
        for path in files:
            snap_d = snap_date_from_path(path)
            try:
                root = ET.parse(path).getroot()
            except ET.ParseError:
                continue
            n = 0
            for member in root.findall(".//member"):
                last  = (member.findtext("last_name")   or "").strip()
                first = (member.findtext("first_name")  or "").strip()
                state = (member.findtext("state")       or "").strip().upper()
                bio   = (member.findtext("bioguide_id") or "").strip()
                party = (member.findtext("party")       or "").strip()
                cls   = re.sub(r"(?i)^class\s+", "",
                               (member.findtext("class") or "").strip()).strip()
                if not (last and state and bio):
                    continue
                n += 1
                self.dates[bio].append(snap_d)
                if snap_d >= latest.get(bio, date.min):
                    latest[bio] = snap_d
                    self.info[bio] = {
                        "bioguide_id":   bio,
                        "member_name":   f"{first} {last}".strip(),
                        "first":         first,
                        "last":          last,
                        "state":         state,
                        "senator_class": cls,
                        "party":         party,
                    }
                for v in lastname_variants(ascii_fold(last)):
                    self.by_last[v].add(bio)
            if n >= MIN_COMPLETE_SNAPSHOT:
                self.complete_snaps.append(snap_d)
        for bio in self.dates:
            self.dates[bio] = sorted(set(self.dates[bio]))
        self.complete_snaps = sorted(set(self.complete_snaps))

    def distance(self, bio: str, d: date) -> int:
        """Days between d and the nearest snapshot listing this senator."""
        return min(abs((d - x).days) for x in self.dates[bio])

    def side(self, bio_or_party: str, congress: int) -> str:
        party = self.info.get(bio_or_party, {}).get("party", bio_or_party)
        return party_side(party, congress)

    def resolve(self, variants, d: date, congress: int, state: str = "",
                first: str = "", side: str = "") -> tuple[str, bool]:
        """
        Identify the senator a name refers to on date d.

        Returns (bioguide_id, ambiguous).  bioguide_id is "" when nobody fits or
        when several senators fit equally well (ambiguous=True).
        """
        cands = set()
        for v in variants:
            cands |= self.by_last.get(ascii_fold(v), set())
        if state:
            cands = {b for b in cands if self.info[b]["state"] == state}
        if not cands:
            return "", False

        active = {b for b in cands if self.distance(b, d) <= ACTIVE_WINDOW_DAYS}
        if active:
            cands = active
        elif not state:
            return "", False

        if len(cands) > 1 and first:
            f0 = ascii_fold(first).split()[0].lower().rstrip(".")
            match = {b for b in cands
                     if ascii_fold(self.info[b]["first"]).split()[0].lower().rstrip(".") == f0}
            if match:
                cands = match
        if len(cands) > 1 and side:
            match = {b for b in cands if self.side(b, congress) == side}
            if match:
                cands = match
        if len(cands) > 1:
            # Prefer whoever appears in SenatorData during this congress …
            cong_start, cong_end = CONGRESS_DATES[congress]
            match = {b for b in cands
                     if any(x >= cong_start and (cong_end is None or x < cong_end)
                            for x in self.dates[b])}
            if match:
                cands = match
        if len(cands) > 1:
            # … and was serving on the date itself.
            slack = timedelta(days=30)
            match = {b for b in cands
                     if self.dates[b][0] - slack <= d <= self.dates[b][-1] + slack}
            if match:
                cands = match
        if len(cands) == 1:
            return next(iter(cands)), False

        # Still tied: whoever was serving nearest to d, if that is clear-cut.
        ranked = sorted(cands, key=lambda b: (self.distance(b, d), b))
        if self.distance(ranked[0], d) == self.distance(ranked[1], d):
            return "", True
        return ranked[0], False

    def chamber_departure(self, bio: str, congress: int):
        """
        Returns (served, end_date, reason).

        served   False when the senator was no longer in the Senate in this congress.
        end_date last day of Senate service if they left during this congress, else None.
        """
        cong_start, cong_end = CONGRESS_DATES[congress]
        before_end = (lambda d: d < cong_end) if cong_end else (lambda d: True)

        known = DEPARTURES.get(bio)
        if known:
            kd = date.fromisoformat(known[0])
            if kd < cong_start:
                return False, None, ""
            if before_end(kd):
                return True, kd, known[1]

        dates = self.dates.get(bio, [])
        in_cong = [d for d in dates if d >= cong_start and before_end(d)]
        if not in_cong:
            served = not (dates and dates[-1] < cong_start)
            return served, None, ""

        # Left if a later complete snapshot in this congress no longer lists them.
        last_in = in_cong[-1]
        if any(d > last_in and before_end(d) for d in self.complete_snaps):
            return True, last_in, "departed"
        return True, None, ""


def party_side(party: str, congress: int) -> str:
    """
    'majority' or 'minority'; independents sit with the Democratic caucus.
    "" when the majority party of that congress is not yet known.
    """
    maj = MAJORITY_PARTY.get(congress, "")
    if not maj:
        return ""
    caucus = "R" if party.upper() == "R" else "D"
    return "majority" if caucus == maj else "minority"


# ---------------------------------------------------------------------------
# Committee roster snapshots
# ---------------------------------------------------------------------------

def parse_committee_snapshots(senators: Senators):
    """
    Returns
      obs        list of (snap_date, congress, member_id, comm_code, party, position)
                 member_id is a bioguide_id, or "?last|state" when unresolved
      comm_meta  comm_code → committee name (most recent seen), plus
                 (congress, comm_code) → name first seen in that congress
      snap_dates (congress, comm_code) → sorted snapshot dates
      names      "?last|state" → display name for unresolved members
    """
    obs = []
    comm_meta: dict[str, str] = {}
    snap_dates: dict[tuple, set] = defaultdict(set)
    names: dict[str, tuple] = {}
    majorities: dict[int, Counter] = defaultdict(Counter)

    files = sorted(SENATE_COMM_DIR.glob("*.xml"))
    print(f"  Parsing {len(files)} committee snapshots …", flush=True)

    for path in files:
        snap_d   = snap_date_from_path(path)
        congress = date_to_congress(snap_d)
        if congress is None:
            continue
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError as exc:
            print(f"    XML error {path.name}: {exc}")
            continue

        found = root.find("committees")
        committees_el = found if found is not None else root
        comm_name = (committees_el.findtext("committee_name") or "").strip()
        comm_code = (committees_el.findtext("committee_code") or "").strip()
        members_el = committees_el.find("members")
        if not comm_code or members_el is None:
            continue
        maj = (committees_el.findtext("majority_party") or "").strip().upper()
        if maj:
            majorities[congress][maj] += 1
        comm_meta[comm_code] = comm_name
        comm_meta.setdefault((congress, comm_code), comm_name)
        snap_dates[(congress, comm_code)].add(snap_d)

        for member in members_el.findall("member"):
            name_el = member.find("name")
            if name_el is None:
                continue
            last  = (name_el.findtext("last")   or "").strip()
            first = (name_el.findtext("first")  or "").strip()
            state = (member.findtext("state")   or "").strip().upper()
            party = (member.findtext("party")   or "").strip()
            pos   = (member.findtext("position") or "").strip()
            if not (last and state):
                continue

            bio, _ = senators.resolve(lastname_variants(ascii_fold(last)), snap_d,
                                      congress, state=state, first=first)
            member_id = bio
            if not bio:
                member_id = f"?{ascii_fold(last.lower())}|{state}"
                names[member_id] = (f"{first} {last}".strip(), state)
            obs.append((snap_d, congress, member_id, comm_code, party, pos))

    # The majority party is whatever most of a congress's rosters say (control
    # can change hands briefly, as in January 2021).
    for congress, tally in majorities.items():
        MAJORITY_PARTY.setdefault(congress, tally.most_common(1)[0][0])

    return obs, comm_meta, {k: sorted(v) for k, v in snap_dates.items()}, names


# ---------------------------------------------------------------------------
# Carrying unchanged rosters into a new congress
# ---------------------------------------------------------------------------

def load_lifespans() -> dict[str, tuple]:
    """comm_code → (first day, day it ceased to exist or None), from congress.gov."""
    if not LIFESPANS_CSV.exists():
        print(f"  {LIFESPANS_CSV} not found — no rosters will be carried forward")
        return {}
    spans = {}
    with open(LIFESPANS_CSV, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if not row["start_date"]:
                continue
            # A committee marked as ended but with no end date is of unknown extent.
            if row["is_current"] != "True" and not row["end_date"]:
                continue
            spans[row["committee_code"]] = (
                date.fromisoformat(row["start_date"]),
                date.fromisoformat(row["end_date"]) if row["end_date"] else None,
            )
    return spans


def carry_forward(obs, snap_dates, rosters, lifespans):
    """
    For each congress and each committee not filled by S.Res, add the
    roster in force on the congress's first day (the last snapshot before it)
    as an observation on that day — if the committee existed continuously from
    that snapshot to the start of the congress.

    Mutates obs and snap_dates; returns the number of observations added.
    """
    by_snap: dict[tuple, list] = defaultdict(list)   # (code, date) → observations
    for o in obs:
        by_snap[(o[3], o[0])].append(o)
    dates_by_code: dict[str, list] = defaultdict(list)
    for code, d in by_snap:
        dates_by_code[code].append(d)

    added = 0
    for congress in sorted({c for c, _ in snap_dates}):
        cong_start = CONGRESS_DATES[congress][0]
        for code, dates in sorted(dates_by_code.items()):
            # Committees filled by resolution (in this congress or the last) get
            # their members from the new congress's resolutions, not from the
            # old roster.
            if any(r["n"] >= FULL_ROSTER_MIN
                   for c in (congress, congress - 1)
                   for r in rosters.get((c, code), [])):
                continue
            if cong_start in snap_dates.get((congress, code), []):
                continue                      # already have that day's roster
            earlier = [d for d in dates if d < cong_start]
            span = lifespans.get(code)
            if not earlier or not span:
                continue
            born, ended = span
            if born > earlier[-1] or (ended is not None and ended <= cong_start):
                continue                      # did not exist throughout
            for _d, _c, member_id, _code, party, pos in by_snap[(code, earlier[-1])]:
                obs.append((cong_start, congress, member_id, code, party, pos))
                added += 1
            snap_dates[(congress, code)] = sorted(
                snap_dates.get((congress, code), []) + [cong_start])
    return added


# ---------------------------------------------------------------------------
# Election resolutions
# ---------------------------------------------------------------------------

_STATE_PAREN = re.compile(r"\(([^)]*)\)")
_STATE_OF    = re.compile(r"\s+of\s+(.+)$", re.IGNORECASE)


def parse_member_ref(text: str) -> tuple[set, str]:
    """
    "Mr. Udall of New Mexico", "Mr. Scott (SC)", "Ms. Cortez Masto"
        → (last-name variants, state postal code or "")
    """
    name = _TITLE_PREFIX.sub("", text.strip())
    state = ""
    for m in _STATE_PAREN.finditer(name):
        inner = m.group(1).strip().rstrip(".")
        if inner.upper() in _STATE_NAMES:
            state = inner.upper()
        elif inner.lower() in _STATE_BY_NAME:
            state = _STATE_BY_NAME[inner.lower()]
    name = _STATE_PAREN.sub("", name)
    # Drop anything after stray punctuation ("Bennet. Mr. Reed", "McCormick, ____")
    name = re.split(r",|\.\s", name)[0]
    m = _STATE_OF.search(name)
    if m:
        st = m.group(1).strip().rstrip(".").lower()
        state = _STATE_BY_NAME.get(st, state)
        name = name[: m.start()]
    return lastname_variants(name), state


def load_elections(senators: Senators, code_by_norm: dict, congresses: set):
    """
    Returns
      recs    (bioguide_id, comm_code, congress) → [record, …] sorted by date
      rosters (congress, comm_code) → [roster, …] sorted by date, one per resolution:
              {date, resolution, side, n, bios, loose}  where `loose` holds the
              last-name variants of members that could not be identified
    """
    recs: dict[tuple, list] = defaultdict(list)
    rosters: dict[tuple, dict] = {}
    unresolved = Counter()
    unmapped = Counter()

    with open(ELECTIONS_CSV, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                cong = int(row["congress"])
            except ValueError:
                continue
            if cong not in congresses or not row["date"]:
                continue
            code = code_by_norm.get(norm_comm(row["committee"]))
            if not code:
                unmapped[(cong, row["committee"])] += 1
                continue
            d = date.fromisoformat(row["date"])
            side = row.get("party_designation", "")
            variants, state = parse_member_ref(row["member"])
            bio, ambiguous = senators.resolve(variants, d, cong, state=state, side=side)

            rk = (cong, code, row["resolution"], side)
            roster = rosters.setdefault(rk, {
                "date": row["date"], "resolution": row["resolution"], "side": side,
                "n": 0, "bios": set(), "loose": set(),
            })
            roster["n"] += 1
            if not bio:
                roster["loose"] |= {ascii_fold(v) for v in variants}
                unresolved[(cong, row["resolution"], row["member"],
                            "ambiguous" if ambiguous else "unknown")] += 1
                continue
            roster["bios"].add(bio)
            recs[(bio, code, cong)].append({
                "date":       row["date"],
                "resolution": row["resolution"],
                "side":       side,
                "rank":       row.get("rank", ""),
                "role":       row.get("role", ""),
            })

    for v in recs.values():
        v.sort(key=lambda r: (r["date"], r["resolution"]))
    by_comm: dict[tuple, list] = defaultdict(list)
    for (cong, code, _res, _side), roster in rosters.items():
        by_comm[(cong, code)].append(roster)
    for v in by_comm.values():
        v.sort(key=lambda r: (r["date"], r["resolution"]))

    if unmapped:
        print(f"  Election rows for committees with no roster code: {sum(unmapped.values())}")
        for (cong, comm), n in sorted(unmapped.items()):
            print(f"    {cong} {comm!r}: {n}")
    if unresolved:
        print(f"  Election rows with no identifiable senator: {sum(unresolved.values())}")
        for (cong, res, member, why), n in sorted(unresolved.items()):
            print(f"    {cong} {res} {member!r} ({why}): {n}")
    return recs, by_comm


# ---------------------------------------------------------------------------
# Build spells
# ---------------------------------------------------------------------------

_ROLE_TO_POSITION = {
    "chair": "Chairman", "chairman": "Chairman", "ranking member": "Ranking",
    "vice chairman": "Vice Chairman", "ex officio": "Ex Officio",
}


def build_spells(senators, obs, comm_meta, snap_dates, names, recs, rosters):
    groups: dict[tuple, list] = defaultdict(list)
    for snap_d, congress, member_id, comm_code, party, pos in obs:
        groups[(member_id, comm_code, congress)].append((snap_d, party, pos))

    stats = Counter()
    spells = []
    for key in sorted(set(groups) | set(recs)):
        member_id, comm_code, congress = key
        entries = sorted(groups.get(key, []))
        my_recs = recs.get(key, [])
        cong_start, cong_end = CONGRESS_DATES[congress]
        comm_rosters = rosters.get((congress, comm_code), [])
        full_rosters = [r for r in comm_rosters if r["n"] >= FULL_ROSTER_MIN]

        bio = "" if member_id.startswith("?") else member_id
        s_info = senators.info.get(bio, {})
        first_obs = entries[0][0] if entries else None
        last_obs  = entries[-1][0] if entries else None

        # ── Was this person a senator in this congress? ───────────────────
        served, chamber_end, chamber_reason = (
            senators.chamber_departure(bio, congress) if bio else (True, None, "")
        )
        if not served and not my_recs:
            stats["dropped: no longer a senator"] += 1
            continue

        # ── Holdover from the previous congress ───────────────────────────
        # Never named in a resolution and seen only in rosters that had not yet
        # been updated for this congress.  Ex officio members are never named
        # in resolutions, so they are exempt.
        if not my_recs and entries[-1][2] != "Ex Officio":
            later = [d for d in snap_dates.get((congress, comm_code), []) if d > last_obs]
            if full_rosters:
                cutoff = date.fromisoformat(full_rosters[0]["date"]) + HOLDOVER_LAG
                holdover = last_obs <= cutoff
            else:
                # Committee filled by other means (joint committees, commissions):
                # gone from the roster once it was refreshed early in the congress.
                holdover = bool(later) and last_obs <= cong_start + HOLDOVER_WINDOW
            if holdover:
                stats["dropped: holdover from previous congress"] += 1
                continue

        # ── Start date ────────────────────────────────────────────────────
        rec = my_recs[0] if my_recs else None
        if rec:
            start = date.fromisoformat(rec["date"])
            imputed = False
            # Observed on the committee before the first resolution naming them
            # (but after the congress organized): that resolution re-listed them.
            if first_obs and first_obs < start and full_rosters and \
                    first_obs >= date.fromisoformat(full_rosters[0]["date"]):
                start, imputed = first_obs, True
        else:
            start, imputed = first_obs, True

        # ── Party ─────────────────────────────────────────────────────────
        party = (entries[-1][1] if entries else "") or s_info.get("party", "")
        side = party_side(party, congress) if party else ""
        if not side and rec:
            side = rec["side"]     # majority not yet known: go by the resolution

        # ── End date ──────────────────────────────────────────────────────
        ends = []   # (date, kind)
        if cong_end:
            ends.append((cong_end - timedelta(days=1), "congress"))
        if chamber_end:
            ends.append((chamber_end, "chamber"))

        after = max(start, last_obs) if last_obs else start
        later_snaps = [d for d in snap_dates.get((congress, comm_code), []) if d > after]
        first_absent = later_snaps[0] if later_snaps else None

        res_end = None
        if rec:
            mine = {r["resolution"] for r in my_recs}
            my_variants = {ascii_fold(v) for v in
                           lastname_variants(ascii_fold(s_info.get("last", "")))}
            for roster in full_rosters:
                rd = date.fromisoformat(roster["date"])
                if rd <= after or roster["side"] != rec["side"]:
                    continue
                if roster["resolution"] in mine or bio in roster["bios"] \
                        or (roster["loose"] & my_variants):
                    continue
                if first_absent is None or rd <= first_absent:
                    res_end = rd - timedelta(days=1)
                break
        if res_end:
            ends.append((res_end, "resolution"))
        elif first_absent:
            ends.append((first_absent - timedelta(days=1), "snapshot"))

        if ends:
            end, kind = min(ends, key=lambda e: (e[0], e[1] != "chamber"))
            end_date = end.isoformat()
        else:
            end, kind, end_date = None, "ongoing", ""
        # Reported whenever the senator left the Senate during this congress,
        # even if they had already left this committee.
        departure_reason = chamber_reason if chamber_end else ""

        if end and end < start:
            stats["dropped: ended before it began"] += 1
            continue
        stats[f"end: {kind}"] += 1
        if not entries:
            stats["from resolution only"] += 1

        # ── Position ──────────────────────────────────────────────────────
        if entries:
            position = entries[-1][2]
        else:
            role = next((r["role"] for r in reversed(my_recs) if r["role"]), "")
            position = _ROLE_TO_POSITION.get(role.lower(), "Member")

        if bio:
            member_name, state = s_info["member_name"], s_info["state"]
        else:
            member_name, state = names[member_id]

        spells.append({
            "congress":             congress,
            "start_date":           start.isoformat(),
            "start_date_imputed":   imputed,
            "end_date":             end_date,
            "departure_reason":     departure_reason,
            "bioguide_id":          bio,
            "member_name":          member_name,
            "state":                state,
            "senator_class":        s_info.get("senator_class", ""),
            "party":                party,
            "party_designation":    side,
            "committee_name":       comm_meta.get((congress, comm_code),
                                                  comm_meta.get(comm_code, comm_code)),
            "committee_code":       comm_code,
            "resolution_rank":      rec["rank"] if rec else "",
            "roster_snapshot_rank": "",
            "position":             position,
            "resolution":           rec["resolution"] if rec else "",
            "resolution_date":      rec["date"] if rec else "",
        })

    return spells, stats


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    print("Loading senator data …")
    senators = Senators()
    print(f"  {len(senators.info):,} senators")

    print("Parsing committee snapshots …")
    obs, comm_meta, snap_dates, names = parse_committee_snapshots(senators)
    print(f"  {len(obs):,} (senator, committee, snapshot) observations")
    print(f"  {sum(isinstance(k, str) for k in comm_meta):,} unique committee codes")

    code_by_norm = {norm_comm(name): code for code, name in comm_meta.items()
                    if isinstance(code, str)}
    congresses = {c for c, _ in snap_dates}

    print("Loading senate elections …")
    recs, rosters = load_elections(senators, code_by_norm, congresses)
    print(f"  {len(recs):,} (senator, committee, congress) election entries")

    print("Carrying unchanged rosters into new congresses …")
    added = carry_forward(obs, snap_dates, rosters, load_lifespans())
    print(f"  {added:,} observations carried forward")

    print("Building spells …")
    spells, stats = build_spells(senators, obs, comm_meta, snap_dates, names, recs, rosters)
    spells.sort(key=lambda r: (r["congress"], r["start_date"],
                               r["bioguide_id"], r["committee_code"]))
    print(f"  {len(spells):,} spells")

    with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_FIELDS)
        writer.writeheader()
        writer.writerows(spells)

    with_elec   = sum(1 for s in spells if s["resolution"])
    missing_bio = sum(1 for s in spells if not s["bioguide_id"])
    reasons = Counter(s["departure_reason"] for s in spells if s["departure_reason"])
    print(f"\n  With election record   : {with_elec:,} ({with_elec/len(spells)*100:.1f}%)")
    for label, n in sorted(stats.items()):
        print(f"  {label:<40}: {n:,}")
    for reason, n in sorted(reasons.items()):
        print(f"  Departed ({reason:<22}): {n:,}")
    print(f"  Missing bioguide_id    : {missing_bio}")
    print(f"\nOutput → {OUTPUT_CSV}")


if __name__ == "__main__":
    main()
