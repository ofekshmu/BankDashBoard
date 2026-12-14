"""DataBase.commit_changes marks the database changed, so the monthly pages generated before it show as stale.

A second, plain definition of the method further down the class used to replace the marking one. The mark
is coarse (every month goes stale), so a commit that changed nothing a monthly page shows must not set it.

No real database: the connection and cursor are fakes."""
import ast
import os
import time
from datetime import datetime

import pytest

import page_status

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _database_url_available():
    if os.environ.get('DATABASE_URL'):
        return True
    try:
        from dotenv import dotenv_values
    except ImportError:
        return False
    return bool(dotenv_values(os.path.join(ROOT, '.env')).get('DATABASE_URL'))


needs_database_module = pytest.mark.skipif(not _database_url_available(), reason='DATABASE_URL not configured')


class _Connection:
    def __init__(self):
        self.commits = 0

    def commit(self):
        self.commits += 1


class _Cursor:
    def __init__(self, rowcount):
        self.rowcount = rowcount

    def execute(self, sql, params=()):
        return self


def _db(rowcount=0):
    import database

    conn, cur = _Connection(), _Cursor(rowcount)

    class FakeBackedDB(database.DataBase):
        connection = property(lambda self: conn)
        cursor = property(lambda self: cur)

    return object.__new__(FakeBackedDB), conn


@pytest.fixture
def generated_month():
    # conftest.py points page_status at a temporary file, so the real Outputs/page_status.json is untouched.
    # Dated a minute back: time.time() is coarse on Windows, and a change on the same tick would read as fresh
    page_status._state['months']['2026_11'] = {'generated_at': time.time() - 60}
    assert page_status.get_status('2026_11') == 'fresh'
    return '2026_11'


@needs_database_module
def test_commit_changes_commits_and_makes_generated_months_stale(generated_month):
    db, conn = _db()
    db.commit_changes()
    assert conn.commits == 1
    assert page_status.get_status(generated_month) == 'stale'


@needs_database_module
def test_withdrawal_tagging_that_finds_nothing_leaves_months_fresh(generated_month):
    """It runs on every AppManager(), including the ones that only read."""
    db, conn = _db(rowcount=0)
    assert db.tag_direct_bank_withdrawals(datetime(2026, 11, 1), ['x'], 'withdrawal') == 0
    assert conn.commits == 1        # the transaction is still closed
    assert page_status.get_status(generated_month) == 'fresh'


@needs_database_module
def test_withdrawal_tagging_that_tags_a_row_makes_months_stale(generated_month):
    db, conn = _db(rowcount=1)
    assert db.tag_direct_bank_withdrawals(datetime(2026, 11, 1), ['x'], 'withdrawal') == 1
    assert conn.commits == 1
    assert page_status.get_status(generated_month) == 'stale'


def _parse(*parts):
    with open(os.path.join(ROOT, *parts), encoding='utf-8-sig') as f:
        return ast.parse(f.read())


def test_an_analysis_run_does_not_mark_the_database_changed():
    """The analysis only refreshes the accounts panel's automatic balance points, which no monthly page shows."""
    analyses = [n for n in ast.walk(_parse('source', 'AppManager.py'))
                if isinstance(n, ast.FunctionDef) and n.name in ('general_analysis', 'monthly_analysis')]
    assert len(analyses) == 2
    for func in analyses:
        calls = [n.lineno for n in ast.walk(func)
                 if isinstance(n, ast.Call) and getattr(n.func, 'attr', None) == 'commit_changes']
        assert calls == [], f'{func.name} calls commit_changes on lines {calls}'


def test_commit_changes_is_defined_once():
    """Checked in the source too: the tests above are skipped where the database module cannot be imported."""
    cls = next(n for n in _parse('source', 'database.py').body
               if isinstance(n, ast.ClassDef) and n.name == 'DataBase')
    assert len([n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'commit_changes']) == 1


