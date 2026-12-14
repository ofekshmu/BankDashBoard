"""The category list lives in the database: it used to be categories.json, and a category added on the
deployed site went to a temporary copy that the next cold start threw away.

The real DataBase methods run against an in-memory sqlite database — nothing real is read or written."""
import json
import os
import sqlite3

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _database_url_available():
    if os.environ.get('DATABASE_URL'):
        return True
    try:
        from dotenv import dotenv_values
    except ImportError:
        return False
    return bool(dotenv_values(os.path.join(ROOT, '.env')).get('DATABASE_URL'))


pytestmark = pytest.mark.skipif(not _database_url_available(), reason='DATABASE_URL not configured')

TX_TABLES = ('BankTransactions', 'CardTransactions', 'CashTransactions', 'TransactionSplits')


class _Cursor:
    """The DataBase cursor's interface (execute returns the cursor) over sqlite."""

    def __init__(self, conn):
        self.conn, self.c = conn, None

    def execute(self, sql, params=()):
        self.c = self.conn.execute(sql.replace('%s', '?'), params)
        return self

    def fetchone(self):
        return self.c.fetchone()

    def fetchall(self):
        return self.c.fetchall()

    @property
    def rowcount(self):
        return self.c.rowcount


@pytest.fixture
def env(monkeypatch, tmp_path):
    import database
    from Constants import Paths

    seed = tmp_path / 'categories.json'
    seed.write_text(json.dumps(['מצרכים', 'רכב', 'Mona']), encoding='utf-8')
    monkeypatch.setattr(Paths, 'CATEGORY_JSON', str(seed))

    conn = sqlite3.connect(':memory:')
    conn.create_function('to_regclass', 1, lambda name: name if conn.execute(
        'SELECT 1 FROM sqlite_master WHERE lower(name) = lower(?)', (name,)).fetchone() else None)
    for table in TX_TABLES:
        conn.execute(f'CREATE TABLE {table} (category TEXT)')

    shared_cursor = _Cursor(conn)

    class SqliteDB(database.DataBase):
        connection = property(lambda self: conn)
        cursor = property(lambda self: shared_cursor)

        def _table_exists(self, name):
            return False

    def make_db():
        """A new server process: nothing remembered but what is in the database."""
        monkeypatch.setattr(database.DataBase, '_DataBase__categories_ready', False, raising=False)
        return object.__new__(SqliteDB)

    db = make_db()

    class Factory:
        """Stands for `DataBase()`; keeps the once-per-process flag the methods set on that name."""
        _DataBase__categories_ready = False

        def __new__(cls):
            return db

    monkeypatch.setattr(database, 'DataBase', Factory)
    return db, make_db, conn, seed


def test_the_list_starts_as_the_json_file_in_its_order(env):
    db = env[0]
    assert db.get_categories() == ['מצרכים', 'רכב', 'Mona']


def test_an_added_category_survives_a_restart_and_the_file_is_not_written(env):
    db, make_db, _, seed = env
    before = seed.read_text(encoding='utf-8')
    assert db.add_category('Childcare') is True
    assert make_db().get_categories() == ['מצרכים', 'רכב', 'Mona', 'Childcare']
    assert seed.read_text(encoding='utf-8') == before


def test_adding_an_existing_category_changes_nothing(env):
    db = env[0]
    assert db.add_category('רכב') is False
    assert db.get_categories() == ['מצרכים', 'רכב', 'Mona']


def test_a_restart_does_not_bring_back_a_removed_category(env):
    db, make_db = env[0], env[1]
    db.replace_category(frm='רכב', to='Mona')
    db.commit_changes()
    assert make_db().get_categories() == ['מצרכים', 'Mona']


def test_renaming_keeps_the_place_in_the_list_and_retags_the_transactions(env):
    db, conn = env[0], env[2]
    conn.execute("INSERT INTO CardTransactions VALUES ('רכב')")
    counts = db.replace_category(frm='רכב', to='תחבורה')
    db.commit_changes()
    assert db.get_categories() == ['מצרכים', 'תחבורה', 'Mona']
    assert counts['CardTransactions'] == 1
    assert conn.execute('SELECT category FROM CardTransactions').fetchone()[0] == 'תחבורה'


def test_canonical_spelling_comes_from_the_stored_list(env):
    db = env[0]
    db.add_category('Childcare')
    assert db.canonical_category('  CHILDCARE ') == 'Childcare'
    assert db.canonical_category('אין כזאת') == 'אין כזאת'


def test_the_tagger_lists_what_it_added(env):
    import WebApp
    with WebApp.app.test_request_context(method='POST', json={'name': 'Childcare'}):
        assert WebApp.tagger_categories_add().get_json() == {'ok': True}
    with WebApp.app.test_request_context(method='POST', json={'name': 'Childcare'}):
        assert WebApp.tagger_categories_add().get_json()['ok'] is False
    with WebApp.app.test_request_context():
        names = [c['name'] for c in WebApp.tagger_categories().get_json()['categories']]
    assert 'Childcare' in names


def test_the_command_line_list_is_the_stored_one(env):
    from src_utils.utils import utils
    env[0].add_category('Childcare')
    assert utils.get_saved_categories(sort=False) == ['מצרכים', 'רכב', 'Mona', 'Childcare']
