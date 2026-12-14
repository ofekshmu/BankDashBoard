"""The auto-tag rules live in the database: they used to be auto_tagger.json, and a rule saved on the
deployed site went to a temporary copy that the next cold start threw away.

A rule is a category, "No Match" (never tag this name) or null (not decided yet). The real DataBase methods
run against an in-memory sqlite database — nothing real is read or written."""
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

SEED = {'סופר': 'מצרכים', 'ביט': 'No Match', 'חדש': None, 'דלק': 'רכב'}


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

    seed = tmp_path / 'auto_tagger.json'
    seed.write_text(json.dumps(SEED, ensure_ascii=False), encoding='utf-8-sig')
    monkeypatch.setattr(Paths, 'AUTO_TAGGER_JSON', str(seed))

    conn = sqlite3.connect(':memory:')
    conn.create_function('to_regclass', 1, lambda name: name if conn.execute(
        'SELECT 1 FROM sqlite_master WHERE lower(name) = lower(?)', (name,)).fetchone() else None)

    shared_cursor = _Cursor(conn)

    class SqliteDB(database.DataBase):
        connection = property(lambda self: conn)
        cursor = property(lambda self: shared_cursor)

    def make_db():
        """A new server process: nothing remembered but what is in the database."""
        monkeypatch.setattr(database.DataBase, '_DataBase__auto_tag_rules_ready', False, raising=False)
        return object.__new__(SqliteDB)

    db = make_db()

    class Factory:
        """Stands for `DataBase()`; keeps the once-per-process flag the methods set on that name."""
        _DataBase__auto_tag_rules_ready = False

        def __new__(cls):
            return db

    monkeypatch.setattr(database, 'DataBase', Factory)
    return db, make_db, conn, seed


@pytest.fixture
def web(env):
    """call(view, ...) runs a WebApp endpoint and returns its JSON."""
    import WebApp

    def call(view, json_body=None, query=None):
        kwargs = {'method': 'POST', 'json': json_body} if json_body is not None else {'query_string': query}
        with WebApp.app.test_request_context(**kwargs):
            return getattr(WebApp, view)().get_json()

    return call


# ── the store ─────────────────────────────────────────────────────────────

def test_the_rules_start_as_the_json_file_including_null_and_no_match(env):
    assert env[0].get_auto_tag_rules() == SEED


def test_null_rule_and_no_rule_are_told_apart(env):
    db = env[0]
    assert db.find_auto_tag_rule('חדש') == (True, None)
    assert db.find_auto_tag_rule('ביט') == (True, 'No Match')
    assert db.find_auto_tag_rule('לא קיים') == (False, None)


def test_a_saved_rule_survives_a_restart_and_the_file_is_not_written(env):
    db, make_db, _, seed = env
    before = seed.read_bytes()
    db.set_auto_tag_rule('פז', 'רכב')
    db.set_auto_tag_rule('סופר', 'No Match')
    db.set_auto_tag_rule('דלק', None)
    assert make_db().get_auto_tag_rules() == {**SEED, 'פז': 'רכב', 'סופר': 'No Match', 'דלק': None}
    assert seed.read_bytes() == before


def test_a_later_change_to_the_file_changes_nothing(env):
    db, make_db, _, seed = env
    db.get_auto_tag_rules()
    seed.write_text(json.dumps({'אחר': 'רכב'}), encoding='utf-8')
    assert make_db().get_auto_tag_rules() == SEED


def test_an_unreadable_file_does_not_leave_an_empty_table(env):
    db, make_db, _, seed = env
    good = seed.read_bytes()
    seed.write_text('{ not json', encoding='utf-8')
    with pytest.raises(ValueError):
        db.get_auto_tag_rules()
    seed.write_bytes(good)
    assert make_db().get_auto_tag_rules() == SEED


def test_a_file_larger_than_one_insert_is_seeded_whole(env):
    db, _, _, seed = env
    many = {f'עסק {i}': 'מצרכים' for i in range(1234)}
    seed.write_text(json.dumps(many), encoding='utf-8')
    assert db.get_auto_tag_rules() == many


def test_redirecting_moves_only_the_rules_of_that_category(env):
    db, make_db = env[0], env[1]
    assert db.redirect_auto_tag_rules('רכב', 'תחבורה') == 1
    assert make_db().get_auto_tag_rules() == {**SEED, 'דלק': 'תחבורה'}


# ── the command line and the auto-tag pass ────────────────────────────────

def test_looking_a_name_up_never_adds_it(env):
    from src_utils.utils import utils
    assert utils.auto_tagger(' סופר ') == 'מצרכים'
    assert utils.auto_tagger('ביט') == 'No Match'
    assert utils.auto_tagger('חדש') is None
    assert utils.auto_tagger('לא קיים') is None
    assert env[0].get_auto_tag_rules() == SEED


