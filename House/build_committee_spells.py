#!/usr/bin/env python3
"""
Build house_committee_spells.csv — one row per member × committee × period of
service within a congress.

Sources
-------
  MemberData_snapshots/MemberData_*.xml   member info and committee assignments
  house_elections.csv                      resolution numbers and dates
  house_resignations.csv                   CR citations and resignation dates
  house_committee_codes.json               committee code → full name

Logic
-----
  A spell exists for every (bioguide, comcode, congress) that is either seen in
  at least one roster snapshot or named in an election resolution (H.Res).
  Resolutions are what catch members who left a committee, or the House, before
  the first snapshot that lists committee assignments for a congress.

  Resolutions and resignation letters give only names.  Each is resolved to a
  bioguide_id using last name, first name, state, whether the member was in the
  House on that date, whether snapshots show them on that committee and, as a
  last resort, the party of the other members named in the same resolution.

  start_date: date of the earliest resolution electing the member; otherwise
              the date of the first snapshot listing them (imputed).

  end_date:   the earliest of
                • a committee resignation recorded in the Congressional Record;
                • the member's departure from the House (death, resignation,
                  expulsion; or the last snapshot listing them);
                • the day before the first later snapshot that still lists the
                  member but no longer lists the committee;
                • the end of the congress (blank if ongoing).

  A member who resigns from a committee and is later re-elected to it in the
  same congress gets two rows.

  State, district and party are those of the congress in question.  Committee
  rank and leadership role are taken from the last snapshot within the spell.

Output: house_committee_spells.csv
"""

import csv
import gzip
import json
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

SNAPSHOT_DIR  = Path("MemberData_snapshots")
COMM_CODES_FILE = Path("house_committee_codes.json")
ELECTIONS_CSV   = Path("house_elections.csv")
RESIGNATIONS_CSV = Path("house_resignations.csv")
OUTPUT_CSV      = Path("house_committee_spells.csv")

# congress_calendar.py lives in the repository root, one level up.
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import congress_calendar

# First congress with roster snapshots.
FIRST_CONGRESS = 114

# Inclusive start, exclusive end (day the next congress convened) for each
# congress through the current one, whose end is None.  Computed from today's
# date: see congress_calendar.py.
CONGRESS_DATES = congress_calendar.congress_dates(FIRST_CONGRESS)

# Which party held the House majority in each congress.  A congress missing
# from this table is filled in from the <majority> tag of the MemberData
# snapshots, so a new congress needs no entry.  An entry here takes precedence,
# which matters when control changes hands and the files are slow to say so.
MAJORITY_PARTY = {
    114: "R", 115: "R",
    116: "D", 117: "D",
    118: "R", 119: "R",
    120: "D",
}

# State postal abbreviation → lowercase full name (for "of State" key building).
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
    "WI": "wisconsin", "WY": "wyoming", "DC": "district of columbia",
    "PR": "puerto rico", "GU": "guam", "VI": "virgin islands",
    "AS": "american samoa", "MP": "northern mariana islands",
}

