"""The key-protected, read-only plant summary for the wall tablet (GET /api/dashboard/plants). No database."""
import copy
import os
import sys
from datetime import date, datetime

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'source'))

import WebApp  # noqa: E402
import plant_service as svc  # noqa: E402
from routes import plant_routes  # noqa: E402
from tests.plant_fakes import FakePlantStore  # noqa: E402

TODAY = date(2026, 10, 14)
URL = '/api/dashboard/plants'
KEY = 'k' * 43
_WRITES = ('ensure', 'add_plant', 'update_plant', 'soft_delete_plant', 'restore_plant', 'add_room', 'rename_room',
           'soft_delete_room', 'restore_room', 'add_config', 'update_config', 'soft_delete_config', 'set_photo',
           'delete_photo', 'insert_days', 'upsert_day', 'add_event', 'delete_event')


class ReadOnlyStore(FakePlantStore):
    """A fake that fails the request on any write once `frozen`."""
    frozen = False

    def __getattribute__(self, name):
        if name in _WRITES and object.__getattribute__(self, 'frozen'):
            raise AssertionError(f'write attempted: {name}')
        return object.__getattribute__(self, name)


@pytest.fixture
def client(monkeypatch):
    store = ReadOnlyStore()
    monkeypatch.setattr(plant_routes, 'get_read_store', lambda: store)
    monkeypatch.setattr(plant_routes, '_server_today', lambda: TODAY)
    monkeypatch.setenv('DASHBOARD_API_KEY', KEY)
    plant_routes._key_failures.clear()
    plant_routes._key_locked_until.clear()
    clock = {'t': 1000.0}
    monkeypatch.setattr(plant_routes, '_key_now', lambda: clock['t'])
    c = WebApp.app.test_client()
    c.store, c.clock = store, clock
    return c


def _get(client, key=KEY, today=TODAY.isoformat(), ip='9.9.9.9'):
    headers = {'X-Forwarded-For': ip}
    if key is not None:
        headers['X-Dashboard-Key'] = key
    return client.get(URL + (f'?today={today}' if today else ''), headers=headers)


def _plant(store, name, created, mode='manual', interval=3, **extra):
    return store.add_plant(dict({'name': name, 'plant_type': 'fern', 'color': '#1e9d8b', 'irrigation_mode': mode,
                                 'interval_days': interval, 'auto_time': '07:00', 'created_at': created}, **extra))


def _water(store, pid, day):
    store.add_event(pid, 'water', datetime.combine(day, datetime.min.time()), 'manual', None)


# ── Auth ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize('value', [None, '', '   '])
def test_unset_key_is_503(client, monkeypatch, value):
    if value is None:
        monkeypatch.delenv('DASHBOARD_API_KEY')
    else:
        monkeypatch.setenv('DASHBOARD_API_KEY', value)
    r = _get(client)
    assert r.status_code == 503 and r.get_json()['ok'] is False


@pytest.mark.parametrize('key', [None, '', 'wrong', KEY[:-1], KEY + 'x', 'é'])
def test_missing_or_wrong_key_is_401(client, key):
    r = _get(client, key=key)
    assert r.status_code == 401 and r.get_json()['ok'] is False and 'plants' not in r.get_json()


def test_repeated_wrong_keys_lock_only_that_address(client):
    for _ in range(WebApp.AUTH_MAX_FAILURES):
        assert _get(client, key='bad').status_code == 401
    r = _get(client)
    assert r.status_code == 429 and int(r.headers['Retry-After']) > 0
    assert _get(client, ip='1.2.3.4').status_code == 200
    client.clock['t'] += WebApp.AUTH_LOCK_SECONDS + 1
    assert _get(client).status_code == 200


def test_wrong_keys_do_not_lock_the_password_login(client, monkeypatch):
    monkeypatch.setenv('ADMIN_PASSWORD', 'correct horse')
    WebApp._auth_failures.clear()
    WebApp._auth_locked_until.clear()
    for _ in range(WebApp.AUTH_MAX_FAILURES + 1):
        _get(client, key='bad')
    r = client.post('/api/auth/verify', json={'password': 'correct horse'}, headers={'X-Forwarded-For': '9.9.9.9'})
    assert r.get_json() == {'ok': True}


def test_key_opens_nothing_else_and_signs_nobody_in(client):
    r = _get(client)
    assert r.status_code == 200 and 'Set-Cookie' not in r.headers
    h = {'X-Dashboard-Key': KEY}
    for path in ('/api/plants', '/api/plants/rooms', '/api/plants/archive', '/api/plants/1/photo',
                 '/api/dashboard/plants/', '/api/dashboard', '/api/dashboard/plants/1', '/api/accounts/data'):
        assert client.get(path, headers=h).status_code == 401, path
    assert client.get('/plants', headers=h).status_code == 302
    assert client.post('/api/plants/water-due', json={}, headers=h).status_code == 401


