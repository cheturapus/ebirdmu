"""Match photos using checklist duration, capture time, and GPS.

Timed checklists are assumed not to overlap. A credible Incidental match can
still compete with a timed checklist, so check both before choosing.
"""

import bisect
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, List, Optional, Tuple

from parsers import ChecklistSummary, ChecklistDetail

# --- tunable thresholds ----------------------------------------------------
GPS_RADIUS_M = 15.0            # photo must be this close to a pin
GPS_MAX_ACCURACY_M = 15.0      # photo GPS reporting worse accuracy than this is ignored
STATIONARY_BEFORE_SEC = 30
STATIONARY_AFTER_SEC = 5 * 60
INCIDENTAL_GPS_SEC = 3 * 60
INCIDENTAL_NEAR_SEC = 60       # "within 1 min" of an incidental's start time
INCIDENTAL_FAR_SEC = 5 * 60    # ...while the other incidental is MORE than 5 min away
INCIDENTAL_TIME_RULE = "both neighbours incidental: photo within 1 min of this one's start, other more than 5 min away"


@dataclass
class MatchResult:
    photo_dt: datetime
    status: str  # "auto" | "flagged"
    matched_checklist_id: Optional[str] = None            # set if status == "auto"
    rule: str = ""                                        # which rule produced the auto-match
    default_checklist: Optional[ChecklistSummary] = None  # set if flagged
    alternative_checklists: List[ChecklistSummary] = field(default_factory=list)
    note: str = ""


# --- helpers ---------------------------------------------------------------

def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle (haversine) distance in metres."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _dist_to(c: ChecklistSummary, gps) -> Optional[float]:
    if gps is None or c.lat is None or c.lon is None:
        return None
    return distance_m(gps[0], gps[1], c.lat, c.lon)


def _usable_gps(gps, accuracy_m) -> Tuple[Optional[Tuple[float, float]], str]:
    """Returns (gps or None, explanation if it can't be used)."""
    if gps is None:
        return None, "photo has no GPS"
    if accuracy_m is not None and accuracy_m > GPS_MAX_ACCURACY_M:
        return None, (f"photo GPS accuracy ({accuracy_m:.0f} m) is worse than "
                      f"{GPS_MAX_ACCURACY_M:.0f} m, so it was not used")
    return gps, ""


def _auto(photo_dt: datetime, checklist: ChecklistSummary, rule: str) -> MatchResult:
    return MatchResult(photo_dt=photo_dt, status="auto",
                       matched_checklist_id=checklist.checklist_id, rule=rule)


def _seconds_from_start(checklist: ChecklistSummary, photo_dt: datetime) -> float:
    return abs((checklist.start_dt - photo_dt).total_seconds())


def _prior_timed(checklists, photo_dt, get_detail, include_stationary):
    """Look past Incidental lists to find duration coverage and recent ends."""
    stationary = []
    for checklist in reversed(checklists):
        detail = get_detail(checklist)
        if detail.end_dt is None:
            continue
        if detail.contains(photo_dt):
            return checklist, stationary
        if not include_stationary or (photo_dt - detail.end_dt).total_seconds() > STATIONARY_AFTER_SEC:
            break
        if detail.is_stationary:
            stationary.append(checklist)
    return None, stationary


def _time_only_incidental(photo_dt, prior, following, incidentals, get_detail):
    """Keep the original time-only rule for an isolated match between two Incidentals."""
    if len(incidentals) != 1 or len(prior) != 1 or len(following) != 1:
        return None, None
    pick = incidentals[0]
    if _seconds_from_start(pick, photo_dt) > INCIDENTAL_NEAR_SEC:
        return None, None
    earlier, later = prior[0], following[0]
    if pick == earlier:
        other = later
    elif pick == later:
        other = earlier
    else:
        return None, None
    if _seconds_from_start(other, photo_dt) <= INCIDENTAL_FAR_SEC or not get_detail(other).is_incidental:
        return None, None
    return pick, other


def _flagged(photo_dt, contenders, prior, following, reason):
    # Present actual contenders first, then the usual manual review options.
    options = {}
    for checklist in [*contenders, *reversed(prior), *following]:
        options.setdefault(checklist.checklist_id, checklist)
    default = next(iter(options.values()), None) if contenders or prior else None
    alternatives = [c for c in options.values() if c != default]
    return MatchResult(photo_dt, "flagged", default_checklist=default,
                       alternative_checklists=alternatives, note=reason)


