"""
Parsers for eBird pages:
  - parse_list_page(html)      -> list of ChecklistSummary (id, start_dt, location)
  - parse_checklist_detail(html) -> ChecklistDetail (protocol, duration_minutes or None)

These are pure functions: HTML in, structured data out. No network calls here,
so they can be unit-tested directly against saved sample HTML files.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional, List

from bs4 import BeautifulSoup


# eBird protocol code(s) treated as "Stationary". I believe Stationary is P21 but
# could not confirm it from eBird's documentation -- verify against one of your
# own stationary checklists (the test harness prints the code on every lookup).
STATIONARY_PROTOCOL_IDS = {"P21"}


@dataclass
class ChecklistSummary:
    checklist_id: str
    start_dt: datetime
    location: str
    lat: Optional[float] = None   # pin coordinates, read from the location text
    lon: Optional[float] = None


@dataclass
class ChecklistDetail:
    checklist_id: str
    start_dt: datetime               # start time taken from the list page
    protocol: str                    # display label, e.g. "Traveling (P22)"
    duration_minutes: Optional[int]  # None if incidental / no duration recorded
    warning: str = ""                # non-empty if something looked off
    protocol_id: str = ""            # raw eBird protocol code, e.g. "P22"

    @property
    def is_incidental(self) -> bool:
        return self.duration_minutes is None

    @property
    def is_stationary(self) -> bool:
        return self.protocol_id in STATIONARY_PROTOCOL_IDS

    @property
    def end_dt(self) -> Optional[datetime]:
        if self.duration_minutes is None:
            return None
        return self.start_dt + timedelta(minutes=self.duration_minutes)

    def contains(self, dt: datetime) -> bool:
        """Does this checklist's time span contain the given timestamp?"""
        if self.duration_minutes is None:
            return False
        end_dt = self.start_dt + timedelta(minutes=self.duration_minutes)
        return self.start_dt <= dt <= end_dt


# --- List page parsing ---------------------------------------------------

# Matches: "Checklist S123456789 - Saturday, July 11, 2026, 2:02 PM"
_TITLE_RE = re.compile(
    r"Checklist\s+(S\d+)\s*-\s*[A-Za-z]+,\s*(.+?,\s*\d{4},\s*\d{1,2}:\d{2}\s*[APap][Mm])"
)

# Matches checklists with NO time component, e.g.:
# "Checklist S123456780 - Wednesday, July 1, 2026"
# These are excluded from matching entirely (per user: likely mis-entered
# Historical-protocol checklists), but are reported so they can be cleaned up.
_TITLE_NO_TIME_RE = re.compile(
    r"Checklist\s+(S\d+)\s*-\s*[A-Za-z]+,\s*([A-Za-z]+\s+\d{1,2},\s*\d{4})\s*$"
)


@dataclass
class TimelessChecklist:
    checklist_id: str
    date_str: str
    location: str


_COORD_RE = re.compile(r"\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)\s*$")


def _parse_coords(location: str):
    """Pull the trailing '(lat,lon)' out of text like 'Park, City CN-XX (22.99,113.31)'."""
    m = _COORD_RE.search(location or "")
    if not m:
        return None, None
    return float(m.group(1)), float(m.group(2))


def parse_list_page(html: str):
    """
    Parse a My eBird checklist list page.
    Returns (rows, timeless_rows):
      rows          -> list[ChecklistSummary], usable for matching
      timeless_rows -> list[TimelessChecklist], excluded from matching,
                        reported so they can be reviewed/deleted.
    """
    soup = BeautifulSoup(html, "html.parser")
    results = []
    timeless = []

    for a in soup.find_all("a", href=re.compile(r"^/checklist/S\d+")):
        title = a.get("title", "")

        row = a.find_parent("li", class_=lambda c: c and "ResultsStats" in c)
        location = ""
        if row is not None:
            loc_div = row.find("div", class_=lambda c: c and "ResultsStats-details-location" in c)
            if loc_div:
                location = loc_div.get_text(strip=True)

        m = _TITLE_RE.search(title)
        if m:
            checklist_id, dt_str = m.group(1), m.group(2)
            try:
                start_dt = datetime.strptime(dt_str, "%B %d, %Y, %I:%M %p")
            except ValueError:
                continue
            lat, lon = _parse_coords(location)
            results.append(ChecklistSummary(checklist_id=checklist_id, start_dt=start_dt,
                                            location=location, lat=lat, lon=lon))
            continue

        m2 = _TITLE_NO_TIME_RE.search(title)
        if m2:
            checklist_id, date_str = m2.group(1), m2.group(2)
            timeless.append(TimelessChecklist(checklist_id=checklist_id, date_str=date_str, location=location))
            continue

        # Neither pattern matched -- unexpected title format, silently skipped
        # but could be logged if this starts happening often.

    return results, timeless


# --- Checklist detail via the eBird API ----------------------------------

# Display names only; the matching logic never depends on these.
_PROTOCOL_NAMES = {
    "P20": "Incidental",
    "P21": "Stationary",
    "P22": "Traveling",
    "P23": "Area",
}

_OBSDT_FORMATS = [
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%d %b %Y %H:%M",
    "%d %B %Y %H:%M",
]


def _parse_obs_dt(s):
    if not s:
        return None
    s = str(s).strip()
    for fmt in _OBSDT_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def parse_api_checklist(data: dict, checklist_id: str, start_dt: datetime) -> ChecklistDetail:
    """
    Turn the JSON from  GET https://api.ebird.org/v2/product/checklist/view/<id>
    into a ChecklistDetail.

    Duration comes from "durationHrs" (hours, e.g. 0.6833 = 41 min). A checklist
    with no durationHrs is treated as having no duration (incidental).
    The start time used for matching is still the one from the list page;
    the API's own "obsDt" is only used as a cross-check.
    """
    protocol_id = data.get("protocolId") or "?"
    protocol = f"{_PROTOCOL_NAMES.get(protocol_id, 'Protocol')} ({protocol_id})"

    hrs = data.get("durationHrs")
    duration_minutes = None
    if hrs is not None:
        try:
            duration_minutes = int(round(float(hrs) * 60))
        except (TypeError, ValueError):
            duration_minutes = None

    warning = ""
    if data.get("obsTimeValid") is False:
        warning = "eBird says this checklist has no valid start time."
    else:
        api_dt = _parse_obs_dt(data.get("obsDt"))
        if api_dt is None:
            warning = (f"couldn't read the API's obsDt value ({data.get('obsDt')!r}) "
                       f"to cross-check the start time.")
        elif api_dt != start_dt:
            warning = (f"start time on the list page ({start_dt}) differs from the "
                       f"API's ({api_dt}); using the list page's.")

    return ChecklistDetail(
        checklist_id=checklist_id,
        start_dt=start_dt,
        protocol=protocol,
        duration_minutes=duration_minutes,
        warning=warning,
        protocol_id=protocol_id,
    )
