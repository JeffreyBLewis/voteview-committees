"""
Congress numbers and dates, computed from the calendar.

Shared by the House and Senate scripts so that nothing needs editing when a new
congress begins: the current congress, its start date and the end date of the
one before it all follow from today's date.

A congress convenes on January 3 of each odd-numbered year unless Congress set
another day by law.  Those exceptions are listed in CONVENING_OVERRIDES; add a
line there if a future congress convenes on a different day.
"""

from datetime import date

# Congresses that did not convene on January 3.
CONVENING_OVERRIDES = {
    108: date(2003, 1, 7),
    109: date(2005, 1, 4),
    110: date(2007, 1, 4),
    111: date(2009, 1, 6),
    112: date(2011, 1, 5),
    114: date(2015, 1, 6),
}


def today() -> date:
    """Today's date (a separate function so tests can substitute another day)."""
    return date.today()


def congress_start(congress: int) -> date:
    """The day a congress convened (or is due to convene)."""
    if congress in CONVENING_OVERRIDES:
        return CONVENING_OVERRIDES[congress]
    return date(1789 + 2 * (congress - 1), 1, 3)


def date_to_congress(d: date) -> int:
    """The congress in session on date d."""
    congress = (d.year - 1789) // 2 + 1
    # Early January of an odd year may still belong to the previous congress.
    if d < congress_start(congress):
        congress -= 1
    return congress


def current_congress() -> int:
    return date_to_congress(today())


def congress_dates(first: int) -> dict:
    """
    {congress: (start, end)} from `first` through the current congress.
    start is inclusive; end is exclusive (the day the next congress convened)
    and is None for the current, ongoing congress.
    """
    current = current_congress()
    return {
        c: (congress_start(c), congress_start(c + 1) if c < current else None)
        for c in range(first, current + 1)
    }