def match_photo(
    photo_dt: datetime,
    checklists: List[ChecklistSummary],
    get_detail: Callable[[ChecklistSummary], ChecklistDetail],
    photo_gps: Optional[Tuple[float, float]] = None,
    gps_accuracy_m: Optional[float] = None,
) -> MatchResult:
    """Compare the photo with checklists sorted by local start time."""
    starts = [c.start_dt for c in checklists]
    split = bisect.bisect_right(starts, photo_dt)
    day_start = photo_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    first_today = bisect.bisect_left(starts, day_start)
    past_today = bisect.bisect_left(starts, day_start + timedelta(days=1))
    prior = checklists[bisect.bisect_left(starts, starts[split - 1]):split] if split else []
    following = checklists[split:bisect.bisect_right(starts, starts[split])] if split < len(starts) else []

    gps, gps_note = _usable_gps(photo_gps, gps_accuracy_m)
    active, recent_stationary = _prior_timed(
        checklists[first_today:split], photo_dt, get_detail, include_stationary=gps is not None
    )
    if active and gps is None:
        return _auto(photo_dt, active, "inside checklist duration")

    # Inspect every nearby Incidental, including ties and checklists on the same side of the photo.
    incidental_window = INCIDENTAL_GPS_SEC if active else INCIDENTAL_FAR_SEC
    lo = bisect.bisect_left(starts, photo_dt - timedelta(seconds=incidental_window), lo=first_today)
    hi = bisect.bisect_right(starts, photo_dt + timedelta(seconds=incidental_window), hi=past_today)
    incidentals = [c for c in checklists[lo:hi] if get_detail(c).is_incidental]
    gps_incidentals = [c for c in incidentals if _seconds_from_start(c, photo_dt) <= INCIDENTAL_GPS_SEC]
    distances = {c.checklist_id: _dist_to(c, gps) for c in gps_incidentals}
    near_incidentals = [c for c in gps_incidentals
                        if distances[c.checklist_id] is not None and distances[c.checklist_id] <= GPS_RADIUS_M]
    unknown_incidentals = [c for c in gps_incidentals if distances[c.checklist_id] is None]

    if active:
        if near_incidentals:
            return _flagged(photo_dt, [active, *near_incidentals, *unknown_incidentals], prior, following,
                            "photo falls inside a checklist's duration and its GPS also fits a nearby Incidental")
        return _auto(photo_dt, active, "inside checklist duration")

    time_pick, other = _time_only_incidental(photo_dt, prior, following, incidentals, get_detail)
    if gps is None:
        if time_pick:
            return _auto(photo_dt, time_pick, INCIDENTAL_TIME_RULE)
        return _flagged(photo_dt, gps_incidentals, prior, following, gps_note)

    start_limit = photo_dt + timedelta(seconds=STATIONARY_BEFORE_SEC)
    soon = checklists[split:bisect.bisect_right(starts, start_limit, hi=past_today)]
    stationary = recent_stationary + [c for c in soon if get_detail(c).is_stationary]
    distances.update((c.checklist_id, _dist_to(c, gps)) for c in stationary)
    near_stationary = [c for c in stationary
                       if distances[c.checklist_id] is not None and distances[c.checklist_id] <= GPS_RADIUS_M]
    unknown_stationary = [c for c in stationary if distances[c.checklist_id] is None]

    if time_pick:
        distance = distances[time_pick.checklist_id]
        other_distance = _dist_to(other, gps)
        accuracy = gps_accuracy_m if gps_accuracy_m is not None else GPS_MAX_ACCURACY_M
        clearly_far = distance is not None and distance > GPS_RADIUS_M + accuracy
        points_to_other = (other_distance is not None and other_distance <= GPS_RADIUS_M
                           and (distance is None or distance > GPS_RADIUS_M))
        if clearly_far or points_to_other:
            return _flagged(photo_dt, [time_pick, *near_incidentals, *near_stationary, other], prior, following,
                            "photo timing and GPS disagree about the Incidental checklist")

    contenders = near_incidentals + near_stationary
    if time_pick and time_pick not in contenders:
        contenders.append(time_pick)
    unknown = [c for c in unknown_incidentals + unknown_stationary if c not in contenders]
    if len(contenders) > 1:
        return _flagged(photo_dt, contenders + unknown, prior, following,
                        "more than one checklist fits the photo's timing and location")
    if contenders and unknown:
        return _flagged(photo_dt, contenders + unknown, prior, following,
                        "a nearby checklist has no pin coordinates to rule it out")
    if near_incidentals:
        pick = near_incidentals[0]
        return _auto(photo_dt, pick, f"incidental within {INCIDENTAL_GPS_SEC // 60} min and photo GPS "
                     f"{distances[pick.checklist_id]:.0f} m from its pin")
    if near_stationary:
        pick = near_stationary[0]
        if pick.start_dt > photo_dt:
            seconds = (pick.start_dt - photo_dt).total_seconds()
            timing = f"starts {seconds:.0f} s after the photo"
        else:
            minutes = (photo_dt - get_detail(pick).end_dt).total_seconds() / 60
            timing = f"ended {minutes:.1f} min before the photo"
        return _auto(photo_dt, pick, f"stationary list {timing} and photo GPS "
                     f"{distances[pick.checklist_id]:.0f} m from its pin")
    if time_pick:
        return _auto(photo_dt, time_pick, INCIDENTAL_TIME_RULE)

    return _flagged(photo_dt, gps_incidentals + stationary, prior, following,
                    f"no checklist covers the photo time or has a qualifying pin within {GPS_RADIUS_M:.0f} m")