def test_a_new_or_null_name_takes_the_category_without_asking(env, monkeypatch):
    from src_utils.utils import utils
    monkeypatch.setattr(utils, 'template_menu', lambda *a: pytest.fail('asked'))
    assert utils.auto_tagger(' פז ', 'רכב') == 'רכב'
    assert utils.auto_tagger('חדש', 'No Match') == 'No Match'
    assert env[1]().get_auto_tag_rules() == {**SEED, 'פז': 'רכב', 'חדש': 'No Match'}


@pytest.mark.parametrize('name, answer, expected', [
    ('ביט', 0, 'No Match'), ('ביט', 1, 'רכב'), ('סופר', 0, 'מצרכים'), ('סופר', 1, 'רכב')])
def test_changing_an_existing_rule_needs_approval(env, monkeypatch, name, answer, expected):
    from src_utils.utils import utils
    monkeypatch.setattr(utils, 'template_menu', lambda *a: answer)
    assert utils.auto_tagger(name, 'רכב') == expected
    assert env[1]().find_auto_tag_rule(name) == (True, expected)


def test_the_auto_tag_pass_tags_only_names_with_a_category(env, monkeypatch):
    from src_utils.utils import utils
    db = env[0]
    names = [' סופר', 'ביט', 'חדש', 'לא קיים']
    rows = [(name, 'BankTransactions', i) for i, name in enumerate(names, 1)]
    tagged = []
    monkeypatch.setattr(db, 'get_untagged', lambda: (rows, ['Name', 'TableName', 'ID']), raising=False)
    monkeypatch.setattr(db, 'set_category', lambda table_name, id, category: tagged.append((id, category)),
                        raising=False)
    monkeypatch.setattr(db, 'commit_changes', lambda: None, raising=False)
    monkeypatch.setattr(utils, 'log', lambda *a, **k: None)
    assert [t['category'] for t in utils.tagger_refresh()] == ['מצרכים']
    assert tagged == [(1, 'מצרכים')]


# ── the web tagger ────────────────────────────────────────────────────────

@pytest.mark.parametrize('name, in_dict, rule', [
    ('סופר', True, 'מצרכים'), ('ביט', True, 'No Match'), ('חדש', True, None), ('לא קיים', False, None)])
def test_the_tagger_reads_one_rule(web, name, in_dict, rule):
    assert web('tagger_name_rule', query={'name': name}) == {'ok': True, 'in_dict': in_dict, 'rule': rule}


def test_the_tagger_saves_a_rule(env, web):
    assert web('tagger_save_rule', {'name': 'פז', 'rule': 'No Match'}) == {'ok': True}
    assert env[1]().find_auto_tag_rule('פז') == (True, 'No Match')


def test_tagging_all_by_name_saves_the_rule(env, web, monkeypatch):
    db = env[0]
    monkeypatch.setattr(db, 'get_untagged_recent', lambda limit: [], raising=False)
    assert web('tagger_tag_all_by_name', {'name': 'פז', 'category': 'רכב'}) == {'ok': True, 'tagged': 0}
    assert env[1]().find_auto_tag_rule('פז') == (True, 'רכב')


def test_the_rules_list_leaves_out_null_and_no_match(env, web, monkeypatch):
    monkeypatch.setattr(env[0], 'count_auto_tagged_per_name', lambda: {'דלק': 3}, raising=False)
    assert web('tagger_rules', query={})['rules'] == [
        {'name': 'דלק', 'category': 'רכב', 'count': 3}, {'name': 'סופר', 'category': 'מצרכים', 'count': 0}]


def test_remapping_a_rule_saves_it(env, web, monkeypatch):
    db = env[0]
    monkeypatch.setattr(db, 'get_categories', lambda: ['מצרכים', 'רכב'], raising=False)
    monkeypatch.setattr(db, 'remap_auto_tagged', lambda name, cat: 2, raising=False)
    assert web('tagger_rules_remap', {'name': 'דלק', 'new_category': 'מצרכים'}) == {'ok': True, 'updated': 2}
    assert env[1]().find_auto_tag_rule('דלק') == (True, 'מצרכים')


def test_renaming_a_category_redirects_its_rules(env, web, monkeypatch, tmp_path):
    import WebApp
    db = env[0]
    monkeypatch.setattr(WebApp, 'CATEGORY_ANALYSIS_DIR', str(tmp_path))
    monkeypatch.setattr(db, 'get_categories', lambda: ['מצרכים', 'רכב'], raising=False)
    monkeypatch.setattr(db, 'replace_category', lambda frm, to: {}, raising=False)
    monkeypatch.setattr(db, 'commit_changes', lambda: None, raising=False)
    assert web('tagger_categories_rename', {'old': 'רכב', 'new': 'תחבורה'})['rules_remapped'] == 1
    assert env[1]().find_auto_tag_rule('דלק') == (True, 'תחבורה')