OUTPUT_FIELDS = [
    "congress", "start_date", "start_date_imputed", "end_date", "departure_reason",
    "bioguide_id", "member_name", "state", "district", "party", "party_designation",
    "committee_name", "committee_code", "resolution_rank", "roster_snapshot_rank", "role",
    "resolution", "resolution_date",
    "cr_citation", "resignation_date",
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def snapshot_date(path: Path) -> date:
    m = re.search(r"(\d{14})", path.name)
    if not m:
        raise ValueError(f"Cannot parse timestamp from {path.name}")
    return datetime.strptime(m.group(1), "%Y%m%d%H%M%S").date()


def date_to_congress(d: date):
    cong = congress_calendar.date_to_congress(d)
    return cong if cong in CONGRESS_DATES else None


_COMM_PREFIX = re.compile(r"^Committee (?:on|of)(?: the| The)?\s+", re.IGNORECASE)
_SMART_APOS  = re.compile(r"[''`]")
_WS          = re.compile(r"\s+")

_COMM_ALIASES = {
    "oversight and accountability":      "oversight and government reform",
    "oversight and reform":              "oversight and government reform",
    "education and the workforce":       "education and labor",
    "education and workforce":           "education and labor",
    "veterans affairs":                  "veterans' affairs",
}


def strip_comm_prefix(s: str) -> str:
    s = _SMART_APOS.sub("'", s.strip().rstrip(":"))
    s = _WS.sub(" ", s)
    return _COMM_PREFIX.sub("", s).strip()


def norm_comm(s: str) -> str:
    s = strip_comm_prefix(s).lower()
    s = _SMART_APOS.sub("'", s)
    s = _WS.sub(" ", s).strip()
    return _COMM_ALIASES.get(s, s)


_TITLE_PREFIX = re.compile(r"^(Mr\.|Ms\.|Mrs\.|Miss\.?|Dr\.)\s+", re.IGNORECASE)
_PARENTHETICAL = re.compile(r"\(.*?\)")
_OF_STATE = re.compile(r"\s+of\s+\S.*$", re.IGNORECASE)
_NAME_SUFFIX = re.compile(r",?\s+(Jr\.?|Sr\.?|I{2,}|IV|V|VI{0,3})\s*$", re.IGNORECASE)


def fold_diacritics(s: str) -> str:
    """Normalize accented characters to their ASCII equivalents (e.g., á → a)."""
    return unicodedata.normalize("NFD", s).encode("ascii", "ignore").decode("ascii")


def lastname_variants(name: str) -> set[str]:
    """Return a set of lower-case ASCII name tokens useful for fuzzy matching.

    When an "of STATENAME" qualifier is present it is preserved as an additional
    variant (e.g. "davis of california") so that state-qualified names take
    precedence in lookups over plain last names.
    """
    name = fold_diacritics(name)
    name = _TITLE_PREFIX.sub("", name.strip())
    name = _PARENTHETICAL.sub("", name)
    name = _NAME_SUFFIX.sub("", name)
    name_with_state = name.strip().rstrip(".,")
    name_plain = _OF_STATE.sub("", name_with_state).strip().rstrip(".,")
    parts = name_plain.split()
    if not parts:
        return set()
    variants = {parts[-1].lower(), name_plain.lower()}
    if len(parts) >= 2:
        variants.add(" ".join(parts[-2:]).lower())
    if name_with_state.lower() != name_plain.lower():
        variants.add(name_with_state.lower())
    return variants


# ---------------------------------------------------------------------------
# Load committee codes
# ---------------------------------------------------------------------------

def load_comm_codes() -> dict[str, str]:
    with open(COMM_CODES_FILE, encoding="utf-8") as f:
        raw = json.load(f)
    # Return code → short name (committee prefix stripped)
    return {code: strip_comm_prefix(name) for code, name in raw.items()}


# ---------------------------------------------------------------------------
# Parse roster snapshots
# ---------------------------------------------------------------------------

# A snapshot listing fewer members than this on a committee is not treated as
# evidence that anyone has left it (e.g. rosters blanked at a new congress).
MIN_COMMITTEE_ROSTER = 5
# Likewise for the House as a whole.
MIN_HOUSE_ROSTER = 400


def _xml_date(el):
    """Date from a MemberData element with a date="YYYYMMDD" attribute or text."""
    if el is None:
        return None
    attr = el.get("date", "")
    if re.fullmatch(r"\d{8}", attr):
        return datetime.strptime(attr, "%Y%m%d").date()
    for fmt in ("%B %d, %Y", "%B  %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime((el.text or "").strip(), fmt).date()
        except ValueError:
            pass
    return None


def _clean_district(s: str) -> str:
    return re.sub(r"(?<=\d)(st|nd|rd|th)$", "", (s or "").strip(), flags=re.IGNORECASE)


def parse_snapshots():
    """
    Returns
    -------
    names : dict[bioguide_id, str]
        Most recent official name of each member.
    roster : dict[(bioguide_id, congress), dict]
        Who was in the House in each congress: name parts, state, district,
        party (as of the last snapshot in that congress), the snapshot dates
        they appear in, sworn date, and — if they left mid-congress — the
        vacate date and cause reported for their seat.
    obs : list[tuple]
        (snapshot_date, congress, bioguide, comcode, rank_int, leadership_str, party_str)
    house_snaps : dict[congress, list[date]]
        Dates of snapshots listing a full House.
    comm_snaps : dict[(congress, comcode), list[date]]
        Dates of snapshots listing a real roster for that committee.
    """
    names: dict[str, tuple] = {}
    roster: dict[tuple, dict] = {}
    obs: list[tuple] = []
    house_snaps: dict[int, list] = defaultdict(list)
    comm_counts: dict[tuple, int] = Counter()
    majorities: dict[int, Counter] = defaultdict(Counter)

    files = sorted(SNAPSHOT_DIR.glob("MemberData_*.xml.gz"))
    print(f"  Parsing {len(files)} snapshots …", flush=True)

    for path in files:
        snap_date = snapshot_date(path)
        try:
            with gzip.open(path, "rb") as fh:
                root = ET.parse(fh).getroot()
        except ET.ParseError as exc:
            print(f"    XML error {path.name}: {exc}")
            continue

        # The file says which congress it describes; fall back on its date.
        congress = date_to_congress(snap_date)
        stated = (root.findtext("title-info/congress-num") or "").strip()
        if stated.isdigit() and int(stated) in CONGRESS_DATES:
            congress = int(stated)
        if congress is None:
            continue
        maj = (root.findtext("title-info/majority") or "").strip().upper()
        if maj:
            majorities[congress][maj] += 1

        n_members = 0
        for member in root.findall(".//member"):
            mi = member.find("member-info")
            if mi is None:
                continue
            state_el = mi.find("state")
            state = state_el.get("postal-code", "") if state_el is not None else ""
            district = _clean_district(mi.findtext("district"))

            # ── Seat's previous occupant, if it changed hands this congress ──
            pi = member.find("predecessor-info")
            if pi is not None:
                pbio = (pi.findtext("pred-memindex") or "").strip()
                vacate_d = _xml_date(pi.find("pred-vacate-date"))
                if pbio and vacate_d and date_to_congress(vacate_d) is not None:
                    pcong = date_to_congress(vacate_d)
                    rec = roster.setdefault((pbio, pcong), {"dates": []})
                    if "vacate_date" not in rec or vacate_d > rec["vacate_date"]:
                        rec["vacate_date"] = vacate_d
                        rec["cause"] = pi.get("cause", "")
                    rec.setdefault("lastname",  (pi.findtext("pred-lastname") or "").strip())
                    rec.setdefault("firstname", (pi.findtext("pred-firstname") or "").strip())
                    rec.setdefault("party",     (pi.findtext("pred-party") or "").strip())
                    rec.setdefault("state",     state)
                    rec.setdefault("district",  district)
                    pname = (pi.findtext("pred-official-name") or "").strip()
                    if pname and pbio not in names:
                        names[pbio] = (date.min, pname)

            bio = (mi.findtext("bioguideID") or "").strip()
            if not bio:
                continue
            n_members += 1

            official = (mi.findtext("official-name") or "").strip()
            if official and snap_date >= names.get(bio, (date.min, ""))[0]:
                names[bio] = (snap_date, official)

            rec = roster.setdefault((bio, congress), {"dates": []})
            rec["dates"].append(snap_date)
            # Snapshots are read in date order, so the last one wins.
            rec.update({
                "lastname":  (mi.findtext("lastname") or "").strip(),
                "firstname": (mi.findtext("firstname") or "").strip(),
                "state":     state,
                "district":  district,
                "party":     (mi.findtext("party") or "").strip(),
            })
            sworn = _xml_date(mi.find("sworn-date"))
            if sworn:
                rec["sworn"] = sworn

            ca = member.find("committee-assignments")
            if ca is None:
                continue
            for c in ca.findall("committee"):
                comcode = c.get("comcode", "").strip()
                if not comcode:
                    continue
                try:
                    rank = int(c.get("rank") or 0)
                except ValueError:
                    rank = 0
                leadership = (c.get("leadership") or "").strip()
                obs.append((snap_date, congress, bio, comcode, rank, leadership, rec["party"]))
                comm_counts[(congress, comcode, snap_date)] += 1

        if n_members >= MIN_HOUSE_ROSTER:
            house_snaps[congress].append(snap_date)

    for congress, tally in majorities.items():
        MAJORITY_PARTY.setdefault(congress, tally.most_common(1)[0][0])

    comm_snaps: dict[tuple, list] = defaultdict(list)
    for (congress, comcode, snap_date), n in sorted(comm_counts.items()):
        if n >= MIN_COMMITTEE_ROSTER:
            comm_snaps[(congress, comcode)].append(snap_date)

    return ({b: n for b, (_, n) in names.items()}, roster, obs,
            dict(house_snaps), dict(comm_snaps))


# ---------------------------------------------------------------------------
# Resolving names to members
# ---------------------------------------------------------------------------

# Members who left the House so late in a congress that no later snapshot
# records the vacancy: (bioguide_id, congress) → (last day in the House, reason).
KNOWN_DEPARTURES = {
    ("H001063", 114): ("2016-12-04", "resigned"),   # Janice Hahn → LA County supervisor
}

# Misspellings found in source resolutions → the name as it should read.
_MEMBER_TYPOS = {
    "mrs. rogers of washington": "Mrs. McMorris Rodgers",   # H.Res.68, 116th
    "mr. green of tennnesse":    "Mr. Green of Tennessee",  # H.Res.63, 117th
    "ms. herrera-butler":        "Ms. Herrera Beutler",     # H.Res.63, 117th
}
_CREDENTIALS = re.compile(r"\s+(M\.?D\.?|Ph\.?D\.?|MBA)\s*$", re.IGNORECASE)
# "Mr. A of X, and Miss B of Y" / "Mr. A (to rank …) and Mr. B": several members
# "Mrs. A. Mrs. B" / "Mr. A, B of Louisiana": several members
_MEMBER_SPLIT = re.compile(
    r"(?:,\s*(?:and\s+)?|\.\s+|\s+and\s+)(?=(?:Mr|Ms|Mrs|Miss)\b)"
    r"|,\s*(?=[A-Z][\w'-]+ of [A-Z])"
)


def split_members(text: str) -> list[str]:
    """Split a member field that holds more than one member."""
    text = re.split(r"\.\s+Resolved\b", text)[0]
    return [p.strip() for p in _MEMBER_SPLIT.split(_PARENTHETICAL.sub("", text)) if p.strip()]


class Directory:
    """Looks up the member a name in a resolution or resignation refers to."""

    def __init__(self, roster, obs, house_snaps):
        self.roster = roster
        self.house_snaps = house_snaps
        self.by_last: dict[tuple, set] = defaultdict(set)   # (congress, last) → bios
        self.by_last_word: dict[tuple, set] = defaultdict(set)  # fallback spellings
        for (bio, congress), rec in roster.items():
            last = fold_diacritics(rec.get("lastname", "")).lower()
            last = _NAME_SUFFIX.sub("", last).strip()
            if last:
                self.by_last[(congress, last)].add(bio)
                # "Herrera Beutler" is sometimes written "Beutler"; hyphens vary.
                words = re.split(r"[\s-]+", last)
                if len(words) > 1:
                    self.by_last_word[(congress, words[-1])].add(bio)
                    self.by_last_word[(congress, " ".join(words))].add(bio)
                    self.by_last_word[(congress, "-".join(words))].add(bio)
        self.on_committee: dict[tuple, list] = defaultdict(list)  # (bio, congress, code) → dates
        for snap_date, congress, bio, comcode, _rank, _lead, _party in obs:
            self.on_committee[(bio, congress, comcode)].append(snap_date)

    def window(self, bio: str, congress: int):
        """(first, last) dates the member can have been in the House this congress."""
        rec = self.roster[(bio, congress)]
        cong_start, cong_end = CONGRESS_DATES[congress]
        snaps = self.house_snaps.get(congress, [])
        dates = rec["dates"]

        lo = cong_start
        if rec.get("sworn") and rec["sworn"] > cong_start:
            lo = rec["sworn"]
        elif dates:
            earlier = [d for d in snaps if d < dates[0]]
            if earlier:
                lo = earlier[-1]

        hi = cong_end or date.max
        if rec.get("vacate_date"):
            hi = rec["vacate_date"]
        elif dates:
            later = [d for d in snaps if d > dates[-1]]
            if later:
                hi = later[0]
        return lo, hi

    def departure(self, bio: str, congress: int):
        """(last day in the House, reason) if the member left mid-congress, else (None, "")."""
        if (bio, congress) in KNOWN_DEPARTURES:
            d, reason = KNOWN_DEPARTURES[(bio, congress)]
            return date.fromisoformat(d), reason
        rec = self.roster.get((bio, congress), {})
        if rec.get("vacate_date"):
            reason = {"D": "died", "R": "resigned", "E": "expelled"}.get(
                rec.get("cause", ""), rec.get("cause", "") or "departed")
            return rec["vacate_date"], reason
        dates = rec.get("dates", [])
        if dates and any(d > dates[-1] for d in self.house_snaps.get(congress, [])):
            return dates[-1], "departed"
        return None, ""

    def candidates(self, congress: int, name: str) -> set:
        """
        Members of this congress a name could refer to, before any tie-breaking.
        `name` is e.g. "Mr. Scott", "Mr. Austin Scott of Georgia", "Gary Palmer".
        """
        raw = _MEMBER_TYPOS.get(name.strip().lower(), name)
        raw = fold_diacritics(_SMART_APOS.sub("'", raw.replace("\u2019", "'")))
        raw = _TITLE_PREFIX.sub("", raw.strip())
        raw = _PARENTHETICAL.sub("", raw)
        # Drop trailing roles and credentials: ", Chair", ", Ph.D.", " M.D"
        raw = raw.split(",")[0]
        raw = _CREDENTIALS.sub("", raw)
        raw = _NAME_SUFFIX.sub("", raw).strip().rstrip(".,")
        m = _OF_STATE.search(raw)
        state_name = ""
        if m:
            state_name = re.sub(r"^\s*of\s+", "", m.group(0), flags=re.IGNORECASE)
            state_name = state_name.strip().rstrip(".,").lower()
            raw = raw[: m.start()].strip().rstrip(".,")
        tokens = raw.lower().split()
        if not tokens:
            return set()

        # The last name is the longest run of trailing words that is a known
        # last name ("Wasserman Schultz", "Van Drew"); what precedes it is a
        # first name ("Austin Scott", "Frederica S. Wilson").
        found = set()
        for index in (self.by_last, self.by_last_word):
            if found:
                break
            found = self._lookup(index, congress, tokens, state_name)
        if not found:
            return set()
        # If a first name was given and matches someone, keep only those.
        if any(ok for _, ok in found):
            return {b for b, ok in found if ok}
        return {b for b, _ in found}

    def _lookup(self, index, congress, tokens, state_name) -> set:
        found = set()
        for k in range(len(tokens)):
            last = " ".join(tokens[k:])
            bios = index.get((congress, last), set())
            if not bios:
                continue
            given = tokens[:k]
            for bio in bios:
                rec = self.roster[(bio, congress)]
                if state_name and _STATE_NAMES.get(rec.get("state", ""), "") != state_name:
                    continue
                found.add((bio, bool(given) and self._first_matches(rec, given)))
            if found:
                break
        return found

    @staticmethod
    def _first_matches(rec, given: list) -> bool:
        first = fold_diacritics(rec.get("firstname", "")).lower().split()
        return bool(first) and first[0].rstrip(".") == given[0].rstrip(".")

    def resolve(self, congress: int, name: str, d, comcode: str = "",
                party: str = "") -> tuple[str, bool]:
        """
        Returns (bioguide_id, ambiguous).  Narrows candidates by, in order:
        membership of the House on date d, appearing on the committee in a
        snapshot, and party.
        """
        cands = self.candidates(congress, name)
        if not cands:
            return "", False

        def narrow(pred):
            nonlocal cands
            if len(cands) > 1:
                keep = {b for b in cands if pred(b)}
                if keep:
                    cands = keep

        if d:
            # Must have been in the House on that date.  Members-elect are
            # sometimes elected to committees "when sworn", hence the lead time.
            def in_house(b):
                lo, hi = self.window(b, congress)
                return lo - timedelta(days=30) <= d and \
                    (hi == date.max or d <= hi + timedelta(days=3))
            cands = {b for b in cands if in_house(b)}
            if not cands:
                return "", False
        if comcode:
            # On the committee in a snapshot taken after the date in question …
            narrow(lambda b: any(x >= d for x in self.on_committee.get((b, congress, comcode), []))
                   if d else bool(self.on_committee.get((b, congress, comcode))))
            narrow(lambda b: bool(self.on_committee.get((b, congress, comcode))))
        if party:
            narrow(lambda b: self.roster[(b, congress)].get("party") == party)
        if len(cands) == 1:
            return next(iter(cands)), False
        return "", True


# ---------------------------------------------------------------------------
# Committee ranks from election resolutions
# ---------------------------------------------------------------------------

def _build_within_party_roster(rows_with_idx: list[tuple[int, dict]]) -> dict[int, int]:
    """
    Build a within-party seniority roster from election rows for a single party side.

    Base elections (no rank_after) append members in chronological resolution order.
    Mid-congress additions (rank_after present) are inserted immediately after their
    named anchor; ties sharing the same anchor are broken by their ordinal rank.

    Returns {global_row_index: within_party_rank}.
    """
    sorted_rows = sorted(rows_with_idx,
                         key=lambda x: (x[1]["date"] or "0", int(x[1]["rank"] or 0)))

    res_groups: dict[tuple, list[tuple[int, dict]]] = {}
    for idx, row in sorted_rows:
        key = (row["date"], row["resolution"])
        res_groups.setdefault(key, []).append((idx, row))

    roster: list[tuple[frozenset, int]] = []

    for key in sorted(res_groups):
        group = res_groups[key]
        has_rank_after = any(row["rank_after"] for _, row in group)

        if not has_rank_after:
            for idx, row in group:
                roster.append((frozenset(lastname_variants(row["member"])), idx))
        else:
            anchor_map: dict[tuple, list[tuple[int, dict]]] = {}
            for idx, row in group:
                if row["rank_after"]:
                    member_vars = frozenset(lastname_variants(row["member"]))
                    roster[:] = [(nvs, i) for nvs, i in roster if not (nvs & member_vars)]
                    ak = tuple(sorted(lastname_variants(row["rank_after"])))
                    anchor_map.setdefault(ak, []).append((idx, row))
                else:
                    member_vars = frozenset(lastname_variants(row["member"]))
                    if not any(nvs & member_vars for nvs, _ in roster):
                        roster.append((frozenset(lastname_variants(row["member"])), idx))

            anchored: list[tuple[int, list]] = []
            for ak, additions in anchor_map.items():
                anchor_vars = set(ak)
                pos = next(
                    (i for i, (nvs, _) in enumerate(roster) if nvs & anchor_vars),
                    len(roster) - 1,
                )
                anchored.append((pos, additions))

            for pos, additions in sorted(anchored, key=lambda x: -x[0]):
                for j, (idx, row) in enumerate(additions):
                    roster.insert(pos + 1 + j,
                                  (frozenset(lastname_variants(row["member"])), idx))

    return {idx: rank for rank, (_, idx) in enumerate(roster, 1)}


def _classify_resolution(members: list[str], party_fn):
    """
    Classify a resolution as 'majority' or 'minority' by majority vote.
    Returns None if the resolution is genuinely mixed or has only one member.
    Uses an 80% threshold so a single misclassified member doesn't flip a result.
    """
    if len(members) <= 1:
        return None
    results = [party_fn(m) for m in members]
    maj = results.count("majority")
    total = len(results)
    if maj / total >= 0.8:
        return "majority"
    if (total - maj) / total >= 0.8:
        return "minority"
    return None


def _resolve_committee_ranks(rows_with_idx: list[tuple[int, dict]],
                              party_fn) -> dict[int, int]:
    """
    Split rows into majority/minority and build a within-party roster for each side.

    Per-member classification uses party_fn, but each resolution's classification
    is validated by majority vote: if ≥80% of a resolution's members classify as
    one side, all members of that resolution are assigned to that side.  This
    prevents a single ambiguous last name (e.g., "Mrs. Murphy" when both a
    Democrat and a Republican share the surname) from being placed in the wrong
    party's roster.

    Returns {global_row_index: within_party_rank}.
    """
    # Group rows by resolution to enable resolution-level classification
    by_res: dict[tuple, list[tuple[int, dict]]] = defaultdict(list)
    for idx, row in rows_with_idx:
        key = (row["date"], row["resolution"])
        by_res[key].append((idx, row))

    maj_rows: list[tuple[int, dict]] = []
    min_rows: list[tuple[int, dict]] = []
    for res_rows in by_res.values():
        members = [row["member"] for _, row in res_rows]
        res_party = _classify_resolution(members, party_fn)
        for idx, row in res_rows:
            member_party = party_fn(row["member"])
            effective_party = res_party if res_party else member_party
            if effective_party == "majority":
                maj_rows.append((idx, row))
            else:
                min_rows.append((idx, row))

    overrides: dict[int, int] = {}
    if maj_rows:
        overrides.update(_build_within_party_roster(maj_rows))
    if min_rows:
        overrides.update(_build_within_party_roster(min_rows))
    return overrides


# ---------------------------------------------------------------------------
# Load elections
# ---------------------------------------------------------------------------

def load_elections(directory: Directory, code_by_norm: dict):
    """
    Returns recs[(bioguide_id, comcode, congress)] = [record, …] sorted by date,
    each record {resolution, resolution_date, role, rank, from_rank_after}.

    Within-party seniority ranks are computed for every committee by combining all
    election resolutions for the same party side in chronological order.  Mid-congress
    additions that specify rank_after are inserted after their named anchor within the
    same party's roster.
    """
    all_rows: list[tuple[int, dict]] = []
    with open(ELECTIONS_CSV, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                cong = int(row["congress"])
            except ValueError:
                continue
            if cong not in CONGRESS_DATES or not row["date"]:
                continue
            # A row occasionally holds two members run together.
            for member in split_members(row["member"]) or [row["member"]]:
                all_rows.append((len(all_rows), {**row, "member": member}))

    # ── Pass 1: resolve each row to a member without using party ───────────
    resolved: dict[int, str] = {}
    pending: list[int] = []
    unmapped = Counter()
    codes: dict[int, str] = {}
    for idx, row in all_rows:
        cong = int(row["congress"])
        code = code_by_norm.get(norm_comm(row["committee"]), "")
        if not code:
            unmapped[(cong, row["committee"])] += 1
            continue
        codes[idx] = code
        bio, ambiguous = directory.resolve(cong, row["member"],
                                           date.fromisoformat(row["date"]), code)
        if bio:
            resolved[idx] = bio
        elif ambiguous:
            pending.append(idx)

    # ── Pass 2: break remaining ties with the party of the resolution ──────
    res_parties: dict[tuple, Counter] = defaultdict(Counter)
    for idx, row in all_rows:
        bio = resolved.get(idx)
        if bio:
            cong = int(row["congress"])
            res_parties[(cong, row["resolution"])][directory.roster[(bio, cong)].get("party", "")] += 1
    for idx in pending:
        row = all_rows[idx][1]
        cong = int(row["congress"])
        tally = res_parties.get((cong, row["resolution"]))
        if not tally:
            continue
        party, n = tally.most_common(1)[0]
        if party and n / sum(tally.values()) >= 0.8:
            bio, _ = directory.resolve(cong, row["member"], date.fromisoformat(row["date"]),
                                       codes[idx], party=party)
            if bio:
                resolved[idx] = bio

    unresolved = Counter()
    for idx, row in all_rows:
        if idx in codes and idx not in resolved:
            unresolved[(row["congress"], row["resolution"], row["member"])] += 1

    # ── Ranks ──────────────────────────────────────────────────────────────
    by_comm: dict[tuple, list[tuple[int, dict]]] = defaultdict(list)
    for idx, row in all_rows:
        by_comm[(int(row["congress"]), norm_comm(row["committee"]))].append((idx, row))

    rank_overrides: dict[int, int] = {}
    for (cong, comm), rows_with_idx in by_comm.items():
        maj_party = MAJORITY_PARTY.get(cong, "")
        side_by_name: dict[str, str] = {}
        for idx, row in rows_with_idx:
            bio = resolved.get(idx)
            if bio:
                party = directory.roster[(bio, cong)].get("party", "")
                side_by_name[row["member"]] = "majority" if party == maj_party else "minority"

        def party_fn(member_name, side_by_name=side_by_name):
            return side_by_name.get(member_name, "minority")

        rank_overrides.update(_resolve_committee_ranks(rows_with_idx, party_fn))

    recs: dict[tuple, list] = defaultdict(list)
    for idx, row in all_rows:
        bio = resolved.get(idx)
        if not bio:
            continue
        recs[(bio, codes[idx], int(row["congress"]))].append({
            "resolution":      row["resolution"],
            "resolution_date": row["date"],
            "role":            row.get("role", ""),
            "rank":            str(rank_overrides.get(idx, row["rank"])),
            "from_rank_after": bool(row["rank_after"]),
        })
    for v in recs.values():
        v.sort(key=lambda r: (r["resolution_date"], r["resolution"]))

    if unmapped:
        print(f"  Election rows for committees with no code: {sum(unmapped.values())}")
        for (cong, comm), n in sorted(unmapped.items()):
            print(f"    {cong} {comm!r}: {n}")
    if unresolved:
        print(f"  Election rows with no identifiable member: {sum(unresolved.values())}")
        for (cong, res, member), n in sorted(unresolved.items()):
            print(f"    {cong} {res} {member!r}: {n}")
    return recs


# ---------------------------------------------------------------------------
# Load resignations
# ---------------------------------------------------------------------------

# Short forms used in resignation letters.
_RESIGNATION_ALIASES = {
    "intelligence":      "IG00",
    "science":           "SY00",
    "weaponization of the federal government": "ZT00",
    "competition between the united states and the chinese communist party": "ZS00",
}


def committees_named(text: str, code_by_norm: dict) -> list[str]:
    """
    Committee codes for every committee named in a resignation's free-text
    committee list, e.g. "Ways And Means And Joint Committee On Taxation" or
    "Budget, Committee On Small Business,".
    """
    squash = lambda t: _WS.sub(" ", re.sub(r"[,;.]", " ", _SMART_APOS.sub("'", t.lower()))).strip()
    remaining = f" {squash(text)} "
    patterns = {squash(name): code for name, code in code_by_norm.items()}
    patterns.update({squash(strip_comm_prefix(name)): code
                     for name, code in code_by_norm.items()})
    for name, code in _RESIGNATION_ALIASES.items():
        patterns.setdefault(name, code)
    for alias, canonical in _COMM_ALIASES.items():
        if canonical in code_by_norm:
            patterns.setdefault(squash(alias), code_by_norm[canonical])

    codes = []
    for pat in sorted(patterns, key=len, reverse=True):
        if pat and f" {pat} " in remaining:
            remaining = remaining.replace(f" {pat} ", " | ")
            if patterns[pat] not in codes:
                codes.append(patterns[pat])
    return codes


def load_resignations(directory: Directory, code_by_norm: dict):
    """
    Returns resign[(bioguide_id, comcode, congress)] = [record, …] sorted by date,
    each record {cr_citation, resignation_date}.
    """
    resign: dict[tuple, list] = defaultdict(list)
    unresolved = Counter()
    with open(RESIGNATIONS_CSV, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                cong = int(row["congress"])
            except ValueError:
                continue
            if cong not in CONGRESS_DATES or not row.get("date"):
                continue
            d = date.fromisoformat(row["date"])
            codes = committees_named(row.get("committees", ""), code_by_norm)
            if not codes:
                unresolved[(cong, row["member_name"], row.get("committees", ""))] += 1
            for code in codes:
                bio, _ = directory.resolve(cong, row["member_name"], d, code)
                if not bio:
                    unresolved[(cong, row["member_name"], code)] += 1
                    continue
                rec = {"cr_citation": row.get("cr_citation", ""),
                       "resignation_date": row["date"]}
                if rec not in resign[(bio, code, cong)]:
                    resign[(bio, code, cong)].append(rec)
    for v in resign.values():
        v.sort(key=lambda r: r["resignation_date"])
    if unresolved:
        print(f"  Resignations with no identifiable member or committee: {sum(unresolved.values())}")
        for (cong, member, comm), n in sorted(unresolved.items()):
            print(f"    {cong} {member!r} / {comm!r}")
    return resign


# ---------------------------------------------------------------------------
# Build spells
# ---------------------------------------------------------------------------

# Rosters can take a little while to reflect a resignation.
ROSTER_LAG = timedelta(days=14)


def _segments(entries, my_recs, my_res, snaps):
    """
    Split one member's history on one committee in one congress into periods of
    service.  An election opens a period (if none is open); a resignation closes
    it.  `snaps` are the dates of snapshots listing the committee's roster.

    Returns a list of {recs, res, start}: res is None for a period left open;
    start is "" when it must be imputed from the first observation, or the
    date the member reappeared on the roster with no election on record.
    """
    events = [(r["resolution_date"], 0, r) for r in my_recs] + \
             [(r["resignation_date"], 1, r) for r in my_res]
    events.sort(key=lambda e: (e[0], e[1]))
    seen = sorted(e[0] for e in entries)

    segs, cur = [], None
    for i, (d, kind, rec) in enumerate(events):
        if kind == 0:
            if cur is None:
                cur = {"recs": [], "res": None, "start": d}
            cur["recs"].append(rec)
            continue

        day = date.fromisoformat(d)
        next_election = next((x[0] for x in events[i + 1:] if x[1] == 0), "9999")
        until = lambda x: x > day + ROSTER_LAG and x.isoformat() < next_election

        if cur is None and segs:
            # A second resignation with no election in between.  If the member
            # was still on the roster after the first, the later one is the
            # real end of their service.
            since = segs[-1]["res"]["resignation_date"]
            if any(since < x.isoformat() <= d for x in seen):
                segs[-1]["res"] = rec
            continue
        if cur is None:
            cur = {"recs": [], "res": None, "start": ""}   # no election on record

        # Still on the next roster: the letter gave up something else (typically
        # a chairmanship), not the seat.
        later = [x for x in snaps if until(x)]
        if later and later[0] in seen:
            continue

        cur["res"] = rec
        segs.append(cur)
        cur = None

        # Back on the roster later with no election on record (e.g. select
        # committees, whose members are appointed rather than elected).
        back = [x for x in seen if until(x)]
        if back:
            cur = {"recs": [], "res": None, "start": back[0].isoformat()}
    if cur is not None:
        segs.append(cur)
    if not segs:
        segs.append({"recs": [], "res": None, "start": ""})
    return segs


def build_spells(names, directory, obs, recs, resign, comm_codes, comm_snaps):
    """
    One spell per period of service for every (bioguide, comcode, congress) seen
    in a snapshot or named in an election resolution.
    """
    groups: dict[tuple, list] = defaultdict(list)
    for snap_date, congress, bio, comcode, rank, leadership, party in obs:
        groups[(bio, comcode, congress)].append((snap_date, rank, leadership, party))

    stats = Counter()
    spells = []

    for key in sorted(set(groups) | set(recs)):
        bio, comcode, congress = key
        entries = sorted(groups.get(key, []))
        cong_end = CONGRESS_DATES[congress][1]
        rinfo = directory.roster.get((bio, congress), {})
        member_dates = set(rinfo.get("dates", []))
        chamber_end, chamber_reason = directory.departure(bio, congress)
        comm_full = comm_codes.get(comcode, comcode)

        segs = _segments(entries, recs.get(key, []), resign.get(key, []),
                         comm_snaps.get((congress, comcode), []))

        # Hand each observation to the period in force when it was made: the
        # last period that had begun by then (rosters can lag a resignation).
        starts = [s["start"] for s in segs]
        seg_obs: list[list] = [[] for _ in segs]
        for e in entries:
            i = 0
            for k in range(1, len(segs)):
                if starts[k] and starts[k] <= e[0].isoformat():
                    i = k
            seg_obs[i].append(e)

        for seg, my_obs in zip(segs, seg_obs):
            rec = seg["recs"][0] if seg["recs"] else None
            res = seg["res"]
            if not rec and not my_obs:
                stats["skipped: resignation with no start on record"] += 1
                continue

            # ── Start date ────────────────────────────────────────────────
            if rec:
                start = date.fromisoformat(rec["resolution_date"])
                imputed = False
                # Seen on the committee before the first resolution matched to
                # them: that resolution re-ranked an existing member.
                if seg is segs[0] and my_obs and my_obs[0][0] < start:
                    start, imputed = my_obs[0][0], True
            elif seg["start"]:
                start, imputed = date.fromisoformat(seg["start"]), True
            else:
                start, imputed = my_obs[0][0], True

            # ── End date ──────────────────────────────────────────────────
            ends = []
            if cong_end:
                ends.append((cong_end, "congress"))
            if res:
                ends.append((date.fromisoformat(res["resignation_date"]), "resignation"))
            if chamber_end:
                ends.append((chamber_end, "chamber"))
            if not res:
                # Still in the House in a later snapshot, but off the committee.
                after = max(start, my_obs[-1][0]) if my_obs else start
                # (Rosters are still being filled in just after an election.)
                gone = [d for d in comm_snaps.get((congress, comcode), [])
                        if d > after and d > start + ROSTER_LAG and d in member_dates]
                if gone:
                    ends.append((gone[0] - timedelta(days=1), "snapshot"))

            if ends:
                end, kind = min(ends, key=lambda e: e[0])
                end_date = end.isoformat()
                if end < start:
                    stats["dropped: ended before it began"] += 1
                    continue
            else:
                kind, end_date = "ongoing", ""
            stats[f"end: {kind}"] += 1
            if not my_obs:
                stats["from resolution only"] += 1

            # ── Rank and role ─────────────────────────────────────────────
            ranked = next((r for r in seg["recs"] if r["from_rank_after"]), rec)
            last_rank       = my_obs[-1][1] if my_obs else 0
            last_leadership = my_obs[-1][2] if my_obs else ""
            role = last_leadership or (rec["role"] if rec else "")

            # Party when last seen on the committee (members do switch parties).
            party = (my_obs[-1][3] if my_obs else "") or rinfo.get("party", "")
            maj   = MAJORITY_PARTY.get(congress, "")
            party_designation = "majority" if (party and party == maj) else "minority"

            spells.append({
                "congress":             congress,
                "start_date":           start.isoformat(),
                "start_date_imputed":   imputed,
                "end_date":             end_date,
                "departure_reason":     chamber_reason,
                "bioguide_id":          bio,
                "member_name":          names.get(bio, ""),
                "state":                rinfo.get("state", ""),
                "district":             rinfo.get("district", ""),
                "party":                party,
                "party_designation":    party_designation,
                "committee_name":       comm_full,
                "committee_code":       comcode,
                "resolution_rank":      ranked["rank"] if ranked and ranked["rank"] else "",
                "roster_snapshot_rank": str(last_rank) if last_rank else "",
                "role":                 role,
                "resolution":           rec["resolution"] if rec else "",
                "resolution_date":      rec["resolution_date"] if rec else "",
                "cr_citation":          res["cr_citation"] if res else "",
                "resignation_date":     res["resignation_date"] if res else "",
            })

    return spells, stats


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    print("Loading committee codes …")
    comm_codes = load_comm_codes()
    code_by_norm = {norm_comm(name): code for code, name in comm_codes.items()}

    print("Parsing snapshots …")
    names, roster, obs, house_snaps, comm_snaps = parse_snapshots()
    directory = Directory(roster, obs, house_snaps)
    print(f"  {len(names):,} unique members")
    print(f"  {len(obs):,} (member, committee, snapshot) observations")

    print("Loading elections …")
    recs = load_elections(directory, code_by_norm)
    print(f"  {len(recs):,} (member, committee, congress) election entries")

    print("Loading resignations …")
    resign = load_resignations(directory, code_by_norm)
    print(f"  {len(resign):,} (member, committee, congress) resignation entries")

    print("Building spells …")
    spells, stats = build_spells(names, directory, obs, recs, resign, comm_codes, comm_snaps)
    spells.sort(key=lambda r: (r["congress"], r["start_date"], r["bioguide_id"], r["committee_code"]))
    print(f"  {len(spells):,} spells")

    with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_FIELDS)
        writer.writeheader()
        writer.writerows(spells)

    # Summary stats
    with_elec    = sum(1 for s in spells if s["resolution"])
    with_resign  = sum(1 for s in spells if s["resignation_date"])
    missing_name = sum(1 for s in spells if not s["member_name"])
    reasons      = Counter(s["departure_reason"] for s in spells if s["departure_reason"])
    both_ranks   = [(s["resolution_rank"], s["roster_snapshot_rank"])
                    for s in spells
                    if s["resolution_rank"] and s["roster_snapshot_rank"]]
    rank_match   = sum(1 for r, s in both_ranks if str(r) == str(s))
    rank_differ  = len(both_ranks) - rank_match
    print(f"\n  With election record   : {with_elec:,}")
    print(f"  With resignation       : {with_resign:,}")
    for label, n in sorted(stats.items()):
        print(f"  {label:<44}: {n:,}")
    for reason, n in sorted(reasons.items()):
        print(f"  Departed ({reason:<10})  : {n:,}")
    print(f"  Missing member name    : {missing_name}")
    print(f"\n  Rank comparison (spells with both sources):")
    print(f"    Total                : {len(both_ranks):,}")
    print(f"    Match                : {rank_match:,}")
    print(f"    Differ               : {rank_differ:,}")
    print(f"\nOutput → {OUTPUT_CSV}")


if __name__ == "__main__":
    main()
