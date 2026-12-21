from datetime import date, timedelta

from src_utils.plant_tuning import days_to_dry_cycles, soil_at_watering, tuned_suggestion

T = date(2026, 12, 21)


def _plant(**kw):
    p = {'id': 1, 'name': 'פיקוס', 'irrigation_mode': 'manual', 'interval_days': 5, 'plant_type': 'tree',
         'created_at': date(2026, 8, 1), 'interval_changed_at': None, 'rejected_at': None,
         'rejected_interval': None, 'config_name': None}
    p.update(kw)
    return p


def _rows(spec):
    """spec: {days_ago: (soil_status, watered)} -> rows (oldest first), only the days given."""
    return sorted(({'day': T - timedelta(days=i), 'soil_status': s, 'watered': w,
                    'auto_expected': False, 'auto_confirmed': False} for i, (s, w) in spec.items()),
                  key=lambda r: r['day'])


def _cycle(spec, ago_water, days_to_dry, soil_before='humid'):
    """One watering `ago_water` days ago; humid the day before the dry day; dry after `days_to_dry`."""
    spec[ago_water] = (None, True)
    spec[ago_water - days_to_dry + 1] = (soil_before, False)
    spec[ago_water - days_to_dry] = ('dry', False)


def _three_cycles(days_to_dry=3):
    spec = {}
    for ago in (30, 20, 10):
        _cycle(spec, ago, days_to_dry)
    return _rows(spec)


# ── signal A: days until dry ────────────────────────────────────────────────
def test_cycle_counts_days_from_watering_to_first_dry_day():
    assert days_to_dry_cycles(_three_cycles(3), T) == [3, 3, 3]


def test_cycle_needs_a_moist_observation_the_day_before():
    spec = {}
    _cycle(spec, 20, 3, soil_before=None)   # the day before the dry day was not observed
    assert days_to_dry_cycles(_rows(spec), T) == []


def test_dry_on_the_next_watering_day_ends_the_previous_cycle():
    spec = {10: (None, True), 6: ('humid', False), 5: ('dry', True)}   # checked dry, then watered
    assert days_to_dry_cycles(_rows(spec), T) == [5]


def test_dry_on_the_watering_day_does_not_start_a_cycle():
    spec = {10: ('dry', True), 9: ('humid', False)}
    assert days_to_dry_cycles(_rows(spec), T) == []


def test_history_before_the_cutoff_is_ignored():
    assert days_to_dry_cycles(_three_cycles(3), T, start=T - timedelta(days=15)) == [3]


# ── signal B: soil at watering ──────────────────────────────────────────────
def test_soil_at_watering_counts_only_waterings_with_a_soil_report():
    rows = _rows({9: ('humid', True), 8: ('dry', True), 7: (None, True), 6: ('wet', True)})
    assert soil_at_watering(rows) == (3, 2)


# ── tuned_suggestion ────────────────────────────────────────────────────────
def test_signal_a_proposes_the_median():
    s, enough = tuned_suggestion(_plant(interval_days=5), _three_cycles(3), T)
    assert enough
    assert s['kind'] == 'tuned' and s['basis'] == 'median_days_to_dry'
    assert s['proposed_interval'] == 3 and s['current_interval'] == 5 and s['cycles_counted'] == 3
    assert s['action'] == {'type': 'set_interval', 'value': 3} and s['reason']


def test_signal_a_silent_when_the_interval_already_fits():
    s, enough = tuned_suggestion(_plant(interval_days=3), _three_cycles(3), T)
    assert s is None and enough


def _moist_waterings(n, moist, last_ago=2):
    spec = {}
    for i in range(n):
        spec[last_ago + 4 * i] = ('humid' if i < moist else 'dry', True)
    return _rows(spec)


def test_signal_b_proposes_one_day_longer():
    s, enough = tuned_suggestion(_plant(interval_days=2), _moist_waterings(6, 4), T)
    assert not enough
    assert s['kind'] == 'tuned' and s['basis'] == 'soil_at_watering'
    assert s['proposed_interval'] == 3 and s['action']['value'] == 3
    assert s['waterings_counted'] == 6 and s['moist_waterings'] == 4
    assert 'cycles_counted' not in s


def test_signal_b_needs_five_waterings_with_soil():
    s, _ = tuned_suggestion(_plant(), _moist_waterings(4, 4), T)
    assert s['kind'] == 'insufficient_data'


def test_signal_b_needs_sixty_percent_moist():
    s, _ = tuned_suggestion(_plant(), _moist_waterings(6, 3), T)
    assert s['kind'] == 'insufficient_data'


def test_signal_b_muted_for_moisture_loving_plants():
    for t in ('fern', 'birdsnest'):
        s, _ = tuned_suggestion(_plant(plant_type=t), _moist_waterings(6, 6), T)
        assert s['kind'] == 'insufficient_data'


def test_signal_b_needs_a_watering_in_the_last_two_weeks():
    s, _ = tuned_suggestion(_plant(), _moist_waterings(6, 6, last_ago=20), T)
    assert s['kind'] == 'insufficient_data'


def test_signal_a_replaces_signal_b():
    rows = _three_cycles(3)
    s, _ = tuned_suggestion(_plant(interval_days=5), rows, T)
    assert s['basis'] == 'median_days_to_dry'


def test_no_proposal_within_two_weeks_of_an_interval_change():
    p = _plant(interval_days=2, interval_changed_at=T - timedelta(days=13))
    assert tuned_suggestion(p, _moist_waterings(6, 6), T)[0] is None


def test_waterings_before_the_interval_change_do_not_count():
    p = _plant(interval_days=2, interval_changed_at=T - timedelta(days=15))
    s, _ = tuned_suggestion(p, _moist_waterings(6, 6), T)   # only 3 waterings are newer than the change
    assert s['kind'] == 'insufficient_data'


def test_waterings_before_a_move_do_not_count():
    s, _ = tuned_suggestion(_plant(interval_days=2), _moist_waterings(6, 6), T, reset_at=T - timedelta(days=15))
    assert s['kind'] == 'insufficient_data'


def test_rejected_proposal_does_not_return_for_one_interval():
    p = _plant(interval_days=2, rejected_at=T - timedelta(days=1), rejected_interval=3)
    assert tuned_suggestion(p, _moist_waterings(6, 6), T)[0] is None
    p = _plant(interval_days=2, rejected_at=T - timedelta(days=2), rejected_interval=3)
    assert tuned_suggestion(p, _moist_waterings(6, 6), T)[0]['kind'] == 'tuned'


def test_insufficient_data_says_what_is_missing():
    s, _ = tuned_suggestion(_plant(), _rows({5: (None, True), 4: ('humid', False)}), T)
    assert s['kind'] == 'insufficient_data' and s['action'] is None
    assert s['missing'] and '3' in s['missing']


def test_interval_is_clamped():
    s, _ = tuned_suggestion(_plant(interval_days=60), _moist_waterings(6, 6), T)
    assert s is None   # already at the maximum
