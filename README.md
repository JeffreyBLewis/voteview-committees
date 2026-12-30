# VoteView Committee Spells

> **Development code — no warranty.** This repository is research software under active development. Outputs are provided as-is, without any guarantee of completeness, accuracy, or fitness for a particular purpose. Verify results against primary sources before relying on them.

Builds **committee spell data** for the U.S. House and Senate — one row per member × committee × congress (two rows in the rare case that a House member resigns from a committee and is re-elected to it in the same congress) — covering the 114th Congress onward (House) and the 112th Congress onward (Senate), through the current congress.

## Outputs

| File | Description |
|---|---|
| `House/house_elections.csv` | House committee election resolutions (H.Res) |
| `House/house_resignations.csv` | House committee resignation citations |
| `House/house_committee_spells.csv` | House committee spells |
| `Senate/senate_elections.csv` | Senate committee election resolutions (S.Res) |
| `Senate/senate_committee_spells.csv` | Senate committee spells |
| `Senate/senate_committee_lifespans.csv` | When each Senate and joint committee existed (from congress.gov) |

### Spell fields

| Field | Description |
|---|---|
| `congress` | Congress number |
| `start_date` | First day of committee service |
| `start_date_imputed` | True if start date came from a roster snapshot rather than an election resolution |
| `end_date` | Last day of committee service; blank if ongoing (see *How end dates are set*) |
| `departure_reason` | Set if the member left the chamber mid-congress: `died`, `resigned`, `expelled`, `temporary appointment` (Senate appointee whose term ended), or `departed` (left, reason and exact date not recorded) |
| `bioguide_id` | [Biographical Directory](https://bioguide.congress.gov) identifier |
| `member_name` | Member name |
| `state` | State abbreviation |
| `party` | Party abbreviation, as of the congress in question |
| `party_designation` | `majority` or `minority` based on member party vs. chamber majority (Senate independents are counted with the Democratic caucus) |
| `committee_name` | Full committee name |
| `committee_code` | Clerk/Secretary committee code |
| `resolution_rank` | Member's ordinal position within the committee as listed in the election resolution (blank if no matching resolution found) |
| `roster_snapshot_rank` | Member's ordinal position as recorded in the most recent roster snapshot within the congress (House only; blank for Senate) |
| `resolution` | H.Res / S.Res that established this assignment |
| `resolution_date` | Date the resolution was agreed to |

Senate spells also include `senator_class` and `position`. House spells also include `district` (as of the congress in question), `role`, `cr_citation`, and `resignation_date`.

### How spells are built

A spell exists for every member × committee × congress that is either seen in a roster snapshot or named in an agreed-to election resolution. Resolutions that were introduced but never adopted are ignored. Resolutions and resignation letters give only names, so each is matched to a `bioguide_id` using last name, first name, state, and whether the member was serving on that date.

### How end dates are set

The end date is the earliest of:

- a committee resignation recorded in the Congressional Record (House);
- the member's departure from the chamber — an exact date where one is recorded, otherwise the last roster snapshot that lists them;
- the day before a later resolution restating the committee's roster for the member's party without them (Senate);
- the day before the first later snapshot that no longer lists them on the committee;
- the end of the congress.

Dates taken from snapshots are approximate: the true date lies between two snapshots, which for Senate committees can be many months apart.

### New congresses

Nothing needs editing when a new congress begins. `congress_calendar.py` works out the current congress and each congress's dates from today's date; the majority party is read from the roster files; and the resolution downloaders search through the current congress. Three things still need a manual touch:

- If a congress convenes on a day other than January 3, add it to `CONVENING_OVERRIDES` in `congress_calendar.py`.
- A newly created Senate or joint committee is not fetched until a first snapshot of it is added to `Senate/SenateCommittees_snapshots/`; a new House committee needs its code added to `House/house_committee_codes.json`.
- The majority party of a new congress is read from the roster files, which can lag a change of control. To pin it, add the congress to `MAJORITY_PARTY` in the two spell builders; an entry there takes precedence. (The 120th is already entered.)

### Known gaps

- Senate committee rosters were first captured in December 2012, so the 112th Congress relies mainly on election resolutions.
- Committees not filled by simple resolution (joint committees, commissions, the Senate narcotics caucus) depend entirely on roster snapshots. Because a snapshot is saved only when a roster changes, the roster in force when a congress opens is carried into it, with an imputed start date on the first day of the congress — provided congress.gov shows the committee still existed. A member who left such a committee while staying in the Senate is end-dated only once the roster page changes.
- The Joint Congressional Committee on Inaugural Ceremonies is not listed on congress.gov, so its rosters are never carried forward.
- House roster snapshots begin in June 2015; members who left a committee earlier in the 114th Congress appear only if an election resolution names them.

## Data currency

| Chamber | Last update attempted | Last roster change |
|---|---|---|
| House | <!-- house-last-attempted -->2026-12-30<!-- /house-last-attempted --> | <!-- house-roster-date -->2026-12-29<!-- /house-roster-date --> |
| Senate | <!-- senate-last-attempted -->2026-12-30<!-- /senate-last-attempted --> | <!-- senate-roster-date -->2026-12-16<!-- /senate-roster-date --> |

## Data sources

| Source | Used for |
|---|---|
| [clerk.house.gov](https://clerk.house.gov/xml/lists/MemberData.xml) | House member and committee roster snapshots |
| [senate.gov committee XML](https://www.senate.gov/general/committee_membership/committee_memberships_SSAF.xml) | Senate committee roster snapshots |
| [senate.gov senator directory](https://www.senate.gov/general/contact_information/senators_cfm.xml) | Senator biographical data |
| [congress.gov API](https://api.congress.gov) | Committee election resolutions (H.Res / S.Res); committee start and end dates |
| Congressional Record | House committee resignation citations |

## Setup

```sh
poetry install
```


## Usage

```sh
make          # full update: check for roster changes, download elections/resignations
              # if the roster changed, then rebuild any stale CSVs
make download # check for roster changes and conditionally download elections/resignations
make spells   # rebuild stale CSVs from current inputs without fetching
```

When the roster changes, `make` and `make download` automatically download new election
resolutions and resignations. This requires a congress.gov API key:

```sh
export CONGRESS_GOV_API_KEY=<your_key>
make
```

To force-download elections or resignations regardless of roster change detection:

```sh
make download-elections    # re-fetch H.Res and S.Res election XMLs
make download-resignations # re-fetch House CR resignation HTMLs
```
