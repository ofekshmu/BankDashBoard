"""Interval tuning for manual plants — pure functions (no DB, no Flask).

Two signals, both using the watering dates *and* the soil reports:
  A. days from a watering until the first day the soil is reported dry (needs 3 valid cycles, median);
  B. soil state on the watering day itself: watering while the soil is still moist = interval too short.
A replaces B once it has enough cycles. Nothing here writes anything: the result is a proposal.
"""
from datetime import timedelta
from statistics import median

MOIST = ('humid', 'wet')
MIN_CYCLES = 3
MIN_B_WATERINGS = 5
B_MOIST_SHARE = 0.6
B_RECENT_DAYS = 14          # signal B needs a watering this recent (rain-fed plants have none)
COOLDOWN_DAYS = 14          # no new proposal this soon after an interval change
MOISTURE_LOVING = ('fern', 'birdsnest')   # moist soil at watering is their preference, not a sign
MIN_INTERVAL, MAX_INTERVAL = 1, 60
_DAY = timedelta(days=1)


def _after(rows, start):
    return sorted((r for r in rows if start is None or r['day'] > start), key=lambda r: r['day'])


def days_to_dry_cycles(rows, today, start=None):
    """Days from each watering to the first dry day, for the cycles that can be trusted.

    A cycle is valid when the day before the dry day was observed humid/wet (otherwise the dry day
    could have come earlier and the figure would just echo the watering rhythm). A dry day equal to the
    next watering day ends the previous cycle ("checked dry, then watered"); a dry day on a watering day
    never starts the cycle after it. Rows on or before `start` are ignored.
    """
    rows = _after(rows, start)
    soil = {r['day']: r['soil_status'] for r in rows if r['soil_status']}
    waters = [r['day'] for r in rows if r['watered']]
    out = []
    for i, w in enumerate(waters):
        end = waters[i + 1] if i + 1 < len(waters) else today
        first_dry = next((d for d in sorted(soil) if w < d <= end and soil[d] == 'dry'), None)
        if first_dry is None:
            continue
        before = first_dry - _DAY
        if before >= w and soil.get(before) in MOIST:
            out.append((first_dry - w).days)
    return out


def soil_at_watering(rows, start=None):
    """(waterings that have a soil report that day, how many of them were humid/wet)."""
    rows = [r for r in _after(rows, start) if r['watered'] and r['soil_status']]
    return len(rows), sum(1 for r in rows if r['soil_status'] in MOIST)


def _clamp(n):
    return max(MIN_INTERVAL, min(MAX_INTERVAL, n))


def _proposal(plant, new, basis, reason, evidence):
    """`evidence` holds the counts the basis rests on: `cycles_counted` for the median of cycles,
    `waterings_counted` + `moist_waterings` for the soil on watering days."""
    return {'plant_id': plant['id'], 'kind': 'tuned', 'level': 'info',
            'text': f"{plant['name']}: {reason}",
            'action': {'type': 'set_interval', 'value': new},
            'current_interval': plant['interval_days'], 'proposed_interval': new,
            'basis': basis, 'reason': reason, **evidence}


def tuned_suggestion(plant, rows, today, reset_at=None):
    """(suggestion or None, has_enough_cycles) for one manual plant not on a shared config.

    `rows` are PlantDays rows (day, soil_status, watered), ideally ~90 days. `reset_at` is the day of the
    plant's last move / repotting. The suggestion is a 'tuned' proposal, an 'insufficient_data' note
    (what is missing), or None (nothing to say).
    """
    interval = plant['interval_days']
    changed = plant.get('interval_changed_at')
    start = max((d for d in (changed, reset_at) if d), default=None)
    cycles = days_to_dry_cycles(rows, today, start)
    enough = len(cycles) >= MIN_CYCLES

    if changed and (today - changed).days < COOLDOWN_DAYS:
        return None, enough
    rejected = plant.get('rejected_at')
    if rejected and (today - rejected).days < interval:
        return None, enough

    if enough:
        new = _clamp(int(median(cycles) + 0.5))
        if new == interval:
            return None, True
        reason = (f'האדמה מתייבשת בערך {new} ימים אחרי ההשקיה (חציון של {len(cycles)} מחזורים) '
                  f'— מומלץ מרווח של {new} ימים במקום {interval}')
        return _proposal(plant, new, 'median_days_to_dry', reason, {'cycles_counted': len(cycles)}), True

    n, moist = soil_at_watering(rows, start)
    recent = any(r['watered'] and (today - r['day']).days <= B_RECENT_DAYS for r in rows)
    if (plant.get('plant_type') not in MOISTURE_LOVING and recent
            and n >= MIN_B_WATERINGS and moist / n >= B_MOIST_SHARE):
        new = _clamp(interval + 1)
        if new == interval:
            return None, False
        reason = (f'ב-{moist} מתוך {n} ההשקיות האחרונות האדמה הייתה עדיין לחה '
                  f'— מומלץ להאריך את המרווח ל-{new} ימים')
        return _proposal(plant, new, 'soil_at_watering', reason,
                         {'waterings_counted': n, 'moist_waterings': moist}), False

    missing = (f'חסרים {MIN_CYCLES - len(cycles)} מחזורים תקינים (יש {len(cycles)} מתוך {MIN_CYCLES}); '
               'כדאי לדווח מצב אדמה גם בימים שבין ההשקיות')
    return ({'plant_id': plant['id'], 'kind': 'insufficient_data', 'level': 'info',
             'text': f"{plant['name']}: {missing}", 'action': None, 'missing': missing}, False)