# ── which writes mark: only those a monthly page shows ──────────────────────
@needs_database_module
def test_commit_without_stale_mark_commits_and_leaves_months_fresh(generated_month):
    db, conn = _db()
    db.commit_without_stale_mark()
    assert conn.commits == 1
    assert page_status.get_status(generated_month) == 'fresh'


@needs_database_module
def test_tagging_in_the_tagger_makes_months_stale(generated_month):
    db, conn = _db()
    db.set_category_ui('CardTransactions', 1, 'x')
    assert conn.commits == 1
    assert page_status.get_status(generated_month) == 'stale'


@needs_database_module
@pytest.mark.parametrize('rowcount, status', [(3, 'stale'), (0, 'fresh')])
def test_remapping_a_rule_marks_only_when_it_retags_something(generated_month, rowcount, status):
    db, conn = _db(rowcount=rowcount)
    assert db.remap_auto_tagged('name', 'x') == 2 * rowcount      # bank + card
    assert conn.commits == 1
    assert page_status.get_status(generated_month) == status


@needs_database_module
@pytest.mark.parametrize('fields, status', [({'tx_category': 'x'}, 'stale'),     # moves payments in/out of investments
                                            ({'growth_pct': 4}, 'fresh')])
def test_a_project_setting_marks_only_when_monthly_pages_use_it(generated_month, fields, status):
    db, conn = _db()
    db.update_housing_project('mona', **fields)
    assert conn.commits == 1
    assert page_status.get_status(generated_month) == status


class _RouteDB:
    """Stands for `DataBase()` in a route: records how it committed; every other method succeeds."""
    commits = []

    def commit_changes(self):
        _RouteDB.commits.append('mark')

    def commit_without_stale_mark(self):
        _RouteDB.commits.append('plain')

    def __getattr__(self, name):
        return lambda *args, **kwargs: 1


@pytest.fixture
def web(monkeypatch):
    import WebApp
    import database
    monkeypatch.setattr(database, 'DataBase', _RouteDB)
    monkeypatch.setattr(WebApp, '_cash_balance_map', lambda: {})
    monkeypatch.setattr(WebApp, '_invalidate_cash_cache', lambda: None)
    _RouteDB.commits = []
    return WebApp


def _post(web, view, body):
    with web.app.test_request_context(method='POST', json=body):
        assert view().get_json()['ok'] is True
    return _RouteDB.commits


@needs_database_module
def test_adding_a_bill_type_does_not_mark(web):
    assert _post(web, web.api_bills_types, {'name': 'x'}) == ['plain']


@needs_database_module
def test_adding_a_timeline_event_does_not_mark(web):
    assert _post(web, web.api_timeline_events, {'name': 'x', 'event_date': '2026-11-01'}) == ['plain']


@needs_database_module
def test_a_cash_reconcile_with_no_gap_does_not_mark(web):
    assert _post(web, web.cash_reconcile, {'entries': [{'currency': 'ILS', 'actual_balance': 0}]}) == ['plain']


@needs_database_module
def test_a_cash_reconcile_that_adds_a_row_marks(web):
    assert _post(web, web.cash_reconcile, {'entries': [{'currency': 'ILS', 'actual_balance': 5}]}) == ['mark']


@pytest.mark.parametrize('source_file, wanted', [
    ('WebApp.py', lambda name: name.startswith(('api_bills', 'api_timeline'))),
    ('AppManager.py', lambda name: name == 'Insert_other_account_status'),
])
def test_bills_timeline_and_accounts_never_mark(source_file, wanted):
    """No monthly page shows them. Every such writer, not only the ones exercised above."""
    funcs = [n for n in ast.walk(_parse('source', source_file)) if isinstance(n, ast.FunctionDef) and wanted(n.name)]
    assert funcs
    marking = [(f.name, n.lineno) for f in funcs for n in ast.walk(f)
               if isinstance(n, ast.Call) and getattr(n.func, 'attr', None) == 'commit_changes']
    assert marking == []