def test_only_get_is_served(client):
    assert client.post(URL, headers={'X-Dashboard-Key': KEY}).status_code == 405


# ── Response ───────────────────────────────────────────────────────────────
def test_response_shape_and_every_status(client):
    s = client.store
    overdue = _plant(s, 'overdue', date(2026, 10, 1), room_id=1)
    due = _plant(s, 'due', date(2026, 10, 1))
    _water(s, due, date(2026, 10, 11))
    checked = _plant(s, 'checked', date(2026, 10, 1))
    s.upsert_day(checked, TODAY, soil_status='wet')
    _plant(s, 'ok', TODAY)
    _plant(s, 'auto', date(2026, 10, 1), mode='auto', interval=2)
    gone = _plant(s, 'deleted', date(2026, 10, 1))
    s.soft_delete_plant(gone)
    dead = _plant(s, 'dead', date(2026, 10, 1))
    s.update_plant(dead, {'died_at': date(2026, 10, 5)})
    s.frozen = True

    r = _get(client)
    d = r.get_json()
    assert r.status_code == 200 and r.headers['Cache-Control'] == 'no-store'
    assert set(d) == {'ok', 'today', 'plants'} and d['ok'] is True and d['today'] == '2026-10-14'
    by_name = {p['name']: p for p in d['plants']}
    assert {n: p['status'] for n, p in by_name.items()} == {
        'overdue': 'overdue', 'due': 'due', 'checked': 'checked', 'ok': 'ok', 'auto': 'auto'}
    assert by_name['overdue'] == {'id': overdue, 'name': 'overdue', 'room': s.rooms[1]['name'],
                                  'status': 'overdue', 'last_watered': None, 'days_since': 13,
                                  'interval_days': 3}
    assert by_name['due']['last_watered'] == '2026-10-11' and by_name['due']['days_since'] == 3
    assert by_name['due']['room'] is None


def test_plant_in_a_deleted_room_has_no_room(client):
    _plant(client.store, 'x', TODAY, room_id=1)
    client.store.soft_delete_room(1)
    assert _get(client).get_json()['plants'][0]['room'] is None


def test_matches_the_plants_page_without_writing(client):
    """The page records automatic waterings when it loads; this path computes them without writing."""
    s = client.store
    cfg = s.add_config({'name': 'טפטפת', 'style': 'weekdays', 'weekdays': [0, 3], 'time': '07:00'})
    _plant(s, 'interval', date(2026, 10, 1), mode='auto', interval=2)
    _plant(s, 'config', date(2026, 9, 1), mode='auto', config_id=cfg)
    stale = _plant(s, 'stale days', date(2026, 10, 2), mode='auto', interval=3)
    s.upsert_day(stale, date(2026, 10, 8), auto_expected=True)
    _plant(s, 'manual', date(2026, 10, 1))
    page = svc.build_payload(copy.deepcopy(s), TODAY)
    days_before, events_before = copy.deepcopy(s.days), copy.deepcopy(s.events)
    s.frozen = True

    got = _get(client).get_json()['plants']
    assert [(p['name'], p['status'], p['last_watered'], p['days_since']) for p in got] == \
           [(p['name'], p['status'], p['last_water'], p['days_since_water']) for p in page['plants']]
    assert any(p['last_watered'] for p in got)
    assert s.days == days_before and s.events == events_before


@pytest.mark.parametrize('raw', ['garbage', '2026-12-31'])
def test_bad_today_is_400(client, raw):
    assert _get(client, today=raw).status_code == 400


def test_missing_today_uses_server_date(client):
    assert _get(client, today=None).get_json()['today'] == '2026-10-14'


def test_server_error_does_not_leak_details(client, monkeypatch):
    def boom():
        raise RuntimeError('password=hunter2 host=secret.neon')
    monkeypatch.setattr(plant_routes, 'get_read_store', boom)
    r = _get(client)
    assert r.status_code == 500 and 'hunter2' not in r.get_data(as_text=True)


def test_read_store_does_not_create_or_alter_tables(monkeypatch):
    import database
    import plant_store
    monkeypatch.setattr(database, 'DataBase', lambda: object())
    monkeypatch.setattr(plant_store.PlantStore, 'ensure', lambda self: pytest.fail('ensure() writes to the DB'))
    assert isinstance(plant_routes.get_read_store(), plant_store.PlantStore)
