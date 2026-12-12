"""
Flask web server — replaces terminal menu interaction.

Routes
------
GET  /              serve output.html (or a splash screen when none exists)
POST /api/analysis  start general_analysis in a background thread
GET  /api/logs      SSE stream of log lines produced during analysis
GET  /api/status    return {"running": bool}
GET  /api/stale/<yyyy_mm>   return {"stale": bool}
GET  /api/stale-all         return {yyyy_mm: bool, ...} for all pages
"""

import os
import sys
import threading as _threading

# Ensure source/ siblings (AppManager, database, etc.) are importable whether
# this module is loaded via app.py or directly as a Vercel serverless function.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import queue
import threading
import time as _time
import json as _json
import builtins as _builtins
import urllib.parse

import re as _re
import secrets as _secrets
from datetime import timedelta as _timedelta
from flask import Flask, Response, request, jsonify, send_file, redirect, session
import regen_tracker as _regen_tracker
from db_pool import PoolGate

# ── Paths ─────────────────────────────────────────────────────────────────────
_HERE                  = os.path.dirname(os.path.abspath(__file__))
_PROJECT_DIR           = os.path.dirname(_HERE)

# Ensure CWD is always the project root so all relative paths (Personal Information/,
# ShmuelFamiliy.db, Outputs/, etc.) resolve correctly regardless of where the
# process was started (e.g. Vercel serverless, pytest, local terminal).
os.chdir(_PROJECT_DIR)

# Load .env from project root so DATABASE_URL / ADMIN_PASSWORD are available
# for _pg_conn() and other direct os.environ accesses in this module.
try:
    from dotenv import load_dotenv as _load_dotenv
    _load_dotenv(os.path.join(_PROJECT_DIR, '.env'))
except Exception:
    pass

OUTPUT_HTML            = os.path.join(_HERE, 'html', 'output.html')
ORGANIZER_HTML         = os.path.join(_HERE, 'html', 'Organizer_Table.html')
if os.getenv('VERCEL'):  # Vercel: /var/task is read-only; use /tmp
    GENERAL_ANALYSIS_DIR  = '/tmp/general_analysis'
    CATEGORY_ANALYSIS_DIR = '/tmp/category_analysis'
    RECURRING_HTML        = '/tmp/recurring_charges.html'
    RECURRING_DATA_JSON   = '/tmp/recurring_charges_data.json'
else:
    GENERAL_ANALYSIS_DIR  = os.path.join(_PROJECT_DIR, 'Outputs', 'general_analysis')
    CATEGORY_ANALYSIS_DIR = os.path.join(_PROJECT_DIR, 'Outputs', 'category_analysis')
    RECURRING_HTML        = os.path.join(_PROJECT_DIR, 'Outputs', 'recurring_charges.html')
    RECURRING_DATA_JSON   = os.path.join(_PROJECT_DIR, 'Outputs', 'recurring_charges_data.json')
TAGGER_HTML            = os.path.join(_HERE, 'html', 'Tagger.html')
FILES_HTML             = os.path.join(_HERE, 'html', 'Files.html')

# Months that have already had auto-regeneration triggered this app session.
# A month is added the first time its HTML is missing and we show the regen page.
# Subsequent visits without the file won't trigger another auto-regen — the user
# must click the manual button.  A new deployment resets this set (fresh process).
_session_auto_triggered: set = set()
_monthly_data_cache: dict = {}
_global_data_cache: dict = {}   # keyed by yyyy_mm (most-recent) or 'global'
_accounts_cache: dict = {}      # {'data': {...}} in-memory cache for accounts panel
_housing_cache: dict = {}       # {'ts': float, 'data': dict} in-memory cache for housing panel

# The project dir is read-only on Vercel — writes here silently no-op (see the
# try/except in _compute_accounts below), which used to mean the accounts
# cache file could never advance past whatever snapshot happened to be
# committed to git, permanently masking real account updates that had
# already saved correctly to the database. Redirect to /tmp on Vercel, same
# fix already applied to _AT_PATH / _CATEGORIES_JSON_PATH / _DB_PATH. A cold
# instance with no /tmp copy yet now falls through to a fresh DB read
# instead of silently serving a stale bundled file.
_ACCOUNTS_JSON = '/tmp/accounts_data.json' if os.getenv('VERCEL') \
    else os.path.join(os.path.dirname(__file__), '..', 'Outputs', 'accounts_data.json')


def _load_accounts_disk():
    try:
        if os.path.exists(_ACCOUNTS_JSON):
            with open(_ACCOUNTS_JSON, 'r', encoding='utf-8') as _f:
                return _json.load(_f)
    except Exception:
        pass
    return None


def _accounts_disk_mtime():
    try:
        return os.path.getmtime(_ACCOUNTS_JSON)
    except OSError:
        return 0.0


def _accounts_cached_payload():
    """The in-memory accounts payload, transparently refreshed from disk when
    another process (or an out-of-band write) has produced a newer
    accounts_data.json. Without this, a process that never handled the mutation
    keeps serving its own stale snapshot forever."""
    disk_mtime = _accounts_disk_mtime()
    if disk_mtime and disk_mtime > _accounts_cache.get('mtime', 0.0):
        disk = _load_accounts_disk()
        if disk:
            _accounts_cache['data'] = disk
            _accounts_cache['mtime'] = disk_mtime
    return _accounts_cache.get('data')


def _compute_accounts(progress_callback=None):
    """Run get_global_data, persist accounts portion to disk, return it."""
    from datetime import datetime as _dt_a
    from AppManager import AppManager as _AM_a
    _pc = progress_callback if callable(progress_callback) else None
    gp = _AM_a(skip_parser=True).get_global_data(t=_dt_a.now(), progress_callback=_pc)
    payload = {
        'accounts':      gp.get('accounts', {}),
        'accounts_meta': gp.get('accounts_meta', {}),
    }
    # Also warm global cache so mortgage is available for monthly pages
    _global_data_cache['global'] = {'ts': _time.time(), 'data': gp}
    # Persist to disk
    try:
        os.makedirs(os.path.dirname(_ACCOUNTS_JSON), exist_ok=True)
        with open(_ACCOUNTS_JSON, 'w', encoding='utf-8') as _f:
            _json.dump(payload, _f, ensure_ascii=False)
    except Exception:
        pass
    _accounts_cache['data'] = payload
    _accounts_cache['mtime'] = _accounts_disk_mtime()
    return payload

def _make_slug(type_: str, name: str) -> str:
    """type_ = 'cat' | 'biz'"""
    import re as _re2
    safe = _re2.sub(r'[^\w\u0590-\u05FF]', '_', name).strip('_')
    return f"{type_}_{safe}"


def _build_slug_map(names, type_: str) -> dict:
    """Returns {name: slug}, resolving collisions where two distinct names
    strip down to the same slug (e.g. 'PAYPAL *NETFLIX COM' and
    'PAYPAL  NETFLIX COM' both punctuation-strip to 'PAYPAL__NETFLIX_COM') by
    appending a short stable hash to every name sharing a base slug.

    Without this, the two names would silently share one generated HTML
    file and one manifest/regen_tracker entry \u2014 whichever got generated
    first "wins" the shared slug, and the other business/category's card
    on /categories would show as already generated (same file path) despite
    never having its own analysis actually run, or a regen for one would
    resolve to the other's name via the old first-match reverse lookup.
    The hash (not a sort-order index) keeps each name's slug stable even as
    other names are added/removed, so a previously-generated file for a
    disambiguated name is never orphaned by an unrelated data change."""
    import hashlib
    groups = {}
    for name in names:
        groups.setdefault(_make_slug(type_, name), []).append(name)
    result = {}
    for base, group_names in groups.items():
        if len(set(group_names)) <= 1:
            for n in group_names:
                result[n] = base
        else:
            for n in group_names:
                h = hashlib.md5(n.encode('utf-8')).hexdigest()[:6]
                result[n] = f'{base}_{h}'
    return result

# ── Log capture via stdout tee ────────────────────────────────────────────────
_log_queue: queue.Queue = queue.Queue()
# Per-thread queue: when set, print/log output from that thread goes here instead
# of the global _log_queue so the SSE generator (in the same Vercel invocation)
# can receive it directly — no cross-invocation shared state needed.
_thread_log_queue = threading.local()

# ── Debug broadcast — rolling buffer + multi-subscriber SSE ──────────────────
_DEBUG_BUFFER_MAX = 300
_debug_buffer: list = []
_debug_subscribers: list = []
_debug_lock = threading.Lock()

def _debug_put(line: str):
    """Append line to rolling buffer and push to every live debug subscriber."""
    with _debug_lock:
        _debug_buffer.append(line)
        if len(_debug_buffer) > _DEBUG_BUFFER_MAX:
            del _debug_buffer[:-_DEBUG_BUFFER_MAX]
        for q in list(_debug_subscribers):
            try:
                q.put_nowait(line)
            except Exception:
                pass

def _log_put(msg: str):
    """Route msg to the thread-local queue (streaming endpoint) or global queue (legacy)."""
    local_q = getattr(_thread_log_queue, 'queue', None)
    if local_q is not None:
        local_q.put(msg)
    else:
        _log_queue.put(msg)
    if msg and not msg.startswith('__'):
        _debug_put(msg)

def _log_error(exc, tb_str: str):
    """Put exception + traceback to both the analysis queue and the debug panel."""
    lines = [f'[ERROR] {exc}'] + [l for l in tb_str.splitlines() if l.strip()]
    local_q = getattr(_thread_log_queue, 'queue', None)
    for line in lines:
        if local_q is not None:
            local_q.put(line)
        else:
            _log_queue.put(line)
        _debug_put(line)

class _TeeStream:
    """Forwards every write() to the original stream *and* the SSE log queues."""
    def __init__(self, original):
        self._orig = original

    def write(self, text):
        try:
            self._orig.write(text)
            self._orig.flush()
        except (UnicodeEncodeError, UnicodeDecodeError):
            # Terminal encoding (e.g. cp1252) can't handle Hebrew — write safe fallback
            safe = text.encode(self._orig.encoding, errors='replace').decode(self._orig.encoding)
            self._orig.write(safe)
            self._orig.flush()
        stripped = text.strip()
        if stripped:
            local_q = getattr(_thread_log_queue, 'queue', None)
            if local_q is not None:
                local_q.put(stripped)
            else:
                _log_queue.put(stripped)
            _debug_put(stripped)

    def flush(self):
        self._orig.flush()

    def fileno(self):
        return self._orig.fileno()

    def __getattr__(self, name):
        return getattr(self._orig, name)


# Install tee once on import — capture both stdout and stderr so exceptions appear in debug panel
if not isinstance(sys.stdout, _TeeStream):
    sys.stdout = _TeeStream(sys.stdout)
if not isinstance(sys.stderr, _TeeStream):
    sys.stderr = _TeeStream(sys.stderr)

# ── Dependency tracking ───────────────────────────────────────────────────────
# Each analysis thread activates thread-local tracking; the patched open()
# records every source .html file that is read during generation so we can
# build an accurate per-page dependency manifest without any hardcoded lists.

_dep_tracking = threading.local()   # .active, .source_dir, .touched
_orig_open    = _builtins.open

def _dep_open(file, *args, **kwargs):
    """Replacement for builtins.open that logs .html reads in the active thread."""
    if getattr(_dep_tracking, 'active', False) and isinstance(file, (str, bytes)):
        fp = os.path.normpath(str(file))
        sd = getattr(_dep_tracking, 'source_dir', '')
        if sd and fp.startswith(sd) and fp.endswith('.html') and os.path.exists(fp):
            _dep_tracking.touched[fp] = os.path.getmtime(fp)
    return _orig_open(file, *args, **kwargs)

_builtins.open = _dep_open


def _capture_deps_and_run(fn):
    """Run fn() and return (deps_dict, db_mtime) of files actually used.

    deps_dict maps abs-path → mtime-at-generation for every .py file loaded
    in source/ (via sys.modules scan) and every .html file opened inside
    source/ (via the _dep_open hook above).  The caller saves this as a
    manifest so future staleness checks only watch relevant files.
    """
    source_dir = os.path.normpath(os.path.join(_PROJECT_DIR, 'source'))
    touched: dict[str, float] = {}

    # Activate thread-local HTML tracking
    _dep_tracking.active     = True
    _dep_tracking.source_dir = source_dir
    _dep_tracking.touched    = touched

    try:
        fn()
    finally:
        _dep_tracking.active = False

    # Collect all source .py modules currently loaded.  Using sys.modules
    # instead of sys.settrace avoids a Python 3.10 + numpy/matplotlib
    # incompatibility where settrace causes np.finfo() to raise TypeError.
    for _mod in list(sys.modules.values()):
        try:
            _fp = getattr(_mod, '__file__', None)
            if _fp:
                _fp = os.path.normpath(_fp)
                if _fp.startswith(source_dir) and _fp.endswith('.py'):
                    touched[_fp] = os.path.getmtime(_fp)
        except OSError:
            pass

    db_mtime = 0.0
    for _db in ('ShmuelFamiliy.db', os.path.join('source', 'ShmuelFamiliy.db')):
        _db_path = os.path.join(_PROJECT_DIR, _db)
        if os.path.exists(_db_path):
            db_mtime = max(db_mtime, os.path.getmtime(_db_path))

    return touched, db_mtime


def _save_manifest(html_path: str, deps: dict, db_mtime: float):
    """Write a JSON manifest alongside html_path recording its exact deps."""
    manifest = {'generated_at': _time.time(), 'deps': deps, 'db_mtime': db_mtime}
    try:
        with _orig_open(html_path.replace('.html', '.manifest.json'), 'w', encoding='utf-8') as _f:
            _json.dump(manifest, _f)
    except Exception:
        pass


def _build_recurring_data(db, groups: list, history_alerts: dict = None) -> dict:
    """Build the JSON-serializable data payload (groups/hidden/kpis/trend)
    shared by both the cached-HTML render and the /api/recurring/data endpoint.
    history_alerts, if given, is {'introduced': [...], 'removed': [...],
    'status_changed': [...]} from RecurringCharges.apply_history_tracking() —
    only computed during a real regen, so callers that skip regen (rare
    fallbacks) get an empty default."""
    from datetime import date as _d

    total_monthly = sum(g['current_amount'] for g in groups)

    db.ensure_recurring_tables()
    dismissed_keys = db.get_recurring_dismissed()

    # Re-fetch dismissed groups' display info: since they're excluded from
    # get_recurring_groups(), recompute the full candidate set without the
    # dismissed-filter to list them for the "hidden groups" restore UI.
    from RecurringCharges import (
        fetch_candidate_transactions, cluster_transactions, build_group_from_cluster
    )
    all_transactions = fetch_candidate_transactions(db)
    all_clusters = cluster_transactions(all_transactions)
    hidden_groups = []
    for c in all_clusters:
        if c['norm_key'] not in dismissed_keys:
            continue
        g = build_group_from_cluster(c, today=_d.today())
        if g:
            hidden_groups.append({'group_key': g['group_key'], 'name': g['name']})

    # 12-month trend: total recurring spend per month across all active groups
    trend_totals = {}
    for g in groups:
        for occ in g['occurrences']:
            trend_totals[occ['month']] = trend_totals.get(occ['month'], 0) + occ['amount']
    trend_months = sorted(trend_totals.keys())[-12:]
    trend = [{'month': m, 'total': round(trend_totals[m], 2)} for m in trend_months]

    return {
        'groups': groups,
        'hidden_groups': hidden_groups,
        'kpis': {'total_monthly': round(total_monthly, 2)},
        'trend': trend,
        'history_alerts': history_alerts or {'introduced': [], 'removed': [], 'status_changed': []},
    }


def _recurring_data_json(data: dict) -> str:
    from datetime import date as _d

    def _default(o):
        if isinstance(o, _d):
            return o.isoformat()
        raise TypeError(f'not JSON serializable: {o!r}')

    return _json.dumps(data, default=_default, ensure_ascii=False)


def _render_recurring_html(data_json: str) -> str:
    """Render the RecurringCharges.html template with a given JSON data blob
    (either real computed data, or the literal string 'null' for the initial
    loading state — same page shell either way, never a separate screen)."""
    html_path = os.path.join(_HERE, 'html', 'RecurringCharges.html')
    with open(html_path, encoding='utf-8') as f:
        template = f.read()
    return template.replace('__RC_DATA_JSON__', data_json)


def _render_card_analysis_html(data_json: str) -> str:
    """Render the CardAnalysis.html template with a given JSON data blob
    (the literal string 'null' for the page shell — the page's own JS fetches
    /api/card-analysis/data itself and renders in place, so a slow or
    unavailable DB never blocks the page from rendering)."""
    html_path = os.path.join(_HERE, 'html', 'CardAnalysis.html')
    with open(html_path, encoding='utf-8') as f:
        template = f.read()
    return template.replace('__CARD_ANALYSIS_DATA_JSON__', data_json)


def _is_stale_manifest(html_path: str) -> bool:
    """True if any dependency recorded in the manifest has changed since generation.

    Falls back to the broad _max_source_mtime() check when no manifest exists
    yet (first run before any generation with the new system).
    """
    manifest_path = html_path.replace('.html', '.manifest.json')
    if not os.path.exists(manifest_path):
        return _max_source_mtime() > os.path.getmtime(html_path)
    try:
        with _orig_open(manifest_path, encoding='utf-8') as _f:
            data = _json.load(_f)
    except Exception:
        return True

    eps = 0.05  # 50 ms tolerance for filesystem clock skew
    for fp, rec_mt in data.get('deps', {}).items():
        try:
            if os.path.getmtime(fp) > rec_mt + eps:
                return True
        except OSError:
            pass

    db_rec = data.get('db_mtime', 0.0)
    for _db in ('ShmuelFamiliy.db', os.path.join('source', 'ShmuelFamiliy.db')):
        _db_path = os.path.join(_PROJECT_DIR, _db)
        try:
            if os.path.exists(_db_path) and os.path.getmtime(_db_path) > db_rec + eps:
                return True
        except OSError:
            pass

    return False


# ── Analysis state ────────────────────────────────────────────────────────────
_analysis_running  = False
_analysis_lock     = threading.Lock()
_active_regen_key: str | None = None   # which month key is currently regenerating

# ── Credit-card confirmation prompt (analysis thread ↔ browser) ───────────────
_cc_prompt_event  = threading.Event()
_cc_prompt_choice = False   # True = user approved, False = user skipped / timed out


def _web_cc_confirm(row_bank_dict: dict) -> bool:
    """Called from the analysis thread when a potential CC charge is found.
    Sends a __PROMPT_CC__ SSE message, blocks until the user responds (or 120 s).
    Returns True if the user approves categorising as אשראי, False otherwise.
    """
    global _cc_prompt_choice
    try:
        tx = {k: str(v) for k, v in row_bank_dict.items()}
        _cc_prompt_choice = False
        _cc_prompt_event.clear()
        _log_queue.put('__PROMPT_CC__:' + _json.dumps(tx, ensure_ascii=False))
        _cc_prompt_event.wait(timeout=120)   # default = skip (False) on timeout
    except Exception:
        pass
    return _cc_prompt_choice

# ── Flask app ─────────────────────────────────────────────────────────────────
app = Flask(__name__)
app.config['JSON_AS_ASCII'] = False

# Session signing key — falls back to a process-local random key so sessions
# still work without FLASK_SECRET_KEY set, at the cost of invalidating all
# sessions on restart (acceptable for this single-user app; setting
# FLASK_SECRET_KEY in .env avoids that).
app.secret_key = os.environ.get('FLASK_SECRET_KEY')
if not app.secret_key:
    print("WARNING: FLASK_SECRET_KEY not set — using a random per-process key; "
          "logins won't survive a server restart until it's set in .env.", file=sys.stderr)
    app.secret_key = _secrets.token_hex(32)
app.config['PERMANENT_SESSION_LIFETIME'] = _timedelta(days=7)
# The session cookie: never readable from page scripts, not sent on cross-site sub-requests, and (on Vercel, which
# is always https) only sent over https. Locally the app runs on plain http, where a Secure cookie would not stick.
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = bool(os.getenv('VERCEL'))
if not (os.environ.get('ADMIN_PASSWORD') or os.environ.get('DASHBOARD_PASSWORD')):
    print("WARNING: neither ADMIN_PASSWORD nor DASHBOARD_PASSWORD is set — the built-in default password is in use. "
          "Set ADMIN_PASSWORD in .env and in the Vercel project settings.", file=sys.stderr)

# Paths reachable without a valid session — the landing page itself, the
# password-check endpoint it calls, and cosmetic static assets that carry no
# personal/financial data. Every other route (page or API) requires auth.
_PUBLIC_PATHS = {
    '/', '/favicon.ico', '/favicon.svg',
    '/apple-touch-icon.png', '/apple-touch-icon-precomposed.png',
    '/manifest.json', '/design-system.css', '/palettes.css', '/stagger.css', '/motion.css', '/buttons.css', '/nav.js', '/plant-icons.js',
    '/api/auth/verify', '/api/auth/check', '/api/version',
    '/api/dashboard/plants',   # the wall tablet: no session, checks X-Dashboard-Key itself (routes/plant_routes.py)
}


@app.before_request
def _require_auth():
    """Gate every route behind the landing-page password.

    Previously only the client-side JS on index.html enforced this (via
    localStorage), so navigating straight to e.g. /housing or /api/... bypassed
    the password entirely. This makes the server the source of truth.
    """
    path = request.path
    if path in _PUBLIC_PATHS or path.startswith('/static/'):
        return None
    if session.get('authenticated'):
        return None
    if path.startswith('/api/'):
        return jsonify({'ok': False, 'error': 'unauthorized'}), 401
    # Page request with no valid server session. The landing page's own
    # client-side check (localStorage flag) can disagree with the server —
    # e.g. after a restart regenerates the signing key — which otherwise looks
    # like an unexplained bounce from "/" straight back to "/". Hand the landing
    # page enough context to auto-open the password modal and forward the user
    # to where they were headed once they sign in.
    _dest = request.path
    if request.query_string:
        _dest += '?' + request.query_string.decode('latin-1')
    return redirect('/?auth=required&next=' + urllib.parse.quote(_dest, safe=''))


@app.teardown_request
def _release_db_connection(exc):
    """Return this request's pooled DB connection so the next request
    (handled by a different thread) can reuse it instead of reconnecting."""
    try:
        from database import DataBase
        DataBase.release_thread_connection()
    except Exception:
        pass


# Password guessing is slowed down: after AUTH_MAX_FAILURES wrong passwords from one address within
# AUTH_WINDOW_SECONDS, that address is refused (HTTP 429) for AUTH_LOCK_SECONDS — even with the right password.
# In-process memory: on a serverless host each instance counts on its own, which still stops a simple guessing loop.
AUTH_MAX_FAILURES  = 5
AUTH_WINDOW_SECONDS = 600
AUTH_LOCK_SECONDS  = 300
_auth_failures: dict = {}      # address -> [timestamps of recent failures]
_auth_locked_until: dict = {}  # address -> time the lock ends


def _auth_now():
    """Wall-clock seconds; a function so tests can move time."""
    return _time.time()


def _client_address():
    """The caller's address: the first X-Forwarded-For entry behind Vercel's proxy, else the socket peer."""
    fwd = request.headers.get('X-Forwarded-For', '')
    return (fwd.split(',')[0].strip() if fwd else '') or request.remote_addr or 'unknown'


@app.route('/api/auth/verify', methods=['POST'])
def api_auth_verify():
    """Check password against ADMIN_PASSWORD / DASHBOARD_PASSWORD env var."""
    import hmac
    now, who = _auth_now(), _client_address()
    until = _auth_locked_until.get(who, 0)
    if until > now:
        resp = jsonify({'ok': False, 'error': 'too many attempts — try again later'})
        resp.status_code = 429
        resp.headers['Retry-After'] = str(int(until - now) + 1)
        return resp
    body     = request.get_json(force=True) or {}
    pw       = str(body.get('password', ''))
    expected = os.environ.get('ADMIN_PASSWORD') or os.environ.get('DASHBOARD_PASSWORD', 'ofek')
    ok = hmac.compare_digest(pw, expected)
    if ok:
        _auth_failures.pop(who, None)
        _auth_locked_until.pop(who, None)
        session.permanent = True
        session['authenticated'] = True
    else:
        recent = [t for t in _auth_failures.get(who, []) if now - t < AUTH_WINDOW_SECONDS] + [now]
        _auth_failures[who] = recent
        if len(recent) >= AUTH_MAX_FAILURES:
            _auth_locked_until[who] = now + AUTH_LOCK_SECONDS
            _auth_failures.pop(who, None)
    return jsonify({'ok': ok})


@app.route('/api/auth/logout', methods=['POST'])
def api_auth_logout():
    """Clear the server-side session (client also clears its localStorage flag)."""
    session.clear()
    return jsonify({'ok': True})


@app.route('/api/auth/check')
def api_auth_check():
    """Report whether this browser's session is authenticated server-side.

    The landing page calls this on load to reconcile its localStorage flag with
    the real session — the two drift apart whenever the signing key changes
    (every restart, when FLASK_SECRET_KEY is unset) and a stale localStorage
    flag would otherwise send month links bouncing back to the landing page.
    """
    return jsonify({'authenticated': bool(session.get('authenticated'))})


@app.errorhandler(404)
def not_found(e):
    """Redirect any 404 back to the landing page rather than showing a raw error."""
    if request.path.startswith('/api/'):
        return jsonify({'ok': False, 'error': 'not found'}), 404
    # For page routes, send the user back home
    return redirect('/')


@app.route('/')
def index():
    # Check project-root index.html first (landing page with auth)
    for candidate in [
        os.path.join(_PROJECT_DIR, 'index.html'),
        '/var/task/index.html',
    ]:
        try:
            p = os.path.abspath(candidate)
            if os.path.isfile(p):
                with open(p, encoding='utf-8') as f:
                    # no-store: a browser must never show a stale landing page after an update
                    return f.read(), 200, {'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store'}
        except Exception:
            continue
    # Fallback: redirect to most recent dashboard
    default_path = None
    if os.path.isdir(GENERAL_ANALYSIS_DIR):
        files = sorted(
            f for f in os.listdir(GENERAL_ANALYSIS_DIR)
            if _re.match(r'^\d{4}_\d{2}\.html$', f)
        )
        if files:
            default_path = '/general/' + files[-1].replace('.html', '')
    if default_path is None and os.path.exists(OUTPUT_HTML):
        default_path = '/output'
    if default_path is None:
        return _splash_html()
    return redirect(default_path)


@app.route('/favicon.svg')
def serve_favicon_svg():
    svg_path = os.path.join(_HERE, 'html', 'logo.svg')
    return send_file(svg_path, mimetype='image/svg+xml')


@app.route('/nav.js')
def serve_nav_js():
    """The side-menu links every page renders (source/html/nav.js). Public: the landing page
    loads it before sign-in, and it holds only page names. Never cached, so a menu change
    shows on the next page load."""
    resp = send_file(os.path.join(_HERE, 'html', 'nav.js'), mimetype='text/javascript', max_age=0)
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.route('/favicon.ico')
def serve_favicon_ico():
    ico_path = os.path.join(_PROJECT_DIR, 'bankproject.ico')
    if os.path.isfile(ico_path):
        return send_file(ico_path, mimetype='image/x-icon')
    return serve_favicon_svg()


@app.route('/apple-touch-icon.png')
@app.route('/apple-touch-icon-precomposed.png')
def serve_apple_touch_icon():
    png_path = os.path.join(_HERE, 'html', 'logo.png')
    return send_file(png_path, mimetype='image/png')


@app.route('/manifest.json')
def serve_manifest():
    manifest = {
        'name': 'BankDash',
        'short_name': 'BankDash',
        'start_url': '/',
        'display': 'standalone',
        'background_color': '#f4f6f9',
        'theme_color': '#1e2a4a',
        'icons': [
            {'src': '/favicon.svg', 'sizes': 'any', 'type': 'image/svg+xml'},
            {'src': '/apple-touch-icon.png', 'sizes': '256x256', 'type': 'image/png'},
        ],
    }
    return jsonify(manifest)


@app.route('/plant-icons.js')
def serve_plant_icons_js():
    """The drawn plant icons (source/html/plant-icons.js), used by the plants page and the homepage."""
    resp = send_file(os.path.join(_HERE, 'html', 'plant-icons.js'), mimetype='text/javascript', max_age=0)
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.route('/stagger.css')
def serve_stagger_css():
    """Staggered entrance of menus, lists and grids (source/html/stagger.css); nav.js links it on every page."""
    resp = send_file(os.path.join(_HERE, 'html', 'stagger.css'), mimetype='text/css', max_age=0)
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.after_request
def _revalidate_pages_and_assets(resp):
    """Pages, stylesheets and scripts are re-checked on every load (a 304 when unchanged). Without this a
    browser may keep showing an old copy of a served file for a while after it was edited."""
    if resp.mimetype in ('text/html', 'text/css', 'text/javascript', 'application/javascript') \
            and 'Cache-Control' not in resp.headers:
        resp.headers['Cache-Control'] = 'no-cache'
    # Browser-side hardening: no content-type guessing, no framing by other sites, no referrer sent cross-site.
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    resp.headers.setdefault('Referrer-Policy', 'same-origin')
    return resp


@app.route('/buttons.css')
def serve_buttons_css():
    """The eight button states (source/html/buttons.css); nav.js links it on every page, login.html directly."""
    resp = send_file(os.path.join(_HERE, 'html', 'buttons.css'), mimetype='text/css', max_age=0)
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.route('/motion.css')
def serve_motion_css():
    """Expand/collapse motion (source/html/motion.css); nav.js links it on every page."""
    resp = send_file(os.path.join(_HERE, 'html', 'motion.css'), mimetype='text/css', max_age=0)
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.route('/design-system.css')
def serve_design_system():
    css_path = os.path.join(_HERE, 'html', 'design-system.css')
    return send_file(css_path, mimetype='text/css')


@app.route('/palettes.css')
def serve_palettes():
    """User-selectable colour palettes (applied via <html data-palette>); public so the login page can use them."""
    resp = send_file(os.path.join(_HERE, 'html', 'palettes.css'), mimetype='text/css', max_age=0)
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.route('/outputs/<path:filename>')
def serve_outputs(filename):
    """Serve static files from the Outputs directory (e.g. mortgage PNGs)."""
    filename = _normalize_percent_encoded(filename)
    outputs_dir = os.path.join(_PROJECT_DIR, 'Outputs')
    file_path = os.path.join(outputs_dir, filename)
    if not os.path.abspath(file_path).startswith(os.path.abspath(outputs_dir)):
        return "Forbidden", 403
    if not os.path.isfile(file_path):
        return "Not found", 404
    return send_file(file_path)


@app.route('/general/<yyyy_mm>')
def serve_general(yyyy_mm):
    if not _re.match(r'^\d{4}_\d{2}$', yyyy_mm) or not (1 <= int(yyyy_mm[5:7]) <= 12):
        return "Invalid month format", 400
    template_path = os.path.join(_HERE, 'html', 'Base_template.html')
    try:
        with open(template_path, 'r', encoding='utf-8') as _f:
            _html = _f.read()
        _html = _html.replace('<body>', f'<body data-month="{yyyy_mm}">', 1)
        return Response(_html, mimetype='text/html')
    except Exception:
        return "Template not found", 500


@app.route('/api/general/<yyyy_mm>/data')
def monthly_data_api(yyyy_mm):
    import time as _time
    if not _re.match(r'^\d{4}_\d{2}$', yyyy_mm):
        return jsonify({'error': 'Invalid month format'}), 400
    month_num = int(yyyy_mm[5:7])
    if not (1 <= month_num <= 12):
        return jsonify({'error': 'Invalid month number'}), 400

    monthly_cached = _monthly_data_cache.get(yyyy_mm)
    global_cached  = _global_data_cache.get('global')

    _no_cache = {'Cache-Control': 'no-store'}

    _ACCT_KEYS = {'accounts', 'accounts_meta'}
    if monthly_cached and global_cached:
        payload = dict(monthly_cached['data'])
        payload.update({k: v for k, v in global_cached['data'].items() if k not in _ACCT_KEYS})
        return jsonify(payload), 200, _no_cache

    if not monthly_cached:
        # Cache cold — could be a different Vercel instance that missed the regen worker's write.
        # Try computing on-demand from the DB. If the month has never been generated (no DB rows),
        # AppManager will raise → we return no_data so the client triggers the regen UI.
        try:
            from datetime import datetime as _dt2
            from AppManager import AppManager
            _t = _dt2(int(yyyy_mm[:4]), month_num, 1)
            _am = AppManager(skip_parser=True)
            monthly_payload = _am.monthly_analysis(t=_t)
            _monthly_data_cache[yyyy_mm] = {'ts': _time.time(), 'data': monthly_payload}
            monthly_cached = {'data': monthly_payload}
        except Exception:
            return jsonify({'error': 'no_data', 'status': 'none'}), 404, _no_cache

    # monthly_cached is guaranteed set here.
    # Fill in global data (mortgage only — accounts served via /api/accounts/data).
    if global_cached:
        payload = dict(monthly_cached['data'])
        payload.update({k: v for k, v in global_cached['data'].items() if k not in _ACCT_KEYS})
        return jsonify(payload), 200, _no_cache

    global_payload = {}
    try:
        from datetime import datetime as _dt2
        from AppManager import AppManager
        _t = _dt2(int(yyyy_mm[:4]), month_num, 1)
        global_payload = AppManager(skip_parser=True).get_global_data(t=_t)
        _global_data_cache['global'] = {'ts': _time.time(), 'data': global_payload}
    except Exception:
        pass
    payload = dict(monthly_cached['data'])
    payload.update({k: v for k, v in global_payload.items() if k not in _ACCT_KEYS})
    return jsonify(payload), 200, _no_cache


@app.route('/api/general/<yyyy_mm>/invalidate', methods=['POST'])
def invalidate_monthly_cache(yyyy_mm):
    _monthly_data_cache.pop(yyyy_mm, None)
    _global_data_cache.pop('global', None)
    return jsonify({'ok': True})


@app.route('/api/regen-progress/<yyyy_mm>')
def regen_progress_api(yyyy_mm):
    """Return {pct: int, done: bool} for a currently-regenerating month."""
    if not _re.match(r'^\d{4}_\d{2}$', yyyy_mm):
        return jsonify({'error': 'Invalid month format'}), 400
    p = _regen_tracker.get(yyyy_mm)
    if p is None:
        return jsonify({'pct': None, 'done': False})
    pct = int(p['earned'] / p['total'] * 100) if p['total'] else 100
    return jsonify({'pct': pct, 'done': bool(p['done'])})


@app.route('/monthly')
def monthly_page():
    """Redirect to the most recent monthly analysis page (used by sidebar nav)."""
    latest_key = _get_latest_yyyy_mm()
    if latest_key:
        return redirect(f'/general/{latest_key}')
    return redirect('/')


@app.route('/accounts')
def accounts_page():
    """Redirect to the latest monthly page with ?panel=accounts."""
    latest_key = _get_latest_yyyy_mm()
    if latest_key:
        return redirect(f'/general/{latest_key}?panel=accounts')
    return redirect('/')


@app.route('/housing')
def housing_page():
    """Redirect to the latest monthly page with ?panel=housing."""
    latest_key = _get_latest_yyyy_mm()
    if latest_key:
        return redirect(f'/general/{latest_key}?panel=housing')
    return redirect('/')


@app.route('/timeline')
def general_timeline_page():
    """Redirect to the latest monthly page with ?panel=timeline."""
    latest_key = _get_latest_yyyy_mm()
    if latest_key:
        return redirect(f'/general/{latest_key}?panel=timeline')
    return redirect('/')


@app.route('/search')
def search_page():
    """Serve the transaction search page."""
    search_html = os.path.join(_HERE, 'html', 'Search.html')
    if os.path.exists(search_html):
        return send_file(search_html)
    return "Search page not found", 404


@app.route('/api/restart', methods=['POST'])
def restart_server():
    """Restart the Flask server process."""
    import threading, subprocess
    def _do():
        import time as _t
        _t.sleep(0.35)
        subprocess.Popen([sys.executable] + sys.argv, cwd=os.getcwd())
        os._exit(0)
    threading.Thread(target=_do, daemon=True).start()
    return jsonify({'ok': True})


@app.route('/api/search/transactions')
def search_transactions():
    """Search BankTransactions and CardTransactions with optional filters."""
    q_keyword  = (request.args.get('keyword')  or '').strip()
    q_category = (request.args.get('category') or '').strip()
    q_business = (request.args.get('business') or '').strip()
    q_min      = request.args.get('min',   type=float)
    q_max      = request.args.get('max',   type=float)
    q_exact    = request.args.get('exact', type=float)
    if q_exact is not None:          # exact overrides range — allow 0.01 tolerance
        q_min = q_exact - 0.01
        q_max = q_exact + 0.01
    q_from        = (request.args.get('from')        or '').strip()
    q_to          = (request.args.get('to')          or '').strip()
    q_charge_from = (request.args.get('charge_from') or '').strip()
    q_charge_to   = (request.args.get('charge_to')   or '').strip()
    q_type     = (request.args.get('type')     or 'all').strip()   # 'income' | 'expense' | 'all'
    q_id       = request.args.get('id',  type=int)
    q_split    = (request.args.get('split')    or 'any').strip()  # 'split' | 'nonsplit' | 'any'
    q_source   = (request.args.get('source')   or 'all').strip()  # 'bank' | 'card' | 'all'

    results = []
    conn = None
    try:
        conn = _pg_conn()

        # Pre-fetch split IDs if the filter is active
        split_ids_bank = set()
        split_ids_card = set()
        if q_split != 'any':
            for r in conn.execute(
                "SELECT Original_ID, Original_Table FROM TransactionSplits"
            ).fetchall():
                if r['original_table'] == 'BankTransactions':
                    split_ids_bank.add(r['original_id'])
                else:
                    split_ids_card.add(r['original_id'])

        # ── BankTransactions ──────────────────────────────────────────
        bank_where = []
        bank_params = []

        if q_id is not None:
            bank_where.append("ID = ?")
            bank_params.append(q_id)
        if q_keyword:
            # Each whitespace-separated token must appear SOMEWHERE in Name /
            # Description / Extra_Info (independently, any field, any order) —
            # not just as one contiguous substring of the whole query — so
            # "netflix paypal" still matches "PAYPAL *NETFLIX COM" and a name
            # split across Name/Description still matches on either half.
            for tok in q_keyword.split():
                bank_where.append("(Name ILIKE ? OR Description ILIKE ? OR Extra_Info ILIKE ?)")
                like = f'%{tok}%'
                bank_params += [like, like, like]
        if q_category:
            bank_where.append("Category = ?")
            bank_params.append(q_category)
        if q_business:
            bank_where.append("Name ILIKE ?")
            bank_params.append(f'%{q_business}%')
        if q_from:
            bank_where.append("Date >= ?")
            bank_params.append(q_from)
        if q_to:
            bank_where.append("Date <= ?")
            bank_params.append(q_to)
        if q_charge_from:
            bank_where.append("Value_Date >= ?")
            bank_params.append(q_charge_from)
        if q_charge_to:
            bank_where.append("Value_Date <= ?")
            bank_params.append(q_charge_to)
        if q_type == 'income':
            bank_where.append("Income > 0")
        elif q_type == 'expense':
            bank_where.append("Out > 0")

        bank_sql = "SELECT ID, Date, Name, Category, Income, Out, Description FROM BankTransactions"
        if bank_where:
            bank_sql += " WHERE " + " AND ".join(bank_where)
        bank_sql += " ORDER BY Date DESC LIMIT 2000"

        for row in (conn.execute(bank_sql, bank_params) if q_source != 'card' else []):
            amount = float(row['income'] or 0) - float(row['out'] or 0)
            if q_min is not None and abs(amount) < q_min:
                continue
            if q_max is not None and abs(amount) > q_max:
                continue
            is_split = row['id'] in split_ids_bank
            if q_split == 'split'    and not is_split: continue
            if q_split == 'nonsplit' and     is_split: continue
            results.append({
                'tx_id':       row['id'],
                'date':        str(row['date'])[:10] if row['date'] else '',
                'name':        row['name'] or '',
                'category':    row['category'] or '',
                'amount':      amount,
                'description': row['description'] or '',
                'source':      'bank',
                'card_id':     None,
                'is_split':    is_split,
            })

        # ── CardTransactions ──────────────────────────────────────────
        card_where = []
        card_params = []

        if q_id is not None:
            card_where.append("ID = ?")
            card_params.append(q_id)
        if q_keyword:
            for tok in q_keyword.split():
                card_where.append("(Name ILIKE ? OR Description ILIKE ? OR Extra_Info ILIKE ?)")
                like = f'%{tok}%'
                card_params += [like, like, like]
        if q_category:
            card_where.append("Category = ?")
            card_params.append(q_category)
        if q_business:
            card_where.append("Name ILIKE ?")
            card_params.append(f'%{q_business}%')
        if q_from:
            card_where.append("Executed_Date >= ?")
            card_params.append(q_from)
        if q_to:
            card_where.append("Executed_Date <= ?")
            card_params.append(q_to)
        if q_charge_from:
            card_where.append("Charge_Date >= ?")
            card_params.append(q_charge_from)
        if q_charge_to:
            card_where.append("Charge_Date <= ?")
            card_params.append(q_charge_to)
        if q_type == 'income':
            card_where.append("Transaction_Value < 0")   # negative = refund/credit = income
        elif q_type == 'expense':
            card_where.append("Transaction_Value > 0")   # positive = charge = expense

        card_sql = "SELECT ID, CardID, Executed_Date, Name, Category, Transaction_Value, Value_Currency, Description FROM CardTransactions"
        if card_where:
            card_sql += " WHERE " + " AND ".join(card_where)
        card_sql += " ORDER BY Executed_Date DESC LIMIT 2000"

        for row in (conn.execute(card_sql, card_params) if q_source != 'bank' else []):
            amount = -float(row['transaction_value'] or 0)  # negate: positive charge → negative (expense)
            if q_min is not None and abs(amount) < q_min:
                continue
            if q_max is not None and abs(amount) > q_max:
                continue
            is_split = row['id'] in split_ids_card
            if q_split == 'split'    and not is_split: continue
            if q_split == 'nonsplit' and     is_split: continue
            results.append({
                'tx_id':       row['id'],
                'date':        str(row['executed_date'])[:10] if row['executed_date'] else '',
                'name':        row['name'] or '',
                'category':    row['category'] or '',
                'amount':      amount,
                'description': row['description'] or '',
                'source':      'card',
                'card_id':     row['cardid'],
                'is_split':    is_split,
            })

    except Exception as e:
        return jsonify({'ok': False, 'error': str(e), 'results': []}), 500
    finally:
        if conn:
            try: conn.close()
            except Exception: pass

    # ── Apply splits: hide originals, surface split rows ─────────────────────
    split_conn = None
    try:
        split_conn = _pg_conn()
        split_rows_db = split_conn.execute(
            'SELECT ID, Original_Table, Original_ID, Amount, Description, Category FROM TransactionSplits'
        ).fetchall()
    except Exception:
        split_rows_db = []
    finally:
        if split_conn:
            try: split_conn.close()
            except Exception: pass

    if split_rows_db:
        split_orig_keys = set((r['original_table'], r['original_id']) for r in split_rows_db)
        # Remove split originals from results
        results = [r for r in results
                   if not (('bank' if r['source'] == 'bank' else 'card') == 'bank'
                           and ('BankTransactions', r['tx_id']) in split_orig_keys)
                   and not (r['source'] == 'card'
                            and ('CardTransactions', r['tx_id']) in split_orig_keys)]
        # Add split rows (using original row metadata)
        orig_meta_cache = {}
        for split_r in split_rows_db:
            orig_table = split_r['original_table']
            orig_id    = split_r['original_id']
            key        = (orig_table, orig_id)
            if key not in orig_meta_cache:
                c2 = None
                try:
                    c2 = _pg_conn()
                    if orig_table == 'BankTransactions':
                        meta = c2.execute(
                            'SELECT Name, Date FROM BankTransactions WHERE ID=%s', (orig_id,)
                        ).fetchone()
                        orig_meta_cache[key] = {
                            'name': meta['name'] if meta else '', 'source': 'bank',
                            'date': str(meta['date'])[:10] if meta and meta['date'] else '', 'card_id': None,
                        }
                    else:
                        meta = c2.execute(
                            'SELECT Name, Executed_Date, CardID FROM CardTransactions WHERE ID=%s', (orig_id,)
                        ).fetchone()
                        orig_meta_cache[key] = {
                            'name': meta['name'] if meta else '', 'source': 'card',
                            'date': str(meta['executed_date'])[:10] if meta and meta['executed_date'] else '',
                            'card_id': meta['cardid'] if meta else None,
                        }
                except Exception:
                    orig_meta_cache[key] = {'name': '', 'source': 'bank', 'date': '', 'card_id': None}
                finally:
                    if c2:
                        try: c2.close()
                        except Exception: pass

            meta = orig_meta_cache[key]
            # Apply all filters to split rows (date, keyword, category, type, amount)
            amount = float(split_r['amount'])
            if q_from and meta['date'] and meta['date'] < q_from: continue
            if q_to   and meta['date'] and meta['date'] > q_to:   continue
            if q_type == 'income' and amount <= 0: continue
            if q_type == 'expense' and amount >= 0: continue
            if q_min is not None and abs(amount) < q_min: continue
            if q_max is not None and abs(amount) > q_max: continue
            if q_keyword:
                hay = (meta['name'] + ' ' + (split_r['description'] or '')).lower()
                if q_keyword.lower() not in hay: continue
            if q_category and split_r['category'] != q_category: continue
            results.append({
                'tx_id':       split_r['id'],
                'date':        meta['date'],
                'name':        meta['name'],
                'category':    split_r['category'],
                'amount':      amount,
                'description': split_r['description'] or '',
                'source':      meta['source'],
                'card_id':     meta['card_id'],
                'is_split':    True,
                'split_id':    split_r['id'],
                'orig_id':     orig_id,
                'orig_table':  orig_table,
            })

    # Flag transactions already linked to a bill entry — the bills-page transaction
    # pickers use this to mark them "Matched" and block re-selecting them, so the
    # same real transaction can't end up linked to two different bill entries.
    try:
        bill_conn = _pg_conn()
        try:
            linked_rows = bill_conn.execute(
                "SELECT Transaction_Table, Transaction_ID FROM BillEntries WHERE Transaction_ID IS NOT NULL"
                " UNION ALL "
                "SELECT Secondary_Transaction_Table, Secondary_Transaction_ID FROM BillEntries"
                " WHERE Secondary_Transaction_ID IS NOT NULL"
            ).fetchall()
        finally:
            bill_conn.close()
        linked_bank_ids = {r[1] for r in linked_rows if r[0] == 'BankTransactions'}
        linked_card_ids = {r[1] for r in linked_rows if r[0] == 'CardTransactions'}
        for r in results:
            r['bill_matched'] = (r['tx_id'] in linked_bank_ids if r['source'] == 'bank'
                                  else r['tx_id'] in linked_card_ids)
    except Exception:
        for r in results:
            r['bill_matched'] = False

    # Sort combined results by date desc
    results.sort(key=lambda x: x['date'] or '', reverse=True)
    return jsonify({'ok': True, 'results': results[:500]})


@app.route('/api/search/categories')
def search_categories():
    """Return distinct category names for the search filter dropdown."""
    conn = None
    try:
        conn = _pg_conn()
        cats = set()
        for row in conn.execute("SELECT DISTINCT Category FROM BankTransactions WHERE Category IS NOT NULL AND Category != ''"):
            cats.add(row[0])
        for row in conn.execute("SELECT DISTINCT Category FROM CardTransactions WHERE Category IS NOT NULL AND Category != ''"):
            cats.add(row[0])
        return jsonify({'categories': sorted(cats)})
    except Exception as e:
        return jsonify({'categories': [], 'error': str(e)})
    finally:
        if conn:
            try: conn.close()
            except Exception: pass


@app.route('/api/general/list')
def general_list():
    from datetime import datetime as _dt
    import page_status as _ps
    result = []
    # Build list from DB (always authoritative)
    try:
        if os.getenv('DATABASE_URL'):
            conn = _pg_conn()
            try:
                rows = conn.execute(
                    "SELECT DISTINCT LEFT(CAST(Date AS TEXT), 7) as ym"
                    " FROM BankTransactions WHERE Date IS NOT NULL ORDER BY ym"
                ).fetchall()
            finally:
                conn.close()
        else:
            from database import DataBase
            rows = DataBase().cursor.execute(
                "SELECT DISTINCT substr(Date, 1, 7) as ym"
                " FROM BankTransactions WHERE Date IS NOT NULL ORDER BY ym"
            ).fetchall()
        for row in rows:
            ym = str(row[0])  # e.g. '2026-05'
            if len(ym) == 7 and ym[4] == '-':
                year, month = int(ym[:4]), int(ym[5:])
                key = f'{year:04d}_{month:02d}'
                result.append({
                    'key':    key,
                    'year':   year,
                    'month':  month,
                    'status': _ps.get_status(key),
                })
    except Exception:
        pass
    # Fallback to HTML files on disk if DB query fails
    if not result and os.path.isdir(GENERAL_ANALYSIS_DIR):
        for fname in sorted(os.listdir(GENERAL_ANALYSIS_DIR)):
            m = _re.match(r'^(\d{4})_(\d{2})\.html$', fname)
            if m:
                year  = int(m.group(1))
                month = int(m.group(2))
                key   = f'{year:04d}_{month:02d}'
                result.append({
                    'key':    key,
                    'year':   year,
                    'month':  month,
                    'status': _ps.get_status(key),
                })
    return jsonify(result)


@app.route('/categories')
def categories_page():
    """HTML page listing all categories and businesses with generated status."""
    from database import DataBase
    cats = DataBase().get_all_category_names() or []
    bizs = DataBase().get_all_business_names() or []

    def _item_html(name, type_, slug):
        from urllib.parse import quote as _quote
        from html import escape as _esc
        fpath = os.path.join(CATEGORY_ANALYSIS_DIR, f'{slug}.html')
        has   = os.path.exists(fpath)
        dot   = f'<span style="width:8px;height:8px;border-radius:50%;background:{"#1e9d8b" if has else "#ccc"};display:inline-block;margin-left:8px;flex-shrink:0"></span>'
        label = 'קטגוריה' if type_ == 'category' else 'עסק'
        badge_color = '#1e9d8b' if type_ == 'category' else '#9b59b6'
        # Include original name as query-param so serve_category can pass it to
        # the auto-trigger without losing special chars like " and /
        name_qs = _quote(name, safe='')
        name_attr = _esc(name, quote=True)
        # data-has drives handleCatClick: generated items navigate straight through
        # (href stays as a working fallback for no-JS / middle-click-new-tab); items
        # that still need generating are intercepted and run inline via a popup on
        # this page instead of redirecting to a separate loading page.
        return (
            f'<a href="/category/{slug}?name={name_qs}" class="cat-item" data-name="{name_attr}"'
            f' data-slug="{slug}" data-type="{type_}" data-has="{1 if has else 0}"'
            f' onclick="return handleCatClick(event, this)"'
            f' style="display:flex;align-items:center;padding:12px 16px;'
            f'background:#fff;border-radius:10px;box-shadow:0 2px 8px rgba(0,0,0,.06);'
            f'text-decoration:none;color:#1e2a4a;transition:box-shadow .18s,transform .18s;'
            f'gap:10px" onmouseover="this.style.transform=\'translateY(-2px)\';this.style.boxShadow=\'0 6px 18px rgba(0,0,0,.10)\'"'
            f' onmouseout="this.style.transform=\'\';this.style.boxShadow=\'0 2px 8px rgba(0,0,0,.06)\'">'
            f'{dot}'
            f'<span style="flex:1;font-weight:600;font-size:.9em">{name}</span>'
            f'<span class="cat-item-badge" style="font-size:.7em;font-weight:700;color:#fff;background:{badge_color};'
            f'padding:2px 8px;border-radius:10px">{label}</span>'
            f'</a>'
        )

    items_html = ''
    cat_slugs = _build_slug_map(cats, 'cat')
    biz_slugs = _build_slug_map(bizs, 'biz')
    for c in sorted(cats):
        items_html += _item_html(c, 'category', cat_slugs[c])
    for b in sorted(bizs):
        items_html += _item_html(b, 'business', biz_slugs[b])
    total = len(cats) + len(bizs)

    return f'''<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1.0"/>
<title>ניתוח קטגוריות</title>
{_log_float_style()}
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:'Segoe UI',Arial,sans-serif;background:#f4f6f9;color:#1e2a4a;direction:rtl;display:flex;min-height:100vh}}
.ham-btn{{position:fixed;top:18px;right:18px;width:42px;height:42px;background:#fff;border:1.5px solid #eef0f6;border-radius:10px;display:flex;align-items:center;justify-content:center;cursor:pointer;z-index:400;box-shadow:0 2px 10px rgba(0,0,0,.06);color:#1e2a4a;transition:background .15s,color .15s,border-color .15s}}
.ham-btn:hover{{background:#1e9d8b;border-color:#1e9d8b;color:#fff}}
.ham-btn.open{{opacity:0;pointer-events:none}}
.nav-overlay{{position:fixed;inset:0;background:rgba(15,22,45,.26);z-index:390;opacity:0;pointer-events:none;transition:opacity .22s ease}}
.nav-overlay.open{{opacity:1;pointer-events:all}}
.sidebar{{position:fixed;top:0;right:0;height:100vh;width:230px;background:#fff;z-index:395;transform:translate3d(100%,0,0);transition:transform .22s cubic-bezier(.4,0,.2,1);will-change:transform;box-shadow:-4px 0 24px rgba(0,0,0,.09);display:flex;flex-direction:column}}
.sidebar.open{{transform:translate3d(0,0,0)}}
.sidebar-header{{display:flex;align-items:center;padding:20px 20px 16px;border-bottom:1px solid #eef0f6;flex-shrink:0}}
.sidebar-app-name{{display:flex;align-items:center;gap:10px;text-decoration:none;font-size:.95em;font-weight:700;color:#1e2a4a}}
.sidebar-close-btn{{margin-right:auto;background:none;border:none;cursor:pointer;font-size:1.1em;color:#555;line-height:1;padding:4px 6px;border-radius:6px;transition:background .12s,color .12s}}
.sidebar-close-btn:hover{{background:#e8f7f5;color:#1e9d8b}}
.sidebar-scroll{{flex:1;overflow-y:auto;overflow-x:hidden;padding:8px 0 16px}}
.nav-item{{display:flex;align-items:center;padding:10px 20px;text-decoration:none;color:#555;font-size:.875em;font-weight:500;transition:background .1s,color .1s;cursor:pointer;border:none;background:none;width:100%;text-align:right;position:relative;letter-spacing:.1px}}
.nav-item::before{{content:'';position:absolute;right:0;top:22%;height:56%;width:3px;border-radius:3px 0 0 3px;background:transparent;transition:background .1s}}
.nav-item:hover{{background:#e8f7f5;color:#1e9d8b}}
.nav-item:hover::before{{background:#1e9d8b}}
.nav-item.active{{color:#b8c0d0;cursor:default;pointer-events:none}}
.nav-sep{{height:1px;background:#eef0f6;margin:8px 16px}}
.main{{margin-right:0;flex:1;padding:32px 32px 60px}}
.page-header{{margin-bottom:24px;padding-right:62px}}
.page-header h1{{font-size:1.7em;font-weight:700}}
.section-title{{font-size:.75em;font-weight:700;color:#888;text-transform:uppercase;
  letter-spacing:.6px;margin:20px 0 10px 0;padding-right:4px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:10px}}
.search-wrap{{margin-bottom:18px;display:flex;align-items:center;gap:12px}}
.cat-search{{flex:1;padding:9px 16px;border:1.5px solid #eef0f6;border-radius:10px;
  font-size:.88em;color:#1e2a4a;background:#fff;outline:none;direction:rtl;
  transition:border-color .18s,box-shadow .18s}}
.cat-search:focus{{border-color:#1e9d8b;box-shadow:0 0 0 3px rgba(30,157,139,.12)}}
.search-count{{font-size:.78em;color:#888;white-space:nowrap;flex-shrink:0}}
.no-results{{text-align:center;padding:40px;color:#aaa;font-size:.9em;display:none}}
.cat-item.generating{{opacity:1;pointer-events:none}}
.cat-item-progress{{display:flex;align-items:center;gap:7px;flex:1;min-width:0}}
.cip-spinner{{width:12px;height:12px;background:linear-gradient(135deg,#3fd3bd,#1e9d8b 55%,#157a6c);
  border-radius:17%;flex-shrink:0;animation:sq-turn 3.6s infinite}}
@keyframes sq-turn{{0%,9.72%{{transform:rotate(0);border-radius:17%;animation-timing-function:ease-in-out}}17.36%{{transform:rotate(45deg);border-radius:50%}}25%,34.72%{{transform:rotate(90deg);border-radius:17%;animation-timing-function:ease-in-out}}42.36%{{transform:rotate(135deg);border-radius:50%}}50%,59.72%{{transform:rotate(180deg);border-radius:17%;animation-timing-function:ease-in-out}}67.36%{{transform:rotate(225deg);border-radius:50%}}75%,84.72%{{transform:rotate(270deg);border-radius:17%;animation-timing-function:ease-in-out}}92.36%{{transform:rotate(315deg);border-radius:50%}}100%{{transform:rotate(360deg);border-radius:17%}}}}
.cip-bar-track{{flex:1;height:6px;background:#eef0f6;border-radius:3px;overflow:hidden;min-width:0}}
.cip-bar-fill{{height:100%;width:0%;background:#1e9d8b;border-radius:3px;transition:width .3s ease}}
.cip-pct{{font-size:.72em;font-weight:700;color:#1e9d8b;min-width:2.8em;text-align:left;flex-shrink:0}}
</style>
</head>
<body>
<button class="ham-btn" id="ham-btn" onclick="toggleNav()" aria-label="תפריט">
  <svg width="18" height="14" viewBox="0 0 18 14" fill="none">
    <rect width="18" height="2" rx="1" fill="currentColor"/>
    <rect y="6" width="18" height="2" rx="1" fill="currentColor"/>
    <rect y="12" width="18" height="2" rx="1" fill="currentColor"/>
  </svg>
</button>
<div class="nav-overlay" id="nav-overlay" onclick="toggleNav()"></div>
<nav class="sidebar" id="sidebar">
  <div class="sidebar-header">
    <a class="sidebar-app-name" href="/" title="דף הבית">Menu</a>
    <button class="sidebar-close-btn" onclick="closeNav()" aria-label="סגור תפריט">✕</button>
  </div>
  <div class="sidebar-scroll" data-nav="categories"></div>
  <div class="sidebar-footer" style="padding:12px 16px;border-top:1px solid #eef0f6;flex-shrink:0">
    <div id="app-version-badge-1" style="text-align:center;font-size:.7em;color:#b0bec5;margin-bottom:8px;letter-spacing:.03em;">v—</div>
    <button onclick="restartServer(this)" style="width:100%;padding:8px 12px;border:1.5px dashed #eef0f6;border-radius:8px;background:none;color:#888;font-size:.78em;font-weight:600;cursor:pointer;font-family:inherit;display:flex;align-items:center;gap:7px;justify-content:center;transition:background .15s,color .15s,border-color .15s" onmouseover="this.style.background='#fff3f3';this.style.color='#e53935';this.style.borderColor='#e53935'" onmouseout="this.style.background='none';this.style.color='#888';this.style.borderColor='#eef0f6'">
      <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 .49-4.5"/></svg>
      הפעל שרת מחדש
    </button>
  </div>
</nav>
<script src="/nav.js"></script>
<div class="main">
  <div class="page-header"><h1>ניתוח קטגוריות ועסקים</h1></div>
  <div class="search-wrap">
    <input class="cat-search" id="cat-search" type="text" placeholder="חיפוש קטגוריה או עסק..." oninput="filterCats(this.value)">
    <span class="search-count" id="search-count">{total} פריטים</span>
  </div>
  <div class="grid" id="cat-grid">{items_html}</div>
  <div class="no-results" id="no-results">לא נמצאו תוצאות תואמות</div>
</div>
{_log_float_html()}
<script>
{_log_float_js()}
// Intercept clicks on not-yet-generated items: run the analysis inline
// instead of navigating away to a separate loading page. Progress is
// surfaced through the app's single main logger window (the same
// debug-fab/debug-panel + /api/debug-logs stream every other page uses —
// print() output from the analysis is already tee'd there automatically),
// not a bespoke popup. Already-generated items fall through to the normal
// <a href> navigation.
function openDebugPanel() {{
  var panel = document.getElementById('debug-panel');
  if (panel && !panel.classList.contains('open')) toggleDebugPanel();
}}
function _dbgLine(text, cls) {{
  var feed = document.getElementById('debug-feed');
  if (!feed) return;
  var el = document.createElement('div');
  el.className = 'debug-line' + (cls ? ' ' + cls : '');
  el.textContent = text;
  feed.appendChild(el);
  feed.scrollTop = feed.scrollHeight;
}}
function _catProgressShow(el) {{
  var badge = el.querySelector('.cat-item-badge');
  if (badge) badge.style.display = 'none';
  var prog = document.createElement('div');
  prog.className = 'cat-item-progress';
  prog.innerHTML = '<span class="cip-spinner"></span><div class="cip-bar-track"><div class="cip-bar-fill"></div></div><span class="cip-pct">0%</span>';
  el.appendChild(prog);
}}
function _catProgressSet(el, pct) {{
  var fill = el.querySelector('.cip-bar-fill');
  var pctEl = el.querySelector('.cip-pct');
  if (fill) fill.style.width = pct + '%';
  if (pctEl) pctEl.textContent = pct + '%';
}}
function _catProgressHide(el) {{
  var prog = el.querySelector('.cat-item-progress');
  if (prog) prog.remove();
  var badge = el.querySelector('.cat-item-badge');
  if (badge) badge.style.display = '';
}}
var _catStreamSlug = null;
function handleCatClick(event, el) {{
  if (el.dataset.has === '1') return true;
  event.preventDefault();
  if (_catStreamSlug) return false;  // a regen is already running client-side
  var slug = el.dataset.slug, type = el.dataset.type, name = el.dataset.name;
  _catStreamSlug = slug;
  el.classList.add('generating');
  _catProgressShow(el);
  openDebugPanel();
  _dbgLine('▸ מריץ ניתוח: ' + name + '…');
  var qs = '?slug=' + encodeURIComponent(slug) + '&type=' + encodeURIComponent(type) + '&name=' + encodeURIComponent(name);
  var es = new EventSource('/api/category/stream' + qs);
  function _stop() {{
    clearTimeout(tid); es.close(); _catStreamSlug = null;
    el.classList.remove('generating'); _catProgressHide(el);
  }}
  var tid = setTimeout(function() {{
    if (es.readyState !== EventSource.CLOSED) {{
      _stop();
      _dbgLine('✗ תם הזמן — נסה שוב', 'err');
    }}
  }}, 300000);
  es.onmessage = function(e) {{
    if (!e.data || e.data === '__CONNECTED__') return;
    if (e.data.indexOf('__PROGRESS__:') === 0) {{
      var pct = parseInt(e.data.slice('__PROGRESS__:'.length), 10);
      if (!isNaN(pct)) _catProgressSet(el, pct);
      return;
    }}
    if (e.data.indexOf('__DONE__') === 0) {{
      _catProgressSet(el, 100);
      _stop();
      _dbgLine('✓ הניתוח הסתיים — טוען…', 'ok');
      setTimeout(function() {{ location.href = '/category/' + slug; }}, 400);
      return;
    }}
    if (e.data.indexOf('__ERROR__') === 0) {{
      _stop();
      var msg = e.data === '__ERROR__:busy' ? 'ניתוח אחר כבר רץ — נסה שוב בעוד רגע'
        : e.data.length > '__ERROR__:'.length ? e.data.slice('__ERROR__:'.length)
        : 'שגיאה בניתוח — פרטים למעלה';
      _dbgLine('✗ ' + msg, 'err');
      return;
    }}
    // regular progress lines already arrive via /api/debug-logs (same tee as
    // every other page) — no need to duplicate them here.
  }};
  es.onerror = function() {{
    _stop();
    _dbgLine('✗ החיבור נותק', 'err');
  }};
  return false;
}}
function restartServer(btn){{btn.disabled=true;btn.innerHTML='<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 .49-4.5"/></svg> מפעיל מחדש…';fetch('/api/restart',{{method:'POST'}}).catch(function(){{}}).finally(function(){{var t=setInterval(function(){{fetch('/').then(function(r){{if(r.ok){{clearInterval(t);location.reload();}}}}).catch(function(){{}});}},800);}});}}
function openNav(){{var s=document.getElementById('sidebar'),o=document.getElementById('nav-overlay'),b=document.getElementById('ham-btn');s.classList.add('open');o.classList.add('open');b.classList.add('open');}}
function closeNav(){{var s=document.getElementById('sidebar'),o=document.getElementById('nav-overlay'),b=document.getElementById('ham-btn');s.classList.remove('open');o.classList.remove('open');b.classList.remove('open');}}
function toggleNav(){{document.getElementById('sidebar').classList.contains('open')?closeNav():openNav();}}
document.addEventListener('keydown',function(e){{if(e.key==='Escape')closeNav();}});
fetch('/api/version').then(function(r){{return r.json();}}).then(function(d){{var b=document.getElementById('app-version-badge-1');if(b&&d.version)b.textContent='v'+d.version;}}).catch(function(){{}});
function filterCats(q) {{
  q = q.trim().toLowerCase();
  var items = document.querySelectorAll('.cat-item');
  var visible = 0;
  items.forEach(function(el) {{
    var name = (el.dataset.name || '').toLowerCase();
    var match = !q || name.indexOf(q) !== -1;
    el.style.display = match ? '' : 'none';
    if (match) visible++;
  }});
  document.getElementById('search-count').textContent = visible + ' פריטים';
  document.getElementById('no-results').style.display = (visible === 0 && q) ? '' : 'none';
}}
</script>
</body>
</html>'''


@app.route('/category/<path:slug>')
def serve_category(slug):
    # <path:slug> arrives still percent-encoded on Vercel (path params, unlike
    # query-string args, aren't decoded there) — undecoded, a Hebrew slug like
    # 'cat_ביטוחים' shows up as the literal 'cat_%D7%91%D7%99...', which then
    # misses the cache-file lookup below and falls through to auto-regen with
    # this garbled text used as the fallback name, corrupting the whole page.
    slug = _normalize_percent_encoded(slug)
    html_path = os.path.join(CATEGORY_ANALYSIS_DIR, f'{slug}.html')
    if os.path.exists(html_path):
        return send_file(html_path)
    # Auto-trigger generation — pass original name (from query param) so special
    # chars (חו"ל, השקעה/חיסכון) are preserved in the analysis request
    name = _normalize_percent_encoded(request.args.get('name', ''))
    return _not_generated_category_html(slug, name=name)


@app.route('/api/category/list')
def category_list():
    from database import DataBase
    from datetime import datetime as _dt
    cats = DataBase().get_all_category_names() or []
    bizs = DataBase().get_all_business_names() or []
    cat_slugs = _build_slug_map(cats, 'cat')
    biz_slugs = _build_slug_map(bizs, 'biz')
    result = []
    for name in sorted(cats):
        slug  = cat_slugs[name]
        fpath = os.path.join(CATEGORY_ANALYSIS_DIR, f'{slug}.html')
        has   = os.path.exists(fpath)
        result.append({
            'slug': slug, 'name': name, 'type': 'category', 'hasFile': has,
            'generated': _dt.fromtimestamp(os.path.getmtime(fpath)).strftime('%d/%m/%Y %H:%M') if has else None
        })
    for name in sorted(bizs):
        slug  = biz_slugs[name]
        fpath = os.path.join(CATEGORY_ANALYSIS_DIR, f'{slug}.html')
        has   = os.path.exists(fpath)
        result.append({
            'slug': slug, 'name': name, 'type': 'business', 'hasFile': has,
            'generated': _dt.fromtimestamp(os.path.getmtime(fpath)).strftime('%d/%m/%Y %H:%M') if has else None
        })
    return jsonify(result)


@app.route('/api/category/run', methods=['POST'])
def run_category():
    global _analysis_running

    with _analysis_lock:
        if _analysis_running:
            return jsonify({'status': 'busy', 'message': 'ניתוח כבר רץ'}), 409
        _analysis_running = True

    while not _log_queue.empty():
        try: _log_queue.get_nowait()
        except queue.Empty: break

    body = request.get_json() or {}
    slug = body.get('slug', '')
    type_ = body.get('type', 'category')  # 'category' | 'business'

    # Derive name: the client always sends the exact name it clicked (from that
    # item's own data-name attribute), so it's authoritative — trust it first.
    # Only when it's missing do we fall back to reversing the slug, using the
    # same collision-aware map categories_page built the slug from in the
    # first place (a plain first-match search would resolve two names that
    # share a slug — e.g. "PAYPAL *NETFLIX COM" vs "PAYPAL  NETFLIX COM" — to
    # whichever happened to come first, silently running analysis for the
    # wrong business).
    prefix_type = 'cat' if type_ == 'category' else 'biz'
    prefix = f'{prefix_type}_'
    client_name = _normalize_percent_encoded((body.get('name') or '').strip())
    name = client_name
    if not name:
        try:
            from database import DataBase as _DB
            all_names = (_DB().get_all_category_names() if type_ == 'category'
                         else _DB().get_all_business_names()) or []
            inverse = {v: k for k, v in _build_slug_map(all_names, prefix_type).items()}
            name = inverse.get(slug) or (slug[len(prefix):].replace('_', ' ') if slug.startswith(prefix) else slug)
        except Exception:
            name = slug[len(prefix):].replace('_', ' ') if slug.startswith(prefix) else slug

    def _worker():
        global _analysis_running
        try:
            from AppManager import AppManager

            def _do():
                if type_ == 'category':
                    AppManager(skip_parser=True).category_analysis(category=name)
                else:
                    AppManager(skip_parser=True).category_analysis(business=name)

            deps, db_mtime = _capture_deps_and_run(_do)

            html_path = os.path.join(CATEGORY_ANALYSIS_DIR, f'{slug}.html')
            if os.path.exists(html_path):
                _save_manifest(html_path, deps, db_mtime)

            _log_queue.put(f'__DONE__:{slug}')
        except Exception as exc:
            import traceback
            _log_error(exc, traceback.format_exc())
            _log_queue.put('__ERROR__')
        finally:
            with _analysis_lock:
                _analysis_running = False

    threading.Thread(target=_worker, daemon=True, name='cat-analysis-worker').start()
    return jsonify({'status': 'started'})


@app.route('/api/category/stream')
def run_category_stream():
    """SSE endpoint: runs category analysis inline so thread + stream share the same invocation."""
    global _analysis_running
    slug        = request.args.get('slug', '')
    type_val    = request.args.get('type', 'category')
    client_name = _normalize_percent_encoded((request.args.get('name') or '').strip())

    with _analysis_lock:
        if _analysis_running:
            def _busy():
                yield 'data: __ERROR__:busy\n\n'
            return Response(_busy(), mimetype='text/event-stream',
                            headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
        _analysis_running = True

    # See run_category()'s comment: client_name is authoritative (it's the
    # exact name that item's card was rendered with); the slug-reversal is
    # only a fallback for a request with no name, and must use the same
    # collision-aware map the slug was built from, or two names sharing a
    # base slug resolve to whichever comes first — silently running the
    # wrong business's analysis.
    prefix_type = 'cat' if type_val == 'category' else 'biz'
    prefix = f'{prefix_type}_'
    name = client_name
    if not name:
        try:
            from database import DataBase as _DB
            all_names = (_DB().get_all_category_names() if type_val == 'category'
                         else _DB().get_all_business_names()) or []
            inverse = {v: k for k, v in _build_slug_map(all_names, prefix_type).items()}
            name = inverse.get(slug) or (slug[len(prefix):].replace('_', ' ') if slug.startswith(prefix) else slug)
        except Exception:
            name = slug[len(prefix):].replace('_', ' ') if slug.startswith(prefix) else slug

    local_q: queue.Queue = queue.Queue()
    _regen_tracker.init(slug)
    _regen_tracker.set_callback(slug, lambda pct: local_q.put(f'__PROGRESS__:{pct}'))

    def _worker():
        global _analysis_running
        _thread_log_queue.queue = local_q
        try:
            from AppManager import AppManager
            def _do():
                if type_val == 'category':
                    AppManager(skip_parser=True).category_analysis(category=name, page_id=slug)
                else:
                    AppManager(skip_parser=True).category_analysis(business=name, page_id=slug)
            deps, db_mtime = _capture_deps_and_run(_do)
            html_path = os.path.join(CATEGORY_ANALYSIS_DIR, f'{slug}.html')
            if os.path.exists(html_path):
                _save_manifest(html_path, deps, db_mtime)
            _regen_tracker.done(slug)
            local_q.put(f'__DONE__:{slug}')
        except Exception as exc:
            import traceback
            _log_error(exc, traceback.format_exc())
            # Carry the exception summary on the message itself so the client can
            # show something useful immediately, instead of relying on the
            # separate /api/debug-logs stream (a different SSE connection) to have
            # already delivered the full traceback by the time this arrives.
            local_q.put(f'__ERROR__:{type(exc).__name__}: {str(exc)[:200]}')
        finally:
            with _analysis_lock:
                _analysis_running = False
            _regen_tracker.clear_callback(slug)

    threading.Thread(target=_worker, daemon=True, name='cat-stream-worker').start()

    def _generate():
        yield 'data: __CONNECTED__\n\n'
        while True:
            try:
                msg = local_q.get(timeout=25)
            except queue.Empty:
                yield 'data: \n\n'
                continue
            safe = msg.replace('\r\n', '↵').replace('\n', '↵').replace('\r', '↵')
            yield f'data: {safe}\n\n'
            if msg.startswith('__DONE__') or msg.startswith('__ERROR__'):
                break

    return Response(
        _generate(),
        mimetype='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )



def _log_float_style() -> str:
    return """<style>
    *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: 'Segoe UI', Arial, sans-serif; background: #f0faf5;
           min-height: 100vh; display: flex; align-items: center;
           justify-content: center; padding: 16px; }
    .box { background: #fff; border-radius: 20px; padding: 28px 22px 22px;
           text-align: center; box-shadow: 0 4px 28px rgba(52,184,136,.13);
           max-width: 460px; width: 100%; }
    h2   { color: #1e2a4a; margin-bottom: 6px; font-size: 1.15em; font-weight:700; }
    p    { color: #6b8c7a; font-size: .84em; margin-bottom: 20px; }
    .badge { display:inline-block; background:#d8f3dc; color:#2d6a4f; border-radius:99px;
             padding:4px 16px; font-size:.8em; font-weight:600; margin-bottom:12px; }
    .back { margin-top:18px; font-size:.8em; }
    .back a { color:#52b788; text-decoration:none; }
    .back a:hover { color:#1e9d8b; }
    /* ── floating log panel (used by category regen page) ── */
    .log-float { position:fixed; bottom:20px; left:50%;
                 transform:translateX(-50%) translateY(16px);
                 width:460px; max-width:calc(100vw - 24px);
                 background:#fff; border:1px solid #d8f3dc;
                 border-radius:14px; padding:0;
                 opacity:0; pointer-events:none;
                 transition:opacity .3s, transform .3s;
                 z-index:9999;
                 box-shadow:0 4px 20px rgba(52,184,136,.15); }
    .log-float.visible { opacity:1; pointer-events:auto; transform:translateX(-50%) translateY(0); }
    .lf-header { padding:8px 12px; background:#f0faf5;
                 border-bottom:1px solid #d8f3dc; border-radius:14px 14px 0 0;
                 display:flex; align-items:center; gap:6px; }
    .lf-title { font-size:.72em; font-weight:600; color:#52b788; letter-spacing:.03em; }
    .lf-feed { display:flex; flex-direction:column; max-height:160px;
               overflow-y:auto; gap:1px; padding:8px 12px;
               scrollbar-width:thin; scrollbar-color:#b7e4c7 transparent; }
    .lf-feed::-webkit-scrollbar { width:3px; }
    .lf-feed::-webkit-scrollbar-thumb { background:#b7e4c7; border-radius:2px; }
    .lf-line { font-size:.74em; font-family:'Consolas','Courier New',monospace;
               padding:1px 0; white-space:pre-wrap; word-break:break-word;
               line-height:1.55; color:#3d6b55; direction:ltr; text-align:left; }
    .lf-line.warn { color:#8a6200; }
    .lf-line.err  { color:#b83232; font-weight:500; }
    .lf-line.done { color:#1e7a50; font-weight:600; }
    /* ── debug FAB + panel ── */
    .debug-fab { position:fixed; bottom:22px; right:18px; width:42px; height:42px;
                 border-radius:50%; background:#1e2a4a; color:#fff; font-size:.72em;
                 font-family:monospace; font-weight:700; border:none; cursor:pointer;
                 display:flex; align-items:center; justify-content:center;
                 box-shadow:0 4px 14px rgba(0,0,0,.3); z-index:997; letter-spacing:-.5px; }
    .debug-fab:hover { filter:brightness(1.2); }
    .debug-panel { position:fixed; bottom:72px; right:16px; width:480px;
                   max-width:calc(100vw - 32px); height:340px; background:#12121f;
                   border-radius:12px; box-shadow:0 8px 32px rgba(0,0,0,.55);
                   z-index:996; display:none; flex-direction:column; overflow:hidden;
                   font-family:monospace; }
    .debug-panel.open { display:flex; }
    .debug-hdr { display:flex; align-items:center; justify-content:space-between;
                 padding:7px 12px; background:#0a0a18; color:#7ec8e3; font-size:.7em;
                 font-weight:700; letter-spacing:.06em; flex-shrink:0;
                 border-bottom:1px solid #222; }
    .debug-hdr-btns { display:flex; gap:5px; }
    .debug-hdr-btns button { background:none; border:1px solid #333; color:#888;
                              border-radius:4px; padding:2px 8px; font-size:.9em;
                              cursor:pointer; font-family:monospace; }
    .debug-hdr-btns button:hover { background:#1e1e2e; color:#eee; }
    .debug-feed { flex:1; overflow-y:auto; padding:6px 10px; font-size:.68em;
                  line-height:1.55; color:#c8d8e4; }
    .debug-line { white-space:pre-wrap; word-break:break-all; padding:1px 0;
                  border-bottom:1px solid #1a1a2a; }
    .debug-line.err  { color:#ff6b6b; }
    .debug-line.warn { color:#ffa94d; }
    .debug-line.ok   { color:#69db7c; }
    /* ── CC-charge confirmation modal ── */
    .cc-modal-overlay { position:fixed; inset:0; background:rgba(15,22,45,.55);
                        z-index:10000; display:flex; align-items:center; justify-content:center; }
    .cc-modal { background:#fff; border-radius:14px; padding:28px 32px; max-width:420px; width:90%;
                box-shadow:0 12px 40px rgba(0,0,0,.2); text-align:right; direction:rtl; }
    .cc-modal-title { font-size:1em; font-weight:700; color:#1e2a4a; margin-bottom:12px; }
    .cc-modal-body  { font-size:.85em; color:#555; margin-bottom:18px; line-height:1.6; }
    .cc-modal-row   { display:flex; justify-content:space-between; padding:4px 0;
                      border-bottom:1px solid #eef0f6; font-size:.83em; }
    .cc-modal-row:last-child { border-bottom:none; }
    .cc-modal-label { color:#888; }
    .cc-modal-val   { font-weight:600; color:#1e2a4a; }
    .cc-modal-btns  { display:flex; gap:10px; justify-content:flex-end; margin-top:18px; }
    .cc-btn { border:none; border-radius:8px; padding:8px 22px; font-size:.88em;
              font-weight:600; cursor:pointer; transition:background .15s; font-family:inherit; }
    .cc-btn-yes { background:#1e9d8b; color:#fff; }
    .cc-btn-yes:hover { background:#189080; }
    .cc-btn-no  { background:#f0f2f6; color:#555; }
    .cc-btn-no:hover  { background:#e2e5ed; }
    </style>"""


def _log_float_html() -> str:
    return """<div class="log-float" id="log-float">
  <div class="lf-header">
    <span class="lf-title" id="lf-title">מנתח נתונים…</span>
  </div>
  <div class="lf-feed" id="lf-feed"></div>
</div>
<button class="debug-fab" id="debug-fab" onclick="toggleDebugPanel()" title="App logs">&lt;/&gt;</button>
<div class="debug-panel" id="debug-panel">
  <div class="debug-hdr">
    <span>▸ app logs</span>
    <div class="debug-hdr-btns">
      <button onclick="clearDebugPanel()">clear</button>
      <button onclick="toggleDebugPanel()">✕</button>
    </div>
  </div>
  <div class="debug-feed" id="debug-feed"></div>
</div>
<div id="cc-modal-overlay" class="cc-modal-overlay" style="display:none">
  <div class="cc-modal">
    <div class="cc-modal-title">🏦 עסקת אשראי זוהתה</div>
    <div class="cc-modal-body">האפליקציה מצאה עסקה בחשבון הבנק שעשויה להיות חיוב כרטיס אשראי. האם לסווג אותה כ&quot;אשראי&quot;?</div>
    <div id="cc-modal-rows"></div>
    <div class="cc-modal-btns">
      <button class="cc-btn cc-btn-no"  onclick="ccRespond(false)">לא — דלג</button>
      <button class="cc-btn cc-btn-yes" onclick="ccRespond(true)">כן — אשר</button>
    </div>
  </div>
</div>"""


def _log_float_js() -> str:
    return """var _LF_MAX = 80;
    function showLogFloat(title) {
      document.getElementById('lf-feed').innerHTML = '';
      document.getElementById('lf-title').textContent = title || 'מנתח נתונים…';
      document.getElementById('log-float').classList.add('visible');
    }
    function hideLogFloat(delay) {
      setTimeout(function() {
        document.getElementById('log-float').classList.remove('visible');
      }, delay || 0);
    }
    function appendLog(text, cls) {
      var feed = document.getElementById('lf-feed');
      if (!feed) return;
      var el = document.createElement('div');
      el.className = 'lf-line' + (cls ? ' ' + cls : '');
      el.textContent = text;
      feed.appendChild(el);
      while (feed.children.length > _LF_MAX) feed.removeChild(feed.firstChild);
      feed.scrollTop = feed.scrollHeight;
    }
    function showCCPrompt(txData) {
      var labels = {ID:'מזהה', Date:'תאריך', Name:'שם', Out:'סכום', Category:'קטגוריה', Description:'תיאור'};
      var rows = document.getElementById('cc-modal-rows');
      if (!rows) return;
      var html = '';
      ['Name','Date','Out','Description','ID'].forEach(function(k) {
        if (txData[k] != null && txData[k] !== '' && txData[k] !== 'nan') {
          html += '<div class="cc-modal-row"><span class="cc-modal-label">' + (labels[k]||k) + '</span>' +
                  '<span class="cc-modal-val">' + String(txData[k]).replace(/</g,'&lt;') + '</span></div>';
        }
      });
      rows.innerHTML = html;
      var ov = document.getElementById('cc-modal-overlay');
      if (ov) ov.style.display = 'flex';
    }
    function ccRespond(choice) {
      var ov = document.getElementById('cc-modal-overlay');
      if (ov) ov.style.display = 'none';
      fetch('/api/analysis/respond', {method:'POST',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify({choice: choice})
      }).catch(function(){});
    }
    /* ── debug panel ── */
    var _dbgEs = null;
    function toggleDebugPanel() {
      var panel = document.getElementById('debug-panel');
      var isOpen = panel.classList.toggle('open');
      if (isOpen && !_dbgEs) _startDebugStream();
    }
    function clearDebugPanel() {
      document.getElementById('debug-feed').innerHTML = '';
    }
    function _startDebugStream() {
      _dbgEs = new EventSource('/api/debug-logs');
      _dbgEs.onmessage = function(e) {
        if (!e.data || !e.data.trim()) return;
        var feed = document.getElementById('debug-feed');
        if (!feed) return;
        var line = document.createElement('div');
        line.className = 'debug-line';
        var t = e.data;
        if (/error|exception|traceback|critical/i.test(t)) line.classList.add('err');
        else if (/warn|warning/i.test(t)) line.classList.add('warn');
        else if (/done|success|ok|✓/i.test(t)) line.classList.add('ok');
        line.textContent = t;
        feed.appendChild(line);
        feed.scrollTop = feed.scrollHeight;
        while (feed.children.length > 600) feed.removeChild(feed.firstChild);
      };
      _dbgEs.onerror = function() {
        if (_dbgEs) { _dbgEs.close(); _dbgEs = null; }
        var panel = document.getElementById('debug-panel');
        if (panel && panel.classList.contains('open')) {
          setTimeout(_startDebugStream, 3000);
        }
      };
    }"""


def _not_generated_category_html(slug: str, name: str = '') -> str:
    import json as _json
    slug_js  = _json.dumps(slug)
    type_val = 'category' if slug.startswith('cat_') else 'business'
    type_js  = _json.dumps(type_val)
    name_js  = _json.dumps(name, ensure_ascii=False)
    return f'''<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
<meta charset="UTF-8"/>
<title>BankApp — טוען</title>
{_log_float_style()}
</head>
<body>
<div class="box">
  <h2>ניתוח קטגוריה</h2>
  <p>מפעיל ניתוח אוטומטי…</p>
  <div class="back"><a href="/categories">&#8592; חזרה לרשימה</a></div>
</div>
{_log_float_html()}
<script>
{_log_float_js()}
  (function() {{
    showLogFloat('מנתח קטגוריה…');
    var _qs = '?slug=' + encodeURIComponent({slug_js}) +
              '&type=' + encodeURIComponent({type_js}) +
              '&name=' + encodeURIComponent({name_js});
    var es = new EventSource('/api/category/stream' + _qs);
    var _tid = setTimeout(function() {{
      if (es.readyState !== EventSource.CLOSED) {{
        es.close();
        appendLog('✗ תם הזמן — נסה לרענן', 'err');
      }}
    }}, 300000);
    es.onmessage = function(e) {{
      if (!e.data || e.data === '__CONNECTED__') return;
      if (e.data.indexOf('__PROGRESS__:') === 0) {{
        var pct = parseInt(e.data.slice('__PROGRESS__:'.length), 10);
        if (!isNaN(pct)) document.getElementById('lf-title').textContent = 'מנתח קטגוריה… ' + pct + '%';
        return;
      }}
      if (e.data.startsWith('__DONE__')) {{
        clearTimeout(_tid); es.close();
        appendLog('✓ הניתוח הסתיים — טוען…', 'done');
        hideLogFloat(900);
        setTimeout(function() {{ location.href = '/category/' + {slug_js}; }}, 1100);
        return;
      }}
      if (e.data.indexOf('__ERROR__') === 0) {{
        clearTimeout(_tid); es.close();
        var msg = e.data === '__ERROR__:busy' ? 'ניתוח אחר כבר רץ — נסה שוב בעוד רגע'
          : e.data.length > '__ERROR__:'.length ? e.data.slice('__ERROR__:'.length)
          : 'שגיאה בניתוח';
        appendLog('✗ ' + msg, 'err');
        hideLogFloat(3000);
        return;
      }}
      appendLog(e.data);
    }};
    es.onerror = function() {{
      clearTimeout(_tid); es.close();
      appendLog('✗ החיבור נותק', 'err');
      hideLogFloat(3000);
    }};
  }})();
</script>
</body>
</html>'''


_READONLY_ACCOUNTS = ["נכס שלום שבזי"]
_DB_PATH = os.path.join(_PROJECT_DIR, 'ShmuelFamiliy.db')
# When running on Vercel the project dir (/var/task) is read-only;
# direct sqlite3.connect(_DB_PATH) calls need a writable path.
if os.getenv('VERCEL'):
    _DB_PATH = '/tmp/ShmuelFamiliy.db'
    # Copy personal information files to /tmp so they are writable.
    # The project dir (/var/task) is read-only on Vercel; any json.dump to
    # personal information/*.json would raise OSError errno 30.
    import shutil as _shutil
    _TMP_PERSONAL = '/tmp/personal information'
    os.makedirs(_TMP_PERSONAL, exist_ok=True)
    for _fname in ('personal_config.json', 'categories.json', 'auto_tagger.json', 'currency.json'):
        _src = os.path.join(_PROJECT_DIR, 'personal information', _fname)
        _dst = os.path.join(_TMP_PERSONAL, _fname)
        if os.path.exists(_src) and not os.path.exists(_dst):
            _shutil.copy2(_src, _dst)
    # Patch Constants.Paths so every module reads/writes the /tmp copies.
    from Constants import Paths as _Paths
    _Paths.PERSONAL_CONFIG  = os.path.join(_TMP_PERSONAL, 'personal_config.json')
    _Paths.CATEGORY_JSON    = os.path.join(_TMP_PERSONAL, 'categories.json')
    _Paths.AUTO_TAGGER_JSON = os.path.join(_TMP_PERSONAL, 'auto_tagger.json')
    _Paths.Currency_JSON    = os.path.join(_TMP_PERSONAL, 'currency.json')
    # Redirect all generated-HTML output dirs to /tmp (project dir is read-only).
    GENERAL_ANALYSIS_DIR  = '/tmp/general_analysis'
    CATEGORY_ANALYSIS_DIR = '/tmp/category_analysis'
    OUTPUT_HTML           = '/tmp/output.html'
    ORGANIZER_HTML        = '/tmp/Organizer_Table.html'
    os.makedirs(GENERAL_ANALYSIS_DIR, exist_ok=True)
    os.makedirs(CATEGORY_ANALYSIS_DIR, exist_ok=True)


class _PGConn:
    """Thin wrapper around psycopg2 connection that mimics sqlite3's conn.execute() API.

    A pooled connection goes back to the pool on close(); a wrapper dropped without close()
    (an exception path that skipped it) returns it when garbage-collected, so it never leaks.
    """

    def __init__(self, raw_conn, pool=None):
        import psycopg2.extras
        self._conn = raw_conn
        self._pool = pool
        self._returned = False
        self._factory = psycopg2.extras.DictCursor

    def _sql(self, sql):
        return sql.replace('?', '%s').replace(
            'INSERT OR IGNORE INTO', 'INSERT INTO'
        ).replace('ON CONFLICT NOTHING', 'ON CONFLICT DO NOTHING')

    def execute(self, sql, params=()):
        sql = self._sql(sql)
        cur = self._conn.cursor(cursor_factory=self._factory)
        cur.execute(sql, params)
        return cur

    def commit(self):   self._conn.commit()
    def rollback(self): self._conn.rollback()

    def close(self):
        """Return the connection to the pool (idempotent); a broken one is closed instead."""
        if self._pool is None:
            self._conn.close()
            return
        if self._returned:
            return
        self._returned = True
        try:
            broken = bool(self._conn.closed)
            if not broken:
                try:
                    self._conn.rollback()  # reset any open transaction before returning
                except Exception:
                    broken = True
            try:
                self._pool.putconn(self._conn, close=broken)
            except Exception:
                try: self._conn.close()
                except Exception: pass
        finally:
            _pg_gate.release()

    def __del__(self):
        try:
            if self._pool is not None and not self._returned:
                self.close()
        except Exception:
            pass

    def cursor(self):
        import psycopg2.extras
        return self._conn.cursor(cursor_factory=psycopg2.extras.DictCursor)


# ── Persistent Postgres connection pool ───────────────────────────────────────
_pg_pool      = None
_pg_pool_lock = _threading.Lock()
_PG_POOL_MAX  = 10
_pg_gate      = PoolGate(_PG_POOL_MAX, timeout=30)   # borrowers wait for a free connection (db_pool.py)

def _get_pg_pool():
    global _pg_pool
    if _pg_pool is not None:
        return _pg_pool
    with _pg_pool_lock:
        if _pg_pool is None:
            import psycopg2.pool
            _pg_pool = psycopg2.pool.ThreadedConnectionPool(
                minconn=1, maxconn=_PG_POOL_MAX,
                dsn=os.environ.get('DATABASE_URL', ''),
                connect_timeout=10,
            )
    return _pg_pool


def _pg_conn():
    """Return a _PGConn backed by a pooled connection — no new TCP handshake per request.

    Waits (PoolGate) for a free connection when all are in use.
    """
    def _get():
        pool = _get_pg_pool()
        raw  = pool.getconn()
        if raw.closed:
            # Stale slot — discard and open a fresh one
            pool.putconn(raw, close=True)
            raw = pool.getconn()
        raw.autocommit = False
        return _PGConn(raw, pool=pool)
    return _pg_gate.borrow(_get)


def _get_latest_yyyy_mm():
    """Return the latest month key (e.g. '2026_10') that has bank data.

    The database is the source of truth (the month of MAX(Date) in BankTransactions — the same
    months the landing page offers). Generated HTML files in GENERAL_ANALYSIS_DIR are leftovers
    from before monthly pages were served live and can be months old, so they — and the
    in-memory API cache — are only a fallback when the database can't be read: the newer of the two.
    """
    from datetime import datetime as _dt
    import logging as _log

    try:
        conn = _pg_conn()
        try:
            row = conn.execute("SELECT MAX(Date) FROM BankTransactions").fetchone()
        finally:
            conn.close()
        if row and row[0]:
            d = _dt.strptime(str(row[0])[:10], '%Y-%m-%d')
            return f'{d.year:04d}_{d.month:02d}'
    except Exception as _e:
        _log.getLogger(__name__).warning('_get_latest_yyyy_mm DB query failed: %s', _e)

    keys = set(_monthly_data_cache.keys())
    if os.path.isdir(GENERAL_ANALYSIS_DIR):
        keys.update(f[:-5] for f in os.listdir(GENERAL_ANALYSIS_DIR) if _re.match(r'^\d{4}_\d{2}\.html$', f))
    return max(keys) if keys else None


def _acct_db():
    """Open a fresh connection to the main PostgreSQL DB."""
    return _pg_conn()


def _run_acct_migrations():
    """One-time DDL migrations for OtherAccountStatus. Called once at startup."""
    try:
        conn = _pg_conn()
        try:
            # ALTER TABLE needs an ACCESS EXCLUSIVE lock. If some other
            # connection is sitting idle-in-transaction (a read-only handler
            # elsewhere in the app that never committed) this would otherwise
            # queue indefinitely — and Postgres then queues every *other*
            # connection's ordinary queries on this table behind it too,
            # stalling the whole app. Fail fast instead of cascading.
            conn.execute("SET lock_timeout = '3s'")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE OtherAccountStatus ADD COLUMN IF NOT EXISTS Currency TEXT NOT NULL DEFAULT 'ILS'")
            conn.commit()
        except Exception:
            conn.rollback()
        try:
            conn.execute("ALTER TABLE OtherAccountStatus ADD COLUMN IF NOT EXISTS Source TEXT")
            conn.commit()
        except Exception:
            conn.rollback()
        conn.close()
    except Exception:
        pass


def _run_tagger_migrations():
    """One-time DDL migrations for tag-timestamp tracking. Called once at startup."""
    try:
        conn = _pg_conn()
        try:
            # See _run_acct_migrations — avoid queueing behind (and then
            # blocking behind us) a lingering idle-in-transaction connection.
            conn.execute("SET lock_timeout = '3s'")
        except Exception:
            pass
        for tbl in ('BankTransactions', 'CardTransactions'):
            try:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS Tagged_At TIMESTAMP")
                conn.commit()
            except Exception:
                conn.rollback()
        conn.close()
    except Exception:
        pass


# ── Exchange-rate cache (background refresh, never blocks a request) ──────────
_fx_cache   = {'ILS': 1.0, 'USD': 3.72, 'EUR': 4.01, 'JPY': 0.025}  # always valid
_fx_fetched = 0.0  # epoch seconds of last successful remote fetch (0 = only fallback)

def _get_fx_rates():
    """Return cached rates instantly — never blocks."""
    return _fx_cache

def _fx_refresh_loop():
    """Background daemon: fetch fresh rates every hour, update cache on success."""
    import time, urllib.request, json as _json
    global _fx_cache, _fx_fetched
    while True:
        try:
            url = 'https://api.exchangerate-api.com/v4/latest/ILS'
            with urllib.request.urlopen(url, timeout=10) as resp:
                data = _json.loads(resp.read())
            ils_to_x = data.get('rates', {})
            if ils_to_x:
                new_cache = {cur: 1.0 / rate for cur, rate in ils_to_x.items() if rate}
                new_cache['ILS'] = 1.0
                _fx_cache   = new_cache
                _fx_fetched = time.time()
        except Exception:
            pass  # keep whatever cache we already have
        time.sleep(3600)

_threading.Thread(target=_fx_refresh_loop, daemon=True, name='fx-refresh').start()


@app.route('/api/accounts/names')
def accounts_names():
    conn = _acct_db()
    try:
        rows = conn.execute(
            "SELECT DISTINCT AccountName FROM OtherAccountStatus"
        ).fetchall()
        names = [r[0] for r in rows if r[0] not in _READONLY_ACCOUNTS]
        return jsonify({'names': names})
    finally:
        conn.close()


def account_key(name, owner=''):
    """The name an account is stored under. Accounts are told apart by name, so an owner makes a separate
    account of the same name: 'חיסכון' with owner 'דנה' is 'חיסכון (דנה)'; without an owner it is just the name."""
    name, owner = (name or '').strip(), (owner or '').strip()
    return f'{name} ({owner})' if owner else name


@app.route('/api/accounts/status', methods=['POST'])
def accounts_add_status():
    """Add a balance entry to an account. Body: {name, date, value, currency?, owner?}. With an `owner` the entry
    goes to the account `name (owner)` — created when it is new, and its owner saved — so two accounts can share a
    name when their owners differ. Answers {ok, account, created}. A balance of 0 is a balance like any other."""
    from datetime import datetime as _dt
    body     = request.get_json() or {}
    name     = (body.get('name')     or '').strip()
    owner    = body.get('owner')
    date     = (body.get('date')     or '').strip()
    value    = body.get('value')
    currency = (body.get('currency') or 'ILS').strip().upper()
    if currency not in ('ILS', 'USD', 'EUR', 'JPY'):
        currency = 'ILS'
    if owner is not None and (not isinstance(owner, str) or len(owner.strip()) > _ACCOUNT_OWNER_MAX):
        return jsonify({'ok': False, 'error': f'owner must be text up to {_ACCOUNT_OWNER_MAX} characters'})
    owner = (owner or '').strip()
    if not name or not date or value is None:
        return jsonify({'ok': False, 'error': 'missing fields'})
    key = account_key(name, owner)
    if name == 'Total':
        return jsonify({'ok': False, 'error': 'שם לא תקין'})
    try:
        _dt.strptime(date, '%Y-%m-%d')
        conn = _acct_db()
        try:
            created = conn.execute(
                "SELECT 1 FROM OtherAccountStatus WHERE AccountName = ? LIMIT 1", (key,)).fetchone() is None
            conn.execute(
                "INSERT INTO OtherAccountStatus (AccountName, StatusDate, Value, TransactionID, Currency) VALUES (?, ?, ?, ?, ?)",
                (key, date, float(value), None, currency)
            )
            conn.commit()
        finally:
            conn.close()
        if owner and created:
            try:
                from database import DataBase
                db = DataBase()
                db.ensure_account_settings_table()
                db.update_account_settings(key, owner=owner)
            except Exception as e:
                print(f'[accounts] owner of {key!r} was not saved: {e}')
        if float(value) != 0:
            _reactivate_if_inactive(key)   # money in an inactive account makes it active again
        _compute_accounts()
        return jsonify({'ok': True, 'account': key, 'created': created})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/accounts/rates')
def accounts_rates():
    """Return today's FX rates (X→ILS) and per-account currencies."""
    rates = _get_fx_rates()
    # Also return what currency each account uses (latest entry)
    conn = _acct_db()
    try:
        rows = conn.execute(
            "SELECT AccountName, Currency FROM OtherAccountStatus "
            "WHERE (AccountName, StatusDate) IN ("
            "  SELECT AccountName, MAX(StatusDate) FROM OtherAccountStatus GROUP BY AccountName"
            ")"
        ).fetchall()
        acct_currencies = {r[0]: r[1] for r in rows}
    finally:
        conn.close()
    return jsonify({'rates': rates, 'currencies': acct_currencies})


@app.route('/api/accounts/delete', methods=['POST'])
def accounts_delete():
    body = request.get_json() or {}
    name = (body.get('name') or '').strip()
    if not name:
        return jsonify({'ok': False, 'error': 'missing name'})
    try:
        conn = _acct_db()
        try:
            conn.execute("DELETE FROM OtherAccountStatus WHERE AccountName = ?", (name,))
            conn.commit()
        finally:
            conn.close()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/accounts/entries')
def accounts_entries():
    conn = _acct_db()
    try:
        rows = conn.execute(
            "SELECT ID, AccountName, StatusDate, Value, Currency FROM OtherAccountStatus WHERE Source IS NULL OR Source != 'auto' ORDER BY StatusDate DESC"
        ).fetchall()
        entries = [{'id': r[0], 'account': r[1], 'date': r[2], 'value': r[3], 'currency': r[4] or 'ILS'} for r in rows]
        return jsonify({'entries': entries})
    finally:
        conn.close()


@app.route('/api/accounts/entry/<int:entry_id>', methods=['DELETE'])
def accounts_delete_entry(entry_id):
    try:
        conn = _acct_db()
        try:
            conn.execute("DELETE FROM OtherAccountStatus WHERE ID = ?", (entry_id,))
            conn.commit()
        finally:
            conn.close()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


_cash_pie_cache = None  # invalidated whenever a cash write succeeds

def _invalidate_cash_cache():
    global _cash_pie_cache
    _cash_pie_cache = None


@app.route('/api/accounts/cash-by-currency')
def cash_by_currency():
    """Return current cash balance per currency, matching accumulate_cash_Balance():
       cash on hand = bank withdrawals (Out) + CashTransactions (Amount)
    """
    global _cash_pie_cache
    if _cash_pie_cache is not None:
        return jsonify({'ok': True, 'data': _cash_pie_cache, 'cached': True})

    import re as _re2
    conn = None
    try:
        _SYM = {'ILS': '₪', 'USD': '$', 'EUR': '€', 'GBP': '£', 'JPY': '¥'}
        totals = {}   # currency_code → running balance

        conn = _pg_conn()

        # 1. Bank withdrawals — these represent cash that left the bank and is now on hand.
        #    They're ILS bank transactions tagged with the withdrawal category.
        bank_out = conn.execute(
            "SELECT SUM(Out) FROM BankTransactions WHERE Category = 'withdrawal'"
        ).fetchone()[0] or 0
        totals['ILS'] = totals.get('ILS', 0) + float(bank_out)

        # 2. CashTransactions — user-recorded cash income (+) and spending (-)
        for cur_raw, amount in conn.execute('SELECT Currency, SUM(Amount) FROM CashTransactions GROUP BY Currency').fetchall():
            m    = _re2.match(r'([A-Z]+)', (cur_raw or '').strip())
            code = m.group(1) if m else (cur_raw or 'ILS')
            totals[code] = totals.get(code, 0) + float(amount or 0)

        result = [
            {
                'currency': code,
                'symbol':   _SYM.get(code, code),
                'balance':  round(bal, 2),
            }
            for code, bal in sorted(totals.items(), key=lambda x: -abs(x[1]))
        ]
        _cash_pie_cache = result
        return jsonify({'ok': True, 'data': result})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})
    finally:
        if conn is not None:
            conn.close()


def _cash_balance_map(strict=False):
    """Return {currency_code: balance} for the current cash on hand.
    Shared by cash_by_currency() and cash_reconcile()."""
    import re as _re2
    totals = {}
    conn = None
    try:
        conn = _pg_conn()
        bank_out = conn.execute("SELECT SUM(Out) FROM BankTransactions WHERE Category = 'withdrawal'").fetchone()[0] or 0
        totals['ILS'] = float(bank_out)
        for cur_raw, amount in conn.execute('SELECT Currency, SUM(Amount) FROM CashTransactions GROUP BY Currency').fetchall():
            m    = _re2.match(r'([A-Z]+)', (cur_raw or '').strip())
            code = m.group(1) if m else (cur_raw or 'ILS')
            totals[code] = totals.get(code, 0) + float(amount or 0)
    except Exception:
        if strict:
            raise
    finally:
        if conn is not None:
            conn.close()
    return totals


_ACCOUNTS_WITHOUT_SETTINGS = {'Cash', 'Main Bank'}   # everyday accounts: no owner/info/inactive
_ACCOUNT_OWNER_MAX = 60
_ACCOUNT_INFO_MAX = 2000


def _account_settings():
    """{account name: {inactive, owner, info}} for the accounts page, or {} when it can't be read
    (the page then shows every account as active with no owner/info instead of failing)."""
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_account_settings_table()
        return db.get_account_settings()
    except Exception as e:
        print(f'[accounts] settings unavailable: {e}')
        return {}


def _reactivate_if_inactive(name):
    """Clear the inactive flag of `name` if it is set (called when a non-zero balance is added)."""
    from database import DataBase
    try:
        if _account_settings().get(name, {}).get('inactive'):
            DataBase().update_account_settings(name, inactive=False)
    except Exception as e:
        print(f'[accounts] could not reactivate {name!r}: {e}')


def _account_last_balance(accounts, name):
    """The latest value of an account's series in the accounts payload, or None if unknown."""
    from src_utils.account_series import latest_value
    return latest_value((accounts or {}).get(name))


def _accounts_with_projects(payload):
    """The accounts payload plus the new-build apartments' assets (נכס מונה) and the Total including
    them. Added per request, not stored in the cached payload, so price/growth/payment edits on the
    housing page show up on the accounts page at once. Never raises: without them it is `payload`."""
    import housing_project_service
    from database import DataBase
    from datetime import date as _date
    try:
        return housing_project_service.overlay_accounts(payload, DataBase(), _date.today())
    except Exception as e:
        print(f'[accounts] housing projects unavailable: {e}')
        return payload


@app.route('/api/accounts/settings', methods=['POST'])
def accounts_update_settings():
    """Set an account's owner, info and/or inactive flag.

    Body: {name, owner?, info?, inactive?}. The account must exist in the accounts payload; it can
    be made inactive only while its latest balance is 0 (reactivating is always allowed)."""
    body = request.get_json(silent=True) or {}
    name = (body.get('name') or '').strip() if isinstance(body.get('name'), str) else ''
    accounts = _accounts_with_projects(_accounts_cached_payload() or _compute_accounts()).get('accounts') or {}
    if not name or name == 'Total' or name not in accounts:
        return jsonify({'ok': False, 'error': 'unknown account'}), 400
    if name in _ACCOUNTS_WITHOUT_SETTINGS:
        return jsonify({'ok': False, 'error': 'לחשבון הזה אין בעלים, מידע או מצב לא פעיל'}), 400
    fields = {}
    for key, limit in (('owner', _ACCOUNT_OWNER_MAX), ('info', _ACCOUNT_INFO_MAX)):
        if key in body:
            if not isinstance(body[key], str) or len(body[key].strip()) > limit:
                return jsonify({'ok': False, 'error': f'{key} must be text up to {limit} characters'}), 400
            fields[key] = body[key].strip()
    if 'inactive' in body:
        if not isinstance(body['inactive'], bool):
            return jsonify({'ok': False, 'error': 'inactive must be true or false'}), 400
        if body['inactive'] and abs(_account_last_balance(accounts, name) or 0) >= 0.005:
            return jsonify({'ok': False, 'error': 'אפשר להפוך חשבון ללא פעיל רק כשהיתרה שלו 0'}), 400
        fields['inactive'] = body['inactive']
    if not fields:
        return jsonify({'ok': False, 'error': 'nothing to change'}), 400
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_account_settings_table()
        db.update_account_settings(name, **fields)
        settings = db.get_account_settings().get(name, {'inactive': False, 'owner': '', 'info': ''})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500
    return jsonify({'ok': True, 'settings': settings})


def _accounts_cash_ils_total():
    """Cash on hand in ILS, same sum as the cash pie (landing_service.cash_ils_total), or
    None when it can't be known right now (DB error, FX rates not loaded yet). Sent with
    the accounts payload so the page's first render already has the right grand total
    instead of jumping by the cash difference once the pie loads."""
    import landing_service
    try:
        return landing_service.cash_ils_total(_cash_balance_map(strict=True), _get_fx_rates())
    except Exception:
        return None


@app.route('/api/accounts/data')
def accounts_data_api():
    """Serve the accounts+meta payload for the חשבונות panel, plus cash_ils_total
    (computed per request — cash changes don't touch the accounts cache).

    Default: instant — the cached payload (in-memory, auto-refreshed from disk
    when another process wrote a newer one).
    ?fresh=1: re-derive from the database (used by the client to revalidate in
    the background so the panel never blocks on a full recompute)."""
    _no_cache = {'Cache-Control': 'no-store'}
    want_fresh = request.args.get('fresh') in ('1', 'true', 'yes')

    def _live():   # computed per request: cash and account settings change without an accounts recompute
        return {'cash_ils_total': _accounts_cash_ils_total(), 'account_settings': _account_settings()}

    if want_fresh:
        try:
            data = _accounts_with_projects(_compute_accounts())
            return jsonify({**data, 'ok': True, 'cached': False, **_live()}), 200, _no_cache
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)}), 500, _no_cache

    cached = _accounts_cached_payload()
    if cached:
        return jsonify({**_accounts_with_projects(cached), 'ok': True, 'cached': True, **_live()}), 200, _no_cache
    try:
        data = _accounts_with_projects(_compute_accounts())
        return jsonify({**data, 'ok': True, 'cached': False, **_live()}), 200, _no_cache
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500, _no_cache


@app.route('/api/accounts/regenerate', methods=['POST'])
def accounts_regenerate():
    """Invalidate accounts cache and recompute."""
    _no_cache = {'Cache-Control': 'no-store'}
    _accounts_cache.clear()
    try:
        if os.path.exists(_ACCOUNTS_JSON):
            os.remove(_ACCOUNTS_JSON)
    except Exception:
        pass
    try:
        data = _compute_accounts()
        return jsonify({**data, 'ok': True}), 200, _no_cache
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500, _no_cache


@app.route('/api/accounts/regen-stream')
def accounts_regen_stream():
    """SSE endpoint: recomputes accounts data with progress events."""
    _accounts_cache.clear()
    local_q: queue.Queue = queue.Queue()

    def _worker():
        def _pc(pct, msg=''):
            local_q.put(f'__ACCT_PROG__:{pct}:{msg}')
        try:
            _compute_accounts(progress_callback=_pc)
            local_q.put('__DONE__')
        except Exception as exc:
            import traceback
            _log_error(exc, traceback.format_exc())
            local_q.put('__ERROR__')

    threading.Thread(target=_worker, daemon=True, name='acct-regen-worker').start()

    def _generate():
        yield 'data: __CONNECTED__\n\n'
        while True:
            try:
                msg = local_q.get(timeout=25)
            except queue.Empty:
                yield 'data: \n\n'
                continue
            safe = msg.replace('\r\n', '↵').replace('\n', '↵').replace('\r', '↵')
            yield f'data: {safe}\n\n'
            if msg == '__DONE__' or msg.startswith('__ERROR__'):
                break

    return Response(_generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/cash/transaction', methods=['POST'])
def cash_add_transaction():
    """Add a manual cash transaction."""
    try:
        from database import DataBase as _DB
        from datetime import datetime as _dt
        body     = request.get_json(force=True) or {}
        name     = str(body.get('name', '')).strip()
        amount   = float(body.get('amount', 0))
        currency = str(body.get('currency', '')).strip()
        date_str = str(body.get('date', '')).strip()
        category = str(body.get('category', 'NotCategorized')).strip() or 'NotCategorized'
        desc     = str(body.get('description', '')).strip()
        if not name or not currency or not date_str:
            return jsonify({'ok': False, 'error': 'חסרים שדות חובה'})
        exec_date = _dt.strptime(date_str, '%Y-%m-%d')
        db = _DB()
        db.insert_Cash_Transaction(name, exec_date, amount, currency, category, desc)
        db.commit_changes()
        _invalidate_cash_cache()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/cash/monthly-history')
def cash_monthly_history_api():
    """Return accumulated cash balance (ILS) sampled at the first of each month."""
    conn = None
    try:
        import re as _re2, urllib.request as _ureq, json as _json_fx
        from datetime import date as _date, datetime as _dt

        # Live FX rates (currency → ILS multiplier)
        try:
            with _ureq.urlopen('https://api.exchangerate-api.com/v4/latest/ILS', timeout=5) as _r:
                _ils_to_x = _json_fx.loads(_r.read()).get('rates', {})
            _fx_to_ils = {c: 1.0 / r for c, r in _ils_to_x.items() if r}
            _fx_to_ils['ILS'] = 1.0
        except Exception:
            _fx_to_ils = {'ILS': 1.0, 'USD': 3.72, 'EUR': 4.01, 'JPY': 0.025}

        events = []  # [(date, ils_amount)]

        conn = _pg_conn()

        # Bank withdrawals (always ILS)
        for d_str, out_val in conn.execute("SELECT Date, Out FROM BankTransactions WHERE Category = 'withdrawal' AND Date IS NOT NULL").fetchall():
            try:
                d = _dt.strptime(str(d_str)[:10], '%Y-%m-%d').date()
                events.append((d, float(out_val or 0)))
            except Exception:
                pass

        # Manual CashTransactions
        for d_str, amount, cur_code in conn.execute("SELECT Execution_Date, Amount, Currency FROM CashTransactions").fetchall():
            try:
                d = _dt.strptime(str(d_str)[:10], '%Y-%m-%d').date()
                m = _re2.match(r'([A-Z]+)', (cur_code or '').strip())
                code = m.group(1) if m else 'ILS'
                rate = _fx_to_ils.get(code, 1.0)
                events.append((d, float(amount or 0) * rate))
            except Exception:
                pass

        if not events:
            return jsonify({'ok': True, 'data': []})

        events.sort(key=lambda x: x[0])

        # First-of-each-month date range
        today = _date.today()
        cur_m = events[0][0].replace(day=1)
        months = []
        while cur_m <= today:
            months.append(cur_m)
            if cur_m.month == 12:
                cur_m = cur_m.replace(year=cur_m.year + 1, month=1)
            else:
                cur_m = cur_m.replace(month=cur_m.month + 1)

        result = []
        ev_idx = 0
        cumulative = 0.0
        for m in months:
            while ev_idx < len(events) and events[ev_idx][0] < m:
                cumulative += events[ev_idx][1]
                ev_idx += 1
            result.append({'date': m.strftime('%Y-%m-%d'), 'balance': round(cumulative, 2)})

        # Final point — today's complete balance
        while ev_idx < len(events):
            cumulative += events[ev_idx][1]
            ev_idx += 1
        result.append({'date': today.strftime('%Y-%m-%d'), 'balance': round(cumulative, 2)})

        return jsonify({'ok': True, 'data': result})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})
    finally:
        if conn is not None:
            conn.close()


@app.route('/api/cash/reconcile', methods=['POST'])
def cash_reconcile():
    """Create filler cash transactions to close the gap between recorded and actual balance."""
    try:
        from database import DataBase as _DB
        from datetime import datetime as _dt
        from Constants import ReservedNames
        body    = request.get_json(force=True) or {}
        entries = body.get('entries', [])
        totals  = _cash_balance_map()
        created = 0
        details = []
        db = _DB()
        for entry in entries:
            code   = str(entry.get('currency', '')).strip()
            actual = float(entry.get('actual_balance', 0))
            if not code:
                continue
            recorded = totals.get(code, 0.0)
            gap = round(actual - recorded, 2)
            if abs(gap) < 0.01:
                continue
            db.insert_Cash_Transaction(
                name          = f'תיקון יתרה – {code}',
                executed_date = _dt.now().replace(microsecond=0),
                amount        = gap,
                currency      = code,
                category      = ReservedNames.CASH_FILLER_CATEGORY,
                description   = f'כיול: רשום {recorded:,.0f}, בפועל {actual:,.0f}'
            )
            created += 1
            details.append({'currency': code, 'gap': gap})
        db.commit_changes()
        if created:
            _invalidate_cash_cache()
        return jsonify({'ok': True, 'created': created, 'details': details})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


import time as _time
_SERVER_START_TIME = _time.time()

@app.route('/api/status')
def status():
    return jsonify({'running': _analysis_running, 'started_at': _SERVER_START_TIME})


@app.route('/api/version')
def version():
    """Return the app version from the VERSION file at project root."""
    try:
        version_path = os.path.join(_PROJECT_DIR, 'VERSION')
        with open(version_path, encoding='utf-8') as f:
            v = f.read().strip()
    except Exception:
        v = '—'
    resp = jsonify({'version': v})
    resp.headers['Cache-Control'] = 'no-store'   # the badge must reflect the running code, never a cached reply
    return resp


@app.route('/api/stale-all')
def stale_all():
    """Return {key: bool} stale status for every generated monthly page."""
    import page_status as _ps
    statuses = _ps.get_all()
    return jsonify({k: (v != 'fresh') for k, v in statuses.items()})


@app.route('/api/pages/status')
def pages_status():
    """Return {yyyy_mm: 'none'|'fresh'|'stale'} for all tracked months."""
    import page_status as _ps
    return jsonify(_ps.get_all())


@app.route('/api/global/data')
def global_data_api():
    """Return accounts + mortgage data (cached; not tied to a specific month)."""
    import time as _time
    cached = _global_data_cache.get('global')
    if cached:
        return jsonify(cached['data'])
    try:
        from datetime import datetime as _dt2
        from AppManager import AppManager
        t = _dt2.now()
        payload = AppManager(skip_parser=True).get_global_data(t=t)
        _global_data_cache['global'] = {'ts': _time.time(), 'data': payload}
        return jsonify(payload)
    except Exception as e:
        import traceback
        return jsonify({'error': str(e), 'trace': traceback.format_exc()}), 500


@app.route('/api/housing/data')
def housing_data_api():
    """Return housing/mortgage data always computed for today's date (not month-specific)."""
    import time as _time
    cached = _housing_cache.get('data')
    if cached and (_time.time() - cached['ts']) < 1800:
        return jsonify(cached['data'])
    try:
        from datetime import datetime as _dt
        from AppManager import AppManager
        payload = AppManager(skip_parser=True).get_global_data(t=_dt.now())
        data = {'mortgage': payload.get('mortgage', {})}
        _housing_cache['data'] = {'ts': _time.time(), 'data': data}
        return jsonify(data)
    except Exception as e:
        import traceback
        return jsonify({'error': str(e), 'trace': traceback.format_exc()}), 500


@app.route('/api/housing/invalidate', methods=['POST'])
def housing_invalidate():
    """Clear the housing data cache so the next GET recomputes from scratch."""
    _housing_cache.clear()
    return jsonify({'ok': True})


@app.route('/api/housing/regen-stream')
def housing_regen_stream():
    """SSE endpoint: recomputes housing/mortgage data with progress events."""
    _housing_cache.clear()
    local_q: queue.Queue = queue.Queue()

    def _worker():
        def _pc(pct, msg=''):
            local_q.put(f'__HOUSING_PROG__:{pct}:{msg}')
        try:
            from datetime import datetime as _dt
            from AppManager import AppManager
            data = AppManager(skip_parser=True).get_global_data(t=_dt.now(), progress_callback=_pc)
            _housing_cache['data'] = {'ts': _time.time(), 'data': data}
            local_q.put('__DONE__')
        except Exception as exc:
            import traceback
            _log_error(exc, traceback.format_exc())
            local_q.put('__ERROR__')

    threading.Thread(target=_worker, daemon=True, name='housing-regen-worker').start()

    def _generate():
        yield 'data: __CONNECTED__\n\n'
        while True:
            try:
                msg = local_q.get(timeout=25)
            except queue.Empty:
                yield 'data: \n\n'
                continue
            safe = msg.replace('\r\n', '↵').replace('\n', '↵').replace('\r', '↵')
            yield f'data: {safe}\n\n'
            if msg == '__DONE__' or msg.startswith('__ERROR__'):
                break

    return Response(_generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/regen/status')
def regen_status():
    """Return current regen state for frontend button/overlay restore on load."""
    return jsonify({
        'active_key':  _active_regen_key,
        'any_active':  _analysis_running,
    })


def _max_source_mtime() -> float:
    """Return the newest mtime across all source .py/.html files and DB files."""
    max_mt = 0.0
    source_dir = os.path.join(_PROJECT_DIR, 'source')
    _skip_html = {'output.html', 'Category_output.html'}
    for root, dirs, files in os.walk(source_dir):
        dirs[:] = [d for d in dirs if d not in ('__pycache__',)]
        for f in files:
            if f.endswith('.py') or (f.endswith('.html') and f not in _skip_html):
                mt = os.path.getmtime(os.path.join(root, f))
                if mt > max_mt:
                    max_mt = mt
    for db in ('ShmuelFamiliy.db', os.path.join('source', 'ShmuelFamiliy.db')):
        db_path = os.path.join(_PROJECT_DIR, db)
        if os.path.exists(db_path):
            mt = os.path.getmtime(db_path)
            if mt > max_mt:
                max_mt = mt
    return max_mt


def _source_files_mtime() -> float:
    """Newest mtime for source .py / .html files only (excludes DB)."""
    max_mt = 0.0
    source_dir = os.path.join(_PROJECT_DIR, 'source')
    _skip = {'output.html', 'Category_output.html'}
    for root, dirs, files in os.walk(source_dir):
        dirs[:] = [d for d in dirs if d != '__pycache__']
        for f in files:
            if f.endswith('.py') or (f.endswith('.html') and f not in _skip):
                mt = os.path.getmtime(os.path.join(root, f))
                if mt > max_mt:
                    max_mt = mt
    return max_mt

_server_start_mtime = _source_files_mtime()


@app.route('/api/server-stale')
def server_stale():
    return jsonify({'stale': _source_files_mtime() > _server_start_mtime})


@app.route('/api/stale/cat/<slug>')
def check_stale_category(slug):
    """Staleness check for a category/business analysis page."""
    if not _re.match(r'^[\w֐-׿]+$', slug):
        return jsonify({'stale': False})
    html_path = os.path.join(CATEGORY_ANALYSIS_DIR, f'{slug}.html')
    if not os.path.exists(html_path):
        return jsonify({'stale': True})
    return jsonify({'stale': _is_stale_manifest(html_path)})


@app.route('/api/stale/<yyyy_mm>')
def check_stale(yyyy_mm):
    if not _re.match(r'^\d{4}_\d{2}$', yyyy_mm):
        return jsonify({'stale': False})
    import page_status as _ps
    status = _ps.get_status(yyyy_mm)
    return jsonify({'stale': status != 'fresh'})


@app.route('/api/analysis', methods=['POST'])
def run_analysis():
    global _analysis_running, _active_regen_key

    with _analysis_lock:
        if _analysis_running:
            return jsonify({'status': 'busy', 'message': 'ניתוח כבר רץ, אנא המתן'}), 409
        _analysis_running = True

    # Drain any stale messages from previous run
    while not _log_queue.empty():
        try:
            _log_queue.get_nowait()
        except queue.Empty:
            break

    body      = request.get_json() or {}
    month_sel = body.get('month', 'current')   # 'current' | 'last' | 'pick'
    date_str  = body.get('date', '')            # 'YYYY-MM-DD' when month='pick'

    def _worker():
        global _analysis_running, _active_regen_key
        key = None
        try:
            from AppManager import AppManager, NoTransactionDataError
            from datetime import datetime
            from dateutil.relativedelta import relativedelta
            from src_utils.utils import utils as _utils
            import page_status as _ps

            _utils._cc_confirm_hook = _web_cc_confirm

            if month_sel == 'last':
                t = datetime.now() - relativedelta(months=1)
            elif month_sel == 'pick' and date_str:
                t = datetime.strptime(date_str, '%Y-%m-%d')
            else:
                t = datetime.now()

            key = t.strftime('%Y_%m')
            _active_regen_key = key
            _regen_tracker.init(key)
            _regen_tracker.set_callback(key, lambda pct: _log_queue.put(f'__PROGRESS__:{pct}'))

            result = AppManager(skip_parser=True).monthly_analysis(t=t, page_id=key)
            _monthly_data_cache[key] = {'ts': _time.time(), 'data': result}
            _ps.mark_generated(key)

            # Pre-warm global cache so the data endpoint returns instantly after __DONE__
            if 'global' not in _global_data_cache:
                try:
                    _gp = AppManager(skip_parser=True).get_global_data(t=t)
                    _global_data_cache['global'] = {'ts': _time.time(), 'data': _gp}
                except Exception:
                    pass

            _regen_tracker.done(key)
            _log_queue.put(f'__DONE__:{key}')

        except NoTransactionDataError:
            _log_queue.put(f'__ERROR__:no_data:{key}')

        except Exception as exc:
            import traceback
            _log_error(exc, traceback.format_exc())
            _log_queue.put('__ERROR__')

        finally:
            with _analysis_lock:
                _analysis_running = False
                _active_regen_key = None
            if key:
                _regen_tracker.clear_callback(key)
            try:
                from src_utils.utils import utils as _utils
                _utils._cc_confirm_hook = None
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True, name='analysis-worker').start()
    return jsonify({'status': 'started'})


@app.route('/api/analysis-stream')
def run_analysis_stream():
    """SSE endpoint: runs monthly analysis inline so thread + stream share the same invocation."""
    global _analysis_running, _active_regen_key
    month_sel = request.args.get('month', 'current')
    date_str  = request.args.get('date', '')

    with _analysis_lock:
        if _analysis_running:
            def _busy():
                yield 'data: __ERROR__:busy\n\n'
            return Response(_busy(), mimetype='text/event-stream',
                            headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
        _analysis_running = True

    local_q: queue.Queue = queue.Queue()

    def _worker():
        global _analysis_running, _active_regen_key
        _thread_log_queue.queue = local_q
        key = None
        try:
            from AppManager import AppManager, NoTransactionDataError
            from datetime import datetime
            from dateutil.relativedelta import relativedelta
            from src_utils.utils import utils as _utils
            import page_status as _ps
            _utils._cc_confirm_hook = _web_cc_confirm

            if month_sel == 'last':
                t = datetime.now() - relativedelta(months=1)
            elif month_sel == 'pick' and date_str:
                t = datetime.strptime(date_str, '%Y-%m-%d')
            else:
                t = datetime.now()

            key = t.strftime('%Y_%m')
            _active_regen_key = key
            _regen_tracker.init(key)
            _regen_tracker.set_callback(key, lambda pct: local_q.put(f'__PROGRESS__:{pct}'))

            result = AppManager(skip_parser=True).monthly_analysis(t=t, page_id=key)
            _monthly_data_cache[key] = {'ts': _time.time(), 'data': result}
            _ps.mark_generated(key)

            # Pre-warm global cache so the data endpoint returns instantly after __DONE__
            if 'global' not in _global_data_cache:
                try:
                    _gp = AppManager(skip_parser=True).get_global_data(t=t)
                    _global_data_cache['global'] = {'ts': _time.time(), 'data': _gp}
                except Exception:
                    pass

            _regen_tracker.done(key)
            local_q.put(f'__DONE__:{key}')
        except NoTransactionDataError:
            local_q.put(f'__ERROR__:no_data:{key}')
        except Exception as exc:
            import traceback
            _log_error(exc, traceback.format_exc())
            local_q.put('__ERROR__')
        finally:
            with _analysis_lock:
                _analysis_running = False
                _active_regen_key = None
            if key:
                _regen_tracker.clear_callback(key)
            try:
                from src_utils.utils import utils as _utils
                _utils._cc_confirm_hook = None
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True, name='analysis-stream-worker').start()

    def _generate():
        yield 'data: __CONNECTED__\n\n'
        while True:
            try:
                msg = local_q.get(timeout=25)
            except queue.Empty:
                yield 'data: \n\n'
                continue
            safe = msg.replace('\r\n', '↵').replace('\n', '↵').replace('\r', '↵')
            yield f'data: {safe}\n\n'
            if msg.startswith('__DONE__') or msg == '__ERROR__':
                break

    return Response(
        _generate(),
        mimetype='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


@app.route('/api/logs')
def log_stream():
    """Server-Sent Events endpoint — streams log lines as they arrive."""
    def _generate():
        yield "data: __CONNECTED__\n\n"
        while True:
            try:
                msg = _log_queue.get(timeout=20)
            except queue.Empty:
                yield "data: \n\n"   # keepalive ping
                continue

            # Newlines inside SSE data lines break the protocol — replace them
            safe = msg.replace('\r\n', '↵').replace('\n', '↵').replace('\r', '↵')
            yield f"data: {safe}\n\n"

            if msg.startswith('__DONE__') or msg.startswith('__ERROR__'):
                break

    return Response(
        _generate(),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
        },
    )


@app.route('/api/debug-logs')
def debug_log_stream():
    """Persistent SSE stream — replays rolling buffer then forwards new lines."""
    def _generate():
        sub_q: queue.Queue = queue.Queue()
        with _debug_lock:
            buffered = list(_debug_buffer)
            _debug_subscribers.append(sub_q)
        try:
            for line in buffered:
                safe = line.replace('\r\n', '↵').replace('\n', '↵').replace('\r', '↵')
                yield f'data: {safe}\n\n'
            while True:
                try:
                    msg = sub_q.get(timeout=25)
                except queue.Empty:
                    yield 'data: \n\n'
                    continue
                safe = msg.replace('\r\n', '↵').replace('\n', '↵').replace('\r', '↵')
                yield f'data: {safe}\n\n'
        finally:
            with _debug_lock:
                try:
                    _debug_subscribers.remove(sub_q)
                except ValueError:
                    pass

    return Response(
        _generate(),
        mimetype='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


@app.route('/api/analysis/respond', methods=['POST'])
def analysis_respond():
    """Receive the user's yes/no answer to a credit-card confirmation prompt."""
    global _cc_prompt_choice
    body = request.get_json() or {}
    _cc_prompt_choice = bool(body.get('choice', False))
    _cc_prompt_event.set()
    return jsonify({'ok': True})




def _not_generated_html(year: int, month: int, yyyy_mm: str) -> str:
    import calendar
    month_label = f"{calendar.month_name[month]} {year}"
    date_str    = f"{year}-{month:02d}-01"
    return f"""<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>BankDash — {month_label}</title>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{ font-family: 'Segoe UI', Arial, sans-serif; background: #f0faf5;
            min-height: 100vh; display: flex; align-items: center;
            justify-content: center; padding: 16px; }}
    .card {{ background: #fff; border-radius: 20px; padding: 28px 22px 22px;
             width: 100%; max-width: 460px;
             box-shadow: 0 4px 28px rgba(52,184,136,.13); }}

    /* header */
    .hdr {{ text-align: center; margin-bottom: 22px; }}
    .badge {{ display: inline-block; background: #d8f3dc; color: #2d6a4f;
              border-radius: 99px; padding: 4px 16px; font-size: .8em;
              font-weight: 600; margin-bottom: 10px; }}
    .hdr h2 {{ color: #1e2a4a; font-size: 1.15em; font-weight: 700; margin-bottom: 4px; }}
    .hdr p  {{ color: #6b8c7a; font-size: .84em; }}

    /* progress */
    .prog-wrap {{ margin-bottom: 18px; }}
    .prog-row {{ display: flex; justify-content: space-between; margin-bottom: 7px; }}
    .prog-label {{ font-size: .74em; color: #6b8c7a; }}
    .prog-pct   {{ font-size: .74em; font-weight: 700; color: #52b788; }}
    .prog-bar  {{ height: 7px; background: #d8f3dc; border-radius: 99px; overflow: hidden; }}
    .prog-fill {{ height: 100%;
                  background: linear-gradient(90deg, #74c69d 0%, #1e9d8b 50%, #34d9c3 75%, #1e9d8b 100%);
                  background-size: 200% auto;
                  border-radius: 99px; width: 0%; transition: width .4s ease;
                  animation: progShimmer 2s linear infinite; }}
    @keyframes progShimmer {{ to {{ background-position: -200% center; }} }}

    /* log panel */
    .log-panel {{ border: 1px solid #d8f3dc; border-radius: 12px; overflow: hidden; }}
    .log-hdr {{ background: #f0faf5; padding: 7px 12px; border-bottom: 1px solid #d8f3dc;
                display: flex; align-items: center; gap: 6px; }}
    .log-dot {{ width: 6px; height: 6px; border-radius: 50%; background: #52b788;
                flex-shrink: 0; animation: blink 1.2s ease-in-out infinite; }}
    @keyframes blink {{ 0%,100% {{ opacity:1; }} 50% {{ opacity:.15; }} }}
    .log-hdr-title {{ font-size: .7em; font-weight: 600; color: #52b788;
                      letter-spacing: .04em; text-transform: uppercase; flex: 1; }}
    .copy-btn {{ background: none; border: none; border-radius: 6px;
                 padding: 3px 5px; color: #52b788; cursor: pointer;
                 line-height: 1; transition: color .15s; }}
    .copy-btn:hover {{ color: #2d6a4f; }}
    .copy-btn.copied {{ color: #2d6a4f; }}
    .log-feed {{ max-height: 210px; overflow-y: auto; padding: 10px 12px;
                 display: flex; flex-direction: column; gap: 2px;
                 scrollbar-width: thin; scrollbar-color: #b7e4c7 transparent; }}
    .log-feed::-webkit-scrollbar {{ width: 3px; }}
    .log-feed::-webkit-scrollbar-thumb {{ background: #b7e4c7; border-radius: 2px; }}
    .log-line {{ font-size: .75em; font-family: 'Consolas','Courier New',monospace;
                 line-height: 1.55; color: #3d6b55; white-space: pre-wrap;
                 word-break: break-word; direction: ltr; text-align: left; }}
    .log-line.warn {{ color: #8a6200; }}
    .log-line.err  {{ color: #b83232; font-weight: 500; }}
    .log-line.done {{ color: #1e7a50; font-weight: 600; }}

    .back {{ text-align: center; margin-top: 18px; font-size: .8em; }}
    .back a {{ color: #52b788; text-decoration: none; }}
    .back a:hover {{ color: #1e9d8b; }}

    /* CC modal */
    .cc-overlay {{ position:fixed; inset:0; background:rgba(15,40,30,.45);
                   z-index:10000; display:flex; align-items:center; justify-content:center; }}
    .cc-modal  {{ background:#fff; border-radius:16px; padding:24px 22px;
                  max-width:400px; width:90%; box-shadow:0 12px 40px rgba(0,0,0,.18);
                  text-align:right; direction:rtl; }}
    .cc-title  {{ font-size:.95em; font-weight:700; color:#1e2a4a; margin-bottom:10px; }}
    .cc-body   {{ font-size:.82em; color:#5a7a6a; margin-bottom:14px; line-height:1.6; }}
    .cc-row    {{ display:flex; justify-content:space-between; padding:4px 0;
                  border-bottom:1px solid #edf5f0; font-size:.82em; }}
    .cc-row:last-child {{ border-bottom:none; }}
    .cc-lbl    {{ color:#8aad96; }}
    .cc-val    {{ font-weight:600; color:#1e2a4a; }}
    .cc-btns   {{ display:flex; gap:8px; justify-content:flex-end; margin-top:16px; }}
    .cc-btn    {{ border:none; border-radius:8px; padding:7px 20px; font-size:.85em;
                  font-weight:600; cursor:pointer; transition:background .15s; font-family:inherit; }}
    .cc-yes    {{ background:#52b788; color:#fff; }}
    .cc-yes:hover {{ background:#3da870; }}
    .cc-no     {{ background:#edf5f0; color:#4a7060; }}
    .cc-no:hover  {{ background:#d8f3dc; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="hdr">
      <div class="badge">{month_label}</div>
      <h2>מנתח נתונים</h2>
      <p>הניתוח החודשי מופעל אוטומטית, אנא המתן…</p>
    </div>

    <div class="prog-wrap">
      <div class="prog-row">
        <span class="prog-label">התקדמות</span>
        <span class="prog-pct" id="prog-pct">0%</span>
      </div>
      <div class="prog-bar"><div class="prog-fill" id="prog-fill"></div></div>
    </div>

    <div class="log-panel">
      <div class="log-hdr">
        <div class="log-dot" id="log-dot"></div>
        <span class="log-hdr-title">יומן אירועים</span>
        <button class="copy-btn" id="copy-btn" onclick="copyLog()" title="העתק לוג">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>
          </svg>
        </button>
      </div>
      <div class="log-feed" id="lf-feed"></div>
    </div>

    <div class="back"><a href="/">&#8592; חזרה לדף הראשי</a></div>
  </div>

  <div id="cc-overlay" class="cc-overlay" style="display:none">
    <div class="cc-modal">
      <div class="cc-title">עסקת אשראי זוהתה</div>
      <div class="cc-body">נמצאה עסקה שעשויה להיות חיוב כרטיס אשראי. האם לסווג אותה כ&quot;אשראי&quot;?</div>
      <div id="cc-rows"></div>
      <div class="cc-btns">
        <button class="cc-btn cc-no"  onclick="ccRespond(false)">לא — דלג</button>
        <button class="cc-btn cc-yes" onclick="ccRespond(true)">כן — אשר</button>
      </div>
    </div>
  </div>

  <script>
    /* ── progress ── */
    var _pct = 0, _done = false;
    var _ptimer = setInterval(function() {{
      if (_done) return;
      var step = _pct < 50 ? 1.5 : (_pct < 75 ? 0.5 : 0.15);
      _pct = Math.min(_pct + step, 89);
      _setPct(_pct);
    }}, 250);
    function _setPct(p) {{
      p = Math.min(Math.max(p, 0), 100);
      document.getElementById('prog-fill').style.width = p.toFixed(1) + '%';
      document.getElementById('prog-pct').textContent = Math.round(p) + '%';
    }}
    function _finishPct() {{
      _done = true; clearInterval(_ptimer); _setPct(100);
      var d = document.getElementById('log-dot');
      if (d) {{ d.style.animation = 'none'; d.style.background = '#52b788'; }}
    }}
    function _errorPct() {{
      _done = true; clearInterval(_ptimer);
      var d = document.getElementById('log-dot');
      if (d) {{ d.style.animation = 'none'; d.style.background = '#b83232'; }}
    }}

    /* ── log ── */
    function appendLog(text, cls) {{
      var feed = document.getElementById('lf-feed');
      if (!feed) return;
      var el = document.createElement('div');
      el.className = 'log-line' + (cls ? ' ' + cls : '');
      el.textContent = text;
      feed.appendChild(el);
      while (feed.children.length > 120) feed.removeChild(feed.firstChild);
      feed.scrollTop = feed.scrollHeight;
    }}

    /* ── CC modal ── */
    function showCCPrompt(tx) {{
      var labels = {{ID:'מזהה', Date:'תאריך', Name:'שם', Out:'סכום', Description:'תיאור'}};
      var html = '';
      ['Name','Date','Out','Description','ID'].forEach(function(k) {{
        if (tx[k] != null && tx[k] !== '' && tx[k] !== 'nan')
          html += '<div class="cc-row"><span class="cc-lbl">' + (labels[k]||k) + '</span>'
                + '<span class="cc-val">' + String(tx[k]).replace(/</g,'&lt;') + '</span></div>';
      }});
      document.getElementById('cc-rows').innerHTML = html;
      document.getElementById('cc-overlay').style.display = 'flex';
    }}
    function ccRespond(choice) {{
      document.getElementById('cc-overlay').style.display = 'none';
      fetch('/api/analysis/respond', {{method:'POST',
        headers:{{'Content-Type':'application/json'}},
        body: JSON.stringify({{choice: choice}})
      }}).catch(function(){{}});
    }}

    /* ── copy log ── */
    function copyLog() {{
      var lines = document.getElementById('lf-feed').querySelectorAll('.log-line');
      var text = Array.from(lines).map(function(l) {{ return l.textContent; }}).join('\n');
      var _copyIcon = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>';
      var _checkIcon = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>';
      navigator.clipboard.writeText(text).then(function() {{
        var btn = document.getElementById('copy-btn');
        btn.innerHTML = _checkIcon;
        btn.classList.add('copied');
        setTimeout(function() {{ btn.innerHTML = _copyIcon; btn.classList.remove('copied'); }}, 2000);
      }}).catch(function() {{
        var btn = document.getElementById('copy-btn');
        btn.textContent = '✕';
        setTimeout(function() {{ btn.innerHTML = _copyIcon; }}, 2000);
      }});
    }}

    /* ── stream ── */
    (function() {{
      var es = new EventSource('/api/analysis-stream?month=pick&date={date_str}');
      var _tid = setTimeout(function() {{
        if (es.readyState !== EventSource.CLOSED) {{
          es.close(); _errorPct();
          appendLog('✗ תם הזמן — נסה לרענן', 'err');
        }}
      }}, 300000);
      es.onmessage = function(e) {{
        if (!e.data || e.data === '__CONNECTED__') return;
        if (e.data.startsWith('__PROMPT_CC__:')) {{
          try {{ showCCPrompt(JSON.parse(e.data.slice(14))); }} catch(_) {{}}
          return;
        }}
        if (e.data.startsWith('__DONE__')) {{
          clearTimeout(_tid); es.close();
          _finishPct();
          appendLog('✓ הניתוח הסתיים — טוען…', 'done');
          setTimeout(function() {{ location.href = '/general/{yyyy_mm}'; }}, 1100);
          return;
        }}
        if (e.data === '__ERROR__') {{
          clearTimeout(_tid); es.close();
          _errorPct();
          appendLog('✗ שגיאה בניתוח', 'err');
          return;
        }}
        appendLog(e.data);
      }};
      es.onerror = function() {{
        if (es.readyState === EventSource.CLOSED) return;
        es.close(); _errorPct();
        appendLog('✗ חיבור נותק', 'err');
      }};
    }})();
  </script>
</body>
</html>"""


def _splash_html() -> str:
    return """<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
  <meta charset="UTF-8">
  <title>BankApp — טוען</title>
  <style>
    body { font-family: 'Segoe UI', Arial, sans-serif; background: #f4f6f9;
           display: flex; align-items: center; justify-content: center;
           min-height: 100vh; margin: 0; }
    .box { background: #fff; border-radius: 14px; padding: 48px 56px;
           text-align: center; box-shadow: 0 6px 20px rgba(0,0,0,.10); max-width: 440px; }
    h2   { color: #1e2a4a; margin-bottom: 12px; }
    p    { color: #888; font-size: .93em; margin-bottom: 32px; }
    .btn { background: #1e9d8b; color: #fff; border: none; border-radius: 10px;
           padding: 13px 36px; font-size: 1em; cursor: pointer; font-weight: 600; }
    .btn:hover { background: #178878; }
  </style>
</head>
<body>
  <div class="box">
    <h2>ברוך הבא ל-BankApp</h2>
    <p>טרם נוצר דשבורד. לחץ כדי להפעיל ניתוח עבור החודש הנוכחי.</p>
    <button class="btn" id="runBtn" onclick="runNow()">הפעל ניתוח</button>
    <p id="msg" style="margin-top:18px;color:#1e9d8b;display:none;">מעבד נתונים, אנא המתן…</p>
  </div>
  <script>
    function runNow() {
      document.getElementById('runBtn').disabled = true;
      document.getElementById('msg').style.display = 'block';
      fetch('/api/analysis', {method:'POST',
            headers:{'Content-Type':'application/json'},
            body: JSON.stringify({month:'current'})})
        .then(() => {
          var es = new EventSource('/api/logs');
          es.onmessage = function(e) {
            if (e.data.startsWith('__DONE__')) { es.close(); location.reload(); }
            if (e.data === '__ERROR__') { es.close(); alert('שגיאה בניתוח — בדוק את הטרמינל'); }
          };
        });
    }
  </script>
</body>
</html>"""


# ── File Organizer ────────────────────────────────────────────────────────────

_ORGANIZER_HTML = """<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
<meta charset="UTF-8"/><meta name="viewport" content="width=device-width, initial-scale=1.0"/>
<title>ארגונית קבצים</title>
<style>
:root{
  --navy:#1e2a4a;--teal:#1e9d8b;--teal-light:#e8f7f5;--teal-glow:rgba(30,157,139,.30);
  --white:#fff;--bg:#f4f6f9;--border:#eef0f6;--text-muted:#9aa3bb;
  --radius:14px;--radius-sm:8px;
}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Segoe UI',Arial,sans-serif;background:var(--bg);color:var(--navy);direction:rtl;display:flex;min-height:100vh}
.ham-btn{position:fixed;top:18px;right:18px;width:42px;height:42px;background:var(--white);border:1.5px solid var(--border);border-radius:10px;display:flex;align-items:center;justify-content:center;cursor:pointer;z-index:400;box-shadow:0 2px 10px rgba(0,0,0,.06);color:var(--navy);transition:background .15s,color .15s,border-color .15s}
.ham-btn:hover,.ham-btn.open{background:var(--teal);border-color:var(--teal);color:#fff}
.nav-overlay{position:fixed;inset:0;background:rgba(15,22,45,.26);z-index:390;opacity:0;pointer-events:none;transition:opacity .22s ease}
.nav-overlay.open{opacity:1;pointer-events:all}
.sidebar{position:fixed;top:0;right:0;height:100vh;width:230px;background:var(--white);z-index:395;transform:translate3d(100%,0,0);transition:transform .22s cubic-bezier(.4,0,.2,1);will-change:transform;box-shadow:-4px 0 24px rgba(0,0,0,.09);display:flex;flex-direction:column}
.sidebar.open{transform:translate3d(0,0,0)}
.sidebar-header{display:flex;align-items:center;padding:20px 20px 16px;border-bottom:1px solid var(--border);flex-shrink:0}
.sidebar-app-name{display:flex;align-items:center;gap:10px;text-decoration:none;font-size:.95em;font-weight:700;color:var(--navy)}
.sidebar-close-btn{margin-right:auto;background:none;border:none;cursor:pointer;font-size:1.1em;color:#555;padding:4px 6px;border-radius:6px;transition:background .12s,color .12s}
.sidebar-close-btn:hover{background:var(--teal-light);color:var(--teal)}
.sidebar-scroll{flex:1;overflow-y:auto;overflow-x:hidden;padding:8px 0 16px}
.sidebar-footer{padding:12px 16px;border-top:1px solid var(--border);flex-shrink:0}
.nav-restart-btn{width:100%;padding:8px 12px;border:1.5px dashed var(--border);border-radius:8px;background:none;color:var(--text-muted);font-size:.78em;font-weight:600;cursor:pointer;font-family:inherit;display:flex;align-items:center;gap:7px;justify-content:center;transition:background .15s,color .15s,border-color .15s}
.nav-restart-btn:hover{background:#fff3f3;color:#e53935;border-color:#e53935}
.nav-restart-btn:disabled{opacity:.5;cursor:default}
.app-version-badge{margin-top:8px;text-align:center;font-size:.72em;color:var(--text-muted);letter-spacing:.03em;opacity:.7;user-select:none}
.nav-item{display:flex;align-items:center;padding:10px 20px;text-decoration:none;color:#555;font-size:.875em;font-weight:500;transition:background .1s,color .1s;cursor:pointer;border:none;background:none;width:100%;text-align:right;position:relative;letter-spacing:.1px}
.nav-item::before{content:'';position:absolute;right:0;top:22%;height:56%;width:3px;border-radius:3px 0 0 3px;background:transparent;transition:background .1s}
.nav-item:hover{background:#e8f7f5;color:#1e9d8b}
.nav-item:hover::before{background:#1e9d8b}
.nav-item.active{color:#b8c0d0;cursor:default;pointer-events:none}
.nav-sep{height:1px;background:#eef0f6;margin:8px 16px}
.main{margin-right:0;flex:1;padding:72px 32px 60px;min-width:0;overflow-x:hidden}
.page-header{display:flex;align-items:center;justify-content:space-between;margin-bottom:24px}
.page-header h1{font-size:1.7em;font-weight:700}
.generated-label{font-size:.72em;color:var(--text-muted);white-space:nowrap}
.org-regen-fab{position:fixed;bottom:22px;right:18px;z-index:500}
.org-regen-btn{height:52px;padding:0 22px;background:var(--teal);color:#fff;border:none;border-radius:26px;font-size:.85em;font-weight:700;cursor:pointer;display:flex;align-items:center;gap:8px;box-shadow:0 4px 18px rgba(30,157,139,.45);white-space:nowrap;transition:box-shadow .2s,opacity .2s}
.org-regen-btn:hover{box-shadow:0 6px 24px rgba(30,157,139,.65)}
.org-regen-btn:disabled{opacity:.5;cursor:wait}
.org-regen-icon{font-size:1.6em;line-height:1;display:flex;align-items:center}
.org-regen-btn.running .org-regen-icon{display:none}
.org-regen-pct{font-size:.65em;font-weight:700;color:rgba(255,255,255,.9);display:none;line-height:1;margin-top:2px;letter-spacing:.02em}
.org-regen-btn.running .org-regen-pct{display:block}
@media(max-width:768px){.org-regen-fab{bottom:14px;right:14px}.org-regen-btn{width:52px;padding:0;border-radius:50%;justify-content:center}.org-regen-label{display:none}}
.debug-fab{position:fixed;bottom:88px;right:18px;width:42px;height:42px;border-radius:50%;background:#1e2a4a;color:#fff;font-size:.72em;font-family:monospace;font-weight:700;border:none;cursor:pointer;display:flex;align-items:center;justify-content:center;box-shadow:0 4px 14px rgba(0,0,0,.3);z-index:997;letter-spacing:-.5px}
.debug-fab:hover{filter:brightness(1.2)}
.debug-panel{position:fixed;bottom:138px;right:16px;width:480px;max-width:calc(100vw - 32px);height:340px;background:#12121f;border-radius:12px;box-shadow:0 8px 32px rgba(0,0,0,.55);z-index:996;display:none;flex-direction:column;overflow:hidden;font-family:monospace}
.debug-panel.open{display:flex}
.debug-hdr{display:flex;align-items:center;justify-content:space-between;padding:7px 12px;background:#0a0a18;color:#7ec8e3;font-size:.7em;font-weight:700;letter-spacing:.06em;flex-shrink:0;border-bottom:1px solid #222}
.debug-hdr-btns{display:flex;gap:5px}
.debug-hdr-btns button{background:none;border:1px solid #333;color:#888;border-radius:4px;padding:2px 8px;font-size:.9em;cursor:pointer;font-family:monospace}
.debug-hdr-btns button:hover{background:#1e1e2e;color:#eee}
.debug-feed{flex:1;overflow-y:auto;padding:6px 10px;font-size:.68em;line-height:1.55;color:#c8d8e4}
.debug-line{white-space:pre-wrap;word-break:break-all;padding:1px 0;border-bottom:1px solid #1a1a2a}
.debug-line.err{color:#ff6b6b}
.debug-line.warn{color:#ffa94d}
/* Alert panel */
.alert-panel{background:var(--white);border-radius:var(--radius);padding:20px 24px;margin-bottom:22px;box-shadow:0 2px 12px rgba(0,0,0,.07)}
.alert-section-title{font-size:.7em;font-weight:700;color:var(--text-muted);text-transform:uppercase;letter-spacing:.8px;margin-bottom:10px}
.alert-chips{display:flex;flex-wrap:wrap;gap:7px}
.alert-chip{display:inline-flex;align-items:center;gap:5px;padding:4px 11px;border-radius:20px;font-size:.77em;font-weight:600;cursor:default}
.chip-red{background:#fef2f2;color:#991b1b;border:1px solid #fecaca}
.chip-yellow{background:#fefce8;color:#854d0e;border:1px solid #fde68a}
.chip-blue{background:#eff6ff;color:#1e40af;border:1px solid #bfdbfe}
.chip-blue2{background:#f0f9ff;color:#0c4a6e;border:1px solid #bae6fd}
.all-good{display:flex;align-items:center;gap:10px;color:#166534;font-weight:700;font-size:.95em}
.all-good-icon{font-size:1.3em}
.all-good-sub{font-size:.8em;color:var(--text-muted);font-weight:400;margin-right:4px}
.older-toggle{background:none;border:none;color:var(--teal);font-size:.78em;font-weight:600;cursor:pointer;padding:10px 0 0;display:block;text-align:right}
.older-toggle:hover{text-decoration:underline}
.older-section{display:none;margin-top:12px;padding-top:12px;border-top:1px dashed var(--border)}
.older-section.open{display:block}
/* Heatmap */
.heatmap-section{background:var(--white);border-radius:var(--radius);padding:20px 24px;box-shadow:0 2px 12px rgba(0,0,0,.07);overflow-x:auto}
.hm-table{border-collapse:separate;border-spacing:3px}
.hm-th-wrap{height:90px;vertical-align:bottom;padding-bottom:4px;text-align:center}
.hm-th{writing-mode:vertical-rl;transform:rotate(180deg);font-size:.67em;font-weight:600;color:var(--navy);white-space:nowrap;display:inline-block}
.hm-label{text-align:right;padding-right:12px;font-size:.71em;color:var(--text-muted);font-weight:500;white-space:nowrap;vertical-align:middle}
.hm-label.recent{color:var(--navy);font-weight:700}
.hm-cell{width:20px;height:20px;border-radius:4px;position:relative;cursor:crosshair}
.hm-green{background:var(--teal)}
.hm-yellow{background:#f59e0b}
.hm-red{background:#ef4444}
.hm-blue2{background:#93c5fd}
.hm-gray{background:#e5e7eb}
.hm-darkgray{background:#9ca3af}
.hm-cell.has-problem::after{content:'';position:absolute;top:2px;left:2px;width:5px;height:5px;border-radius:50%;background:rgba(255,255,255,.85)}
.hm-divider-row td{border-top:2px solid var(--border);padding-top:5px}
.hm-tooltip{position:fixed;background:#1e2a4a;color:#e8edf5;padding:8px 12px;border-radius:9px;font-size:.72em;line-height:1.6;pointer-events:none;z-index:9999;display:none;max-width:230px;box-shadow:0 4px 20px rgba(0,0,0,.4)}
.hm-tip-label{font-weight:700;font-size:1.05em;margin-bottom:2px}
.hm-tip-status{opacity:.85}
.hm-tip-date{opacity:.6;font-size:.9em}
/* Bank coverage timeline */
.bank-timeline{background:var(--white);border-radius:var(--radius);padding:20px 24px;margin-bottom:22px;box-shadow:0 2px 12px rgba(0,0,0,.07)}
.bt-title{font-size:.7em;font-weight:700;color:var(--text-muted);text-transform:uppercase;letter-spacing:.8px;margin-bottom:14px}
.bt-chart{overflow-x:auto;padding-bottom:4px}
.bt-track{display:flex;align-items:center;gap:8px;margin-bottom:4px;min-width:max-content}
.bt-track-lbl{width:76px;flex-shrink:0;font-size:.72em;font-weight:600;color:var(--navy);text-align:right;white-space:nowrap}
.bt-cells{display:flex;gap:2px}
.bt-cell{width:14px;height:22px;border-radius:3px;flex-shrink:0;cursor:crosshair}
.bt-cell.covered{background:var(--teal)}
.bt-cell.warn{background:#f59e0b}
.bt-cell.gap{background:#ef4444}
.bt-cell.na{background:#e5e7eb;opacity:.4}
.bt-lbl-cell{width:14px;height:18px;flex-shrink:0;font-size:.55em;color:var(--text-muted);position:relative;overflow:visible}
.bt-lbl-cell span{position:absolute;left:50%;transform:translateX(-50%);white-space:nowrap;top:4px}
.bt-title-row{display:flex;align-items:center;gap:8px;margin-bottom:14px}
.bt-title-row .bt-title{margin-bottom:0}
.bt-info-btn{width:17px;height:17px;border-radius:50%;background:var(--text-muted);color:#fff;font-size:.65em;font-weight:700;border:none;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;flex-shrink:0;padding:0;line-height:1;position:relative}
.bt-info-btn:hover{background:var(--navy)}
.bt-info-popup{display:none;position:absolute;top:22px;right:0;background:#1e2a4a;color:#e8edf5;padding:13px 15px;border-radius:10px;font-size:.74em;line-height:1.7;z-index:1001;width:270px;box-shadow:0 6px 24px rgba(0,0,0,.45);white-space:normal;font-weight:400;text-align:right;cursor:default}
.bt-info-btn:hover .bt-info-popup,.bt-info-popup:hover{display:block}
.bt-info-popup b{color:#7ec8e3}
/* Legend collapsible */
.legend-toggle{background:none;border:none;color:var(--text-muted);font-size:.72em;cursor:pointer;padding:0;margin-top:16px;display:flex;align-items:center;gap:4px}
.legend-toggle:hover{color:var(--navy)}
.legend-body{display:none;margin-top:12px}
.legend-body.open{display:grid;grid-template-columns:repeat(auto-fit,minmax(290px,1fr));gap:8px 32px}
.legend-item{display:flex;align-items:center;gap:8px;font-size:.78em}
.legend-dot{width:10px;height:10px;border-radius:3px;flex-shrink:0}
.ld-green{background:#22c55e}.ld-yellow{background:#f59e0b}.ld-red{background:#ef4444}
.ld-blue2{background:#93c5fd}.ld-gray{background:#e5e7eb}.ld-darkgray{background:#9ca3af}
.legend-label{font-weight:600;color:var(--navy);white-space:nowrap}
.legend-sep{color:var(--text-muted);margin:0 2px}
.legend-desc{color:var(--text-muted)}
</style>
</head>
<body data-generated="<!--GENERATED_DATE-->">
<button class="ham-btn" id="ham-btn" onclick="toggleNav()" aria-label="תפריט">
  <svg width="18" height="14" viewBox="0 0 18 14" fill="none">
    <rect width="18" height="2" rx="1" fill="currentColor"/>
    <rect y="6" width="18" height="2" rx="1" fill="currentColor"/>
    <rect y="12" width="18" height="2" rx="1" fill="currentColor"/>
  </svg>
</button>
<div class="nav-overlay" id="nav-overlay" onclick="toggleNav()"></div>
<nav class="sidebar" id="sidebar">
  <div class="sidebar-header">
    <a class="sidebar-app-name" href="/" title="דף הבית">ניהול כספים</a>
    <button class="sidebar-close-btn" onclick="closeNav()" aria-label="סגור תפריט">✕</button>
  </div>
  <div class="sidebar-scroll" data-nav="organizer"></div>
  <div class="sidebar-footer">
    <button class="nav-restart-btn" onclick="restartServer(this)">
      <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 .49-4.5"/></svg>
      הפעל שרת מחדש
    </button>
    <div class="app-version-badge" id="app-version-badge-2">v—</div>
  </div>
</nav>
<script src="/nav.js"></script>

<div id="hm-tooltip" class="hm-tooltip"></div>

<div class="main">
  <div class="page-header">
    <h1>ארגונית קבצים</h1>
    <span class="generated-label" id="generated-label"></span>
  </div>

  <div class="alert-panel">
    <!--ALERT_CONTENT-->
    <button class="legend-toggle" onclick="toggleLegend(this)">▸ מקרא</button>
    <div class="legend-body" id="legend-body">
      <div class="legend-item"><span class="legend-dot ld-green"></span><span class="legend-label">מאומת / Bank</span><span class="legend-sep">&mdash;</span><span class="legend-desc">קובץ תקין ומאומת</span></div>
      <div class="legend-item"><span class="legend-dot ld-yellow"></span><span class="legend-label">לא מאומת / ללא עסקות</span><span class="legend-sep">&mdash;</span><span class="legend-desc">קובץ קיים אך לא מאומת</span></div>
      <div class="legend-item"><span class="legend-dot ld-red"></span><span class="legend-label">קובץ חסר — עם עסקה</span><span class="legend-sep">&mdash;</span><span class="legend-desc">קובץ נדרש (נמצאה עסקה), אך לא נמצא</span></div>
      <div class="legend-item"><span class="legend-dot ld-blue2"></span><span class="legend-label">אי-התאמת ערך</span><span class="legend-sep">&mdash;</span><span class="legend-desc">סכום לא תואם לקובץ</span></div>
      <div class="legend-item"><span class="legend-dot ld-darkgray"></span><span class="legend-label">לא רשום</span><span class="legend-sep">&mdash;</span><span class="legend-desc">לא רשום לתקופה זו, אין צורך בקובץ</span></div>
      <div class="legend-item"><span class="legend-dot ld-gray"></span><span class="legend-label">לא זמין</span><span class="legend-sep">&mdash;</span><span class="legend-desc">פורמט לא תקף לתאריך</span></div>
    </div>
  </div>

  <!--BANK_TIMELINE-->

  <div class="heatmap-section">
    <table class="hm-table">
      <thead><!--HM_HEADER--></thead>
      <tbody><!--HM_ROWS--></tbody>
    </table>
  </div>
</div>

<script>
function restartServer(btn){btn.disabled=true;btn.innerHTML='<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 .49-4.5"/></svg> מפעיל מחדש…';fetch('/api/restart',{method:'POST'}).catch(function(){}).finally(function(){var t=setInterval(function(){fetch('/').then(function(r){if(r.ok){clearInterval(t);location.reload();}}).catch(function(){});},800);});}
function openNav(){var s=document.getElementById('sidebar'),o=document.getElementById('nav-overlay'),b=document.getElementById('ham-btn');s.classList.add('open');o.classList.add('open');b.classList.add('open');}
function closeNav(){var s=document.getElementById('sidebar'),o=document.getElementById('nav-overlay'),b=document.getElementById('ham-btn');s.classList.remove('open');o.classList.remove('open');b.classList.remove('open');}
function toggleNav(){document.getElementById('sidebar').classList.contains('open')?closeNav():openNav();}
document.addEventListener('keydown',function(e){if(e.key==='Escape')closeNav();});
fetch('/api/version').then(function(r){return r.json();}).then(function(d){var b=document.getElementById('app-version-badge-2');if(b&&d.version)b.textContent='v'+d.version;}).catch(function(){});
(function(){
  var genLabel = document.getElementById('generated-label');
  if (genLabel && document.body.dataset.generated)
    genLabel.textContent = 'נוצר: ' + document.body.dataset.generated;
})();
function regenerate() {
  var btn = document.getElementById('regen-btn');
  var pct = document.getElementById('regen-pct');
  btn.disabled = true;
  btn.classList.add('running');
  pct.textContent = '0%';
  var es = new EventSource('/api/organizer/regenerate');
  es.onmessage = function(e) {
    if (e.data === 'done') { es.close(); location.reload(); }
    else if (e.data === 'error') { es.close(); location.reload(); }
    else { var p = parseInt(e.data); if (!isNaN(p)) pct.textContent = p + '%'; }
  };
  es.onerror = function() { es.close(); location.reload(); };
}
var _dbgEs = null;
function toggleDebugPanel() {
  var p = document.getElementById('debug-panel');
  if (!p) return;
  var open = p.classList.toggle('open');
  if (open && !_dbgEs) _startDebugStream();
}
function _startDebugStream() {
  if (_dbgEs) return;
  _dbgEs = new EventSource('/api/debug-logs');
  _dbgEs.onmessage = function(e) {
    if (!e.data || !e.data.trim()) return;
    var feed = document.getElementById('debug-feed');
    if (!feed) return;
    var d = document.createElement('div');
    d.className = 'debug-line' + (e.data.match(/error|Error|ERROR/) ? ' err' : e.data.match(/warn|Warn|WARN/) ? ' warn' : '');
    d.textContent = e.data;
    feed.appendChild(d);
    feed.scrollTop = feed.scrollHeight;
  };
  _dbgEs.onerror = function() {
    if (_dbgEs) { _dbgEs.close(); _dbgEs = null; }
    setTimeout(_startDebugStream, 4000);
  };
}
document.addEventListener('DOMContentLoaded', function() { _startDebugStream(); });
function clearDebugPanel() { var f=document.getElementById('debug-feed'); if(f) f.innerHTML=''; }
function copyDebugPanel() { var f=document.getElementById('debug-feed'); if(f) navigator.clipboard.writeText(f.innerText).catch(function(){}); }
function toggleOlder() {
  var s = document.getElementById('older-section');
  var b = document.getElementById('older-btn');
  if (!s) return;
  s.classList.toggle('open');
  b.textContent = s.classList.contains('open') ? '▾ הסתר בעיות ישנות' : '▸ הצג בעיות ישנות';
}
function toggleLegend(btn) {
  var b = document.getElementById('legend-body');
  if (!b) return;
  b.classList.toggle('open');
  btn.textContent = b.classList.contains('open') ? '▾ מקרא' : '▸ מקרא';
}
(function(){
  var tip = document.getElementById('hm-tooltip');
  if (!tip) return;
  document.querySelectorAll('.hm-cell[data-tip], .bt-cell[data-tip]').forEach(function(c) {
    c.addEventListener('mouseenter', function(e) {
      var parts = c.dataset.tip.split('|');
      tip.innerHTML = '<div class="hm-tip-label">' + (parts[0]||'') + '</div>'
        + '<div class="hm-tip-status">' + (parts[1]||'') + '</div>'
        + (parts[2] ? '<div class="hm-tip-date">' + parts[2] + '</div>' : '');
      tip.style.display = 'block';
      moveTip(e);
    });
    c.addEventListener('mousemove', moveTip);
    c.addEventListener('mouseleave', function() { tip.style.display = 'none'; });
  });
  function moveTip(e) {
    var x = e.clientX + 14, y = e.clientY - 10;
    if (x + 230 > window.innerWidth) x = e.clientX - 244;
    if (y + 80 > window.innerHeight) y = e.clientY - 90;
    tip.style.left = x + 'px';
    tip.style.top = y + 'px';
  }
})();
</script>
<div class="org-regen-fab">
  <button class="org-regen-btn" id="regen-btn" onclick="regenerate()" title="חשב מחדש">
    <span class="org-regen-icon">&#8635;</span>
    <span class="org-regen-label">חשב מחדש</span>
    <span class="org-regen-pct" id="regen-pct"></span>
  </button>
</div>
<button class="debug-fab" id="debug-fab" onclick="toggleDebugPanel()" title="App logs">&lt;/&gt;</button>
<div class="debug-panel" id="debug-panel">
  <div class="debug-hdr">
    <span>APP LOGS</span>
    <div class="debug-hdr-btns">
      <button onclick="clearDebugPanel()">clear</button>
      <button onclick="copyDebugPanel()">copy</button>
      <button onclick="toggleDebugPanel()">&#x2715;</button>
    </div>
  </div>
  <div class="debug-feed" id="debug-feed"></div>
</div>
</body>
</html>"""



def _organizer_splash() -> str:
    return """<!DOCTYPE html>
<html dir="rtl" lang="he">
<head>
  <meta charset="UTF-8">
  <title>ארגונית קבצים</title>
  <style>
    *{box-sizing:border-box;margin:0;padding:0}
    body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#f8f9fb;display:flex;align-items:center;justify-content:center;min-height:100vh;flex-direction:column;gap:18px}
    @keyframes sq-turn{0%,9.72%{transform:rotate(0);border-radius:17%;animation-timing-function:ease-in-out}17.36%{transform:rotate(45deg);border-radius:50%}25%,34.72%{transform:rotate(90deg);border-radius:17%;animation-timing-function:ease-in-out}42.36%{transform:rotate(135deg);border-radius:50%}50%,59.72%{transform:rotate(180deg);border-radius:17%;animation-timing-function:ease-in-out}67.36%{transform:rotate(225deg);border-radius:50%}75%,84.72%{transform:rotate(270deg);border-radius:17%;animation-timing-function:ease-in-out}92.36%{transform:rotate(315deg);border-radius:50%}100%{transform:rotate(360deg);border-radius:17%}}
    .spinner{width:44px;height:44px;background:linear-gradient(135deg,#3fd3bd,#1e9d8b 55%,#157a6c);border-radius:17%;box-shadow:0 0 26px rgba(30,157,139,.35);animation:sq-turn 3.6s infinite}
    .label{font-size:.95em;font-weight:600;color:#1a2744}
    .pct{font-size:1.8em;font-weight:700;color:#1e9d8b;min-width:4ch;text-align:center}
  </style>
</head>
<body>
  <div class="spinner"></div>
  <div class="label">מחשב נתונים\u2026</div>
  <div class="pct" id="pct">0%</div>
  <script>
    var es = new EventSource('/api/organizer/regenerate');
    es.onmessage = function(e) {
      if (e.data === 'done') { es.close(); location.reload(); }
      else if (e.data === 'error') { es.close(); }
      else { var p = parseInt(e.data); if (!isNaN(p)) document.getElementById('pct').textContent = p + '%'; }
    };
    es.onerror = function() { es.close(); location.reload(); };
  </script>
</body>
</html>"""


def _build_organizer_page(progress_callback=None):
    from html import escape as _esc
    sys.path.insert(0, _HERE)
    from src_utils.utils import utils as _utils
    from Constants import BANK_CARD_NUMBER

    try:
        df, color_coded_df = _utils.read_present_table(progress_callback=progress_callback)
    except Exception as exc:
        raise

    color_coded_df = color_coded_df.replace({1: 'Verified', 0: 'Not Verified'})

    untagged_cells = {}
    try:
        from Configurations.Formats import Formats
        from database import DataBase as _DB
        from datetime import datetime as _dt
        from pandas import isna as _pd_isna
        _untagged, _desc = _DB().get_untagged(table='BankTransactions')
        _TSEP = ' | '
        _DFMT = '%B, %Y'
        _DFMT_FULL = '%Y-%m-%d %H:%M:%S'
        _DLEN = 10
        _cells = []
        # a column replaced by a newer format of the same card is not flagged for the months after its last file
        _last_by_col = {}
        for _c in df.columns:
            _months = []
            for _i in df.index:
                try:
                    if not _pd_isna(df.at[_i, _c]):
                        _months.append(_dt.strptime(str(_i), _DFMT))
                except Exception:
                    continue
            if _months:
                _last_by_col[_c] = max(_months)
        _superseded = _utils._superseded_columns(_last_by_col)
        for col in df.columns:
            try:
                fmt_name, card_num_col = col.split(_TSEP)
            except Exception:
                continue
            card_names = Formats.FORMATS.get(fmt_name, {}).get('Transaction Names', {})
            if card_num_col in card_names:
                possible = set(card_names[card_num_col])
                for idx in df.index:
                    val = df.at[idx, col]
                    sts = color_coded_df.at[idx, col] if idx in color_coded_df.index and col in color_coded_df.columns else None
                    try:
                        row_date = _dt.strptime(str(idx), _DFMT)
                    except Exception:
                        continue
                    if col in _superseded and row_date > _last_by_col[col]:
                        continue
                    _cells.append(((idx, col), possible, val, sts, row_date, card_num_col))
        untagged_cells = _utils.match_missing_cells(_cells, _untagged, _desc, _DFMT_FULL, _DLEN)
    except Exception:
        pass

    cols = list(df.columns)
    # heatmap excludes bank columns (they have their own timeline)
    hm_cols = [c for c in cols if c.split(' | ')[-1] != BANK_CARD_NUMBER]

    # ── helpers ──────────────────────────────────────────────────────────────
    def _abbrev(col):
        parts = col.split(' | ')
        fmt, card = (parts[0], parts[1]) if len(parts) == 2 else (col, '')
        if card in ('Not_Relevant',):
            return 'Bank Range' if 'Date-Range' in fmt else 'Bank'
        c4 = card[-4:] if len(card) >= 4 else card
        if 'Leumi-Max'        in fmt: return f'Max {c4}'
        if 'American-Express' in fmt: return f'Amex {c4}'
        if 'Isra-Card-2026'   in fmt: return f'Isra26 {c4}'
        if 'Isra-Card'        in fmt: return f'Isra {c4}'
        if 'BeinLeumi-Bank'   in fmt: return f'Bank {c4}'
        if 'Cal'              in fmt: return f'Cal {c4}'
        return f'{fmt.split("-")[0][:5]} {c4}'

    def _classify(idx, col, value, status, is_date, card_num_col, date_str, cell_key):
        """Return (hm_class, status_label, is_problem, severity, tip_str)"""
        if 'Isra-Card-2026' in col:
            try:
                yr = str(idx).split(', ')[-1]
                if yr.isdigit() and int(yr) < 2026:
                    return 'hm-gray', 'N/A', False, 0, ''
            except Exception:
                pass
        if cell_key in untagged_cells:
            m = untagged_cells[cell_key]
            m_type = m[3] if len(m) > 3 else 'missing'
            m_name = str(m[2]) if len(m) > 2 and m[2] else '?'
            m_val  = str(m[1]) if len(m) > 1 and m[1] else '?'
            m_date = str(m[0])[:10] if m[0] else '?'
            if m_type == 'missing':
                tip = f'{_abbrev(col)}|✗ קובץ חסר ({m_name} ₪{m_val})|{m_date}'
                return 'hm-red', '✗ קובץ חסר', True, 3, tip
            else:
                tip = f'{_abbrev(col)}|⚠ אי-התאמה ({m_name} ₪{m_val})|{m_date}'
                return 'hm-blue2', '⚠ אי-התאמה', True, 2, tip
        if card_num_col == BANK_CARD_NUMBER and is_date:
            tip = f'{_abbrev(col)}|✓ Bank|{date_str}'
            return 'hm-green', 'Bank', False, 0, tip
        if status == 'Verified':
            tip = f'{_abbrev(col)}|✓ מאומת|{date_str}'
            return 'hm-green', '✓ מאומת', False, 0, tip
        if status == 'Not Verified' and card_num_col != BANK_CARD_NUMBER:
            tip = f'{_abbrev(col)}|⚠ לא מאומת|{date_str or "-"}'
            return 'hm-yellow', '⚠ לא מאומת', True, 2, tip
        if is_date and status != 'Not Verified':
            tip = f'{_abbrev(col)}|— ללא עסקאות|{date_str}'
            return 'hm-yellow', '— ללא עסקאות', True, 1, tip
        tip = f'{_abbrev(col)}|— לא רשום|-'
        return 'hm-darkgray', '— לא רשום', False, 0, tip

    # ── recency ───────────────────────────────────────────────────────────────
    from datetime import datetime as _dt2
    try:
        from dateutil.relativedelta import relativedelta as _rd
    except ImportError:
        class _rd:
            def __init__(self, months=0): self._m = months
            def __rsub__(self, other):
                import calendar
                m = other.month - self._m
                y = other.year + (m - 1) // 12
                m = (m - 1) % 12 + 1
                d = min(other.day, calendar.monthrange(y, m)[1])
                return other.replace(year=y, month=m, day=d)

    index_dates = {}
    for idx in df.index:
        try:
            index_dates[idx] = _dt2.strptime(str(idx), '%B, %Y')
        except Exception:
            index_dates[idx] = None

    valid_dates = [d for d in index_dates.values() if d]
    recent_cutoff = (max(valid_dates) - _rd(months=5)) if valid_dates else None

    # ── build chips + heatmap in one pass (reversed = recent first) ───────────
    CHIP_CLS = {'hm-red': 'chip-red', 'hm-yellow': 'chip-yellow',
                'hm-blue2': 'chip-blue2'}

    recent_chips = []   # [(severity, html)]
    older_chips  = []
    hm_row_parts = []   # [(is_recent, row_html)]

    index_list = list(df.index)
    for idx in reversed(index_list):
        idx_date = index_dates.get(idx)
        is_recent = bool(idx_date and recent_cutoff and idx_date >= recent_cutoff)
        lbl_cls = 'hm-label recent' if is_recent else 'hm-label'
        cells_html = f'<td class="{lbl_cls}">{_esc(str(idx))}</td>'

        for col in hm_cols:
            value    = df.at[idx, col]
            status   = color_coded_df.at[idx, col] if idx in color_coded_df.index and col in color_coded_df.columns else None
            is_date  = isinstance(value, str) and ('-' in value or '/' in value)
            card_num_col = col.split(' | ')[-1] if ' | ' in col else ''
            date_str = str(value)[:10] if is_date and isinstance(value, str) else (str(value) if value is not None else '')
            cell_key = (idx, col)

            hm_cls, lbl, is_problem, sev, tip = _classify(idx, col, value, status, is_date, card_num_col, date_str, cell_key)
            prob_cls = ' has-problem' if is_problem else ''
            safe_tip = tip.replace('"', '&quot;') if tip else ''
            cells_html += f'<td><div class="hm-cell {hm_cls}{prob_cls}" data-tip="{safe_tip}"></div></td>'

            if is_problem:
                abbrev = _abbrev(col)
                chip_cls = CHIP_CLS.get(hm_cls, 'chip-red')
                icon = '✗' if hm_cls == 'hm-red' else '⚠'
                chip_html = (f'<span class="alert-chip {chip_cls}" title="{_esc(tip.replace("|"," — "))}">'
                             f'{icon} {_esc(abbrev)} — {_esc(str(idx))}</span>')
                if is_recent:
                    recent_chips.append((sev, chip_html))
                else:
                    older_chips.append((sev, chip_html))

        hm_row_parts.append((is_recent, f'<tr>{cells_html}</tr>'))

    # sort chips by severity desc
    recent_chips.sort(key=lambda x: -x[0])
    older_chips.sort(key=lambda x: -x[0])

    # ── bank coverage timeline (from BankTransactions) ───────────────────────
    chrono_months = index_list  # oldest → newest

    # months that have at least one non-bank card file (gap detection)
    months_with_card_data = set()
    for _bidx in chrono_months:
        for _bcol in cols:
            if _bcol.split(' | ')[-1] == BANK_CARD_NUMBER:
                continue
            _bval = df.at[_bidx, _bcol] if _bidx in df.index and _bcol in df.columns else None
            if isinstance(_bval, str) and ('-' in _bval or '/' in _bval):
                months_with_card_data.add(_bidx)
                break

    # query actual bank coverage from BankTransactions table
    _bank_covered = {}  # 'YYYY-MM' → source_file_basename
    try:
        from database import DataBase as _DB_bt
        _bt_rows = _DB_bt().cursor.execute(
            "SELECT TO_CHAR(Date, 'YYYY-MM') AS ym, MAX(TRIM(Source_file)) AS sf "
            "FROM BankTransactions GROUP BY TO_CHAR(Date, 'YYYY-MM') ORDER BY ym"
        ).fetchall()
        for _r in _bt_rows:
            _ym, _sf = _r[0], (_r[1] or '')
            _bn = _sf.replace('\\', '/').split('/')[-1]
            _bank_covered[_ym] = _bn
    except Exception:
        pass

    # run sequential balance validation to detect months with missing transactions
    # balance is recorded once per day (last tx of the day); all txs in between accumulate
    _mismatch_details = {}  # 'YYYY-MM' → list of mismatch detail dicts
    try:
        from database import DataBase as _DB_val
        _val_rows = _DB_val().cursor.execute(
            "SELECT ID, Date, Out, Income, Balance, Name, Source_file "
            "FROM BankTransactions ORDER BY Date ASC, ID DESC"
        ).fetchall()
        _vbal = None        # running balance since last checkpoint
        _anchor = None      # last row that had a stored balance
        _span = []          # rows between anchor and current (no stored balance)
        for _vr in _val_rows:
            _vid, _vdate, _vout, _vinc, _vbs, _vname, _vsrc = _vr
            _vout_f = float(_vout or 0)
            _vinc_f = float(_vinc or 0)
            try:
                _vsb = float(str(_vbs).replace(',', '').strip()) if _vbs is not None else None
                _has_vbs = _vsb is not None and _vsb == _vsb  # excludes NaN
            except (TypeError, ValueError):
                _has_vbs = False
                _vsb = None
            _vdate_s = str(_vdate)[:10]
            _vym = str(_vdate)[:7]
            _vsrc_bn = (_vsrc or '').replace('\\', '/').split('/')[-1]
            _row = {'id': _vid, 'date': _vdate_s, 'name': str(_vname or ''),
                    'file': _vsrc_bn, 'out': _vout_f, 'income': _vinc_f}
            if _vbal is None:
                if _has_vbs:
                    _vbal = _vsb
                    _anchor = {**_row, 'balance': _vsb}
                    _span = []
            else:
                _vbal += _vinc_f - _vout_f
                if _has_vbs:
                    if abs(_vbal - _vsb) > 0.01:
                        _mismatch_details.setdefault(_vym, []).append({
                            'anchor': _anchor,
                            'span':   _span[:],
                            'current': {**_row, 'balance': _vsb},
                            'calc':   _vbal,
                            'stored': _vsb,
                            'diff':   _vsb - _vbal,
                        })
                    _vbal = _vsb
                    _anchor = {**_row, 'balance': _vsb}
                    _span = []
                else:
                    _span.append(_row)
    except Exception:
        pass
    _mismatch_months = set(_mismatch_details.keys())

    bank_timeline_html = ''
    if chrono_months:
        # year-label row
        lbl_cells = ''
        for _idx in chrono_months:
            try:
                _m = _dt2.strptime(str(_idx), '%B, %Y')
                lbl_cells += (f'<div class="bt-lbl-cell"><span>{_m.year}</span></div>'
                              if _m.month == 1 else '<div class="bt-lbl-cell"></div>')
            except Exception:
                lbl_cells += '<div class="bt-lbl-cell"></div>'

        cells_html = ''
        for _idx in chrono_months:
            try:
                _ym = _dt2.strptime(str(_idx), '%B, %Y').strftime('%Y-%m')
            except Exception:
                _ym = ''
            _covered = _ym in _bank_covered
            _has_card = _idx in months_with_card_data
            if _covered:
                _bn = _bank_covered[_ym]
                if _ym in _mismatch_months:
                    _tip = f'בנק לאומי|⚠ חוסר עסקאות אפשרי — {_esc(_bn[:35])}|{_esc(str(_idx))}'
                    _cls = 'bt-cell warn'
                    _idate = index_dates.get(_idx)
                    if _idate and recent_cutoff and _idate >= recent_cutoff:
                        _chip = (f'<span class="alert-chip chip-yellow">'
                                 f'⚠ אי-התאמה בנקאית — {_esc(str(_idx))}</span>')
                        recent_chips.append((3, _chip))
                else:
                    _tip = f'בנק לאומי|✓ מכוסה — {_esc(_bn[:35])}|{_esc(str(_idx))}'
                    _cls = 'bt-cell covered'
            elif _has_card:
                _tip = f'בנק לאומי|✗ ללא כיסוי בנק|{_esc(str(_idx))}'
                _cls = 'bt-cell gap'
                _idate = index_dates.get(_idx)
                if _idate and recent_cutoff and _idate >= recent_cutoff:
                    _chip = (f'<span class="alert-chip chip-red">'
                             f'✗ בנק לאומי — {_esc(str(_idx))}</span>')
                    recent_chips.append((4, _chip))
            else:
                _tip = f'בנק לאומי|— אין עסקאות|{_esc(str(_idx))}'
                _cls = 'bt-cell na'
            _dm = f' data-month="{_ym}"' if _cls == 'bt-cell warn' else ''
            cells_html += f'<div class="{_cls}" data-tip="{_tip}"{_dm}></div>'

        # re-sort chips after adding bank gaps
        recent_chips.sort(key=lambda x: -x[0])

        _info_popup = (
            '<div class="bt-info-popup">'
            '<b>כיצד מחושב הכיסוי?</b><br>'
            'הגרף מציג כיסוי לפי <b>עסקאות</b> שנמצאות בטבלת BankTransactions.<br><br>'
            '<b style="color:#22c55e">&#x2713; ירוק</b> — ייבאת קובץ בנק (FibiSave*.xls) '
            'לחודש זה; העמודה מציגה את שם הקובץ.<br>'
            '<b style="color:#f59e0b">&#x26A0; כתום</b> — יש עסקאות בנק אך '
            'נמצאה אי-התאמה בולנס — ייתכן שחסרות עסקאות.<br>'
            '<b style="color:#ef4444">&#x2717; אדום</b> — יש נתוני כרטיסים לחודש אך '
            'אין עסקאות בנק — קובץ לא יובא.<br>'
            '<b style="color:#9ca3af">&#x2014; אפור</b> — אין נתונים כלל לחודש זה.<br><br>'
            'עמודות ה-Bank וה-Bank Range הוסרו מהטבלה המרכזית כי לא היו מיוצגות שם כראוי '
            '— הגרף הזה מחליף אותן.'
            '</div>'
        )
        bank_timeline_html = (
            f'<div class="bank-timeline">'
            f'<div class="bt-title-row">'
            f'<span class="bt-title">כיסוי בנק לאומי</span>'
            f'<button class="bt-info-btn" tabindex="-1">i{_info_popup}</button>'
            f'</div>'
            f'<div class="bt-chart">'
            f'<div class="bt-track"><span class="bt-track-lbl"></span>'
            f'<div class="bt-cells">{lbl_cells}</div></div>'
            f'<div class="bt-track">'
            f'<span class="bt-track-lbl">עסקאות</span>'
            f'<div class="bt-cells">{cells_html}</div>'
            f'</div></div></div>'
        )
        if _mismatch_details:
            import json as _json
            _md_json = _json.dumps(_mismatch_details, ensure_ascii=False, default=str)
            bank_timeline_html += (
                '<style>'
                '#bt-detail{margin-top:10px;padding:14px 16px;background:#1a2540;'
                'border-radius:8px;border-left:3px solid #f59e0b;display:none;'
                'font-size:.82em;direction:rtl;text-align:right}'
                '#bt-detail.open{display:block}'
                '.btd-title{color:#f59e0b;font-weight:700;margin-bottom:8px;font-size:.95em}'
                '.btd-row{margin:3px 0;color:#cbd5e1;line-height:1.6}'
                '.btd-row b{color:#e2e8f0}'
                '.btd-val{font-family:monospace;color:#fbbf24}'
                '.btd-lbl{color:#94a3b8;font-size:.85em;margin:8px 0 2px}'
                '.btd-span-row{margin:2px 0 2px 1.2em;color:#94a3b8}'
                '.btd-span-row .btd-val{color:#cbd5e1}'
                '.btd-calc{margin-top:8px;padding-top:6px;border-top:1px solid #2d3748}'
                '.btd-sep{border:none;border-top:1px solid #374151;margin:12px 0}'
                '.btd-close{float:left;cursor:pointer;color:#64748b;font-size:1.1em;background:none;'
                'border:none;padding:0;line-height:1}'
                '.btd-close:hover{color:#94a3b8}'
                '</style>'
                '<div id="bt-detail" dir="rtl">'
                '<button class="btd-close" onclick="this.parentElement.classList.remove(\'open\')">✕</button>'
                '<div id="bt-detail-body"></div>'
                '</div>'
                f'<script>(function(){{'
                f'var DATA={_md_json};'
                'function esc(s){return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");}'
                'function famt(r){return r.income>0?"+ "+r.income.toFixed(2):r.out>0?"- "+r.out.toFixed(2):"0";}'
                'function frow(r,cls){'
                'var s=\'<div class="\'+cls+\'"><b>\'+esc(r.name)+\'</b>\';'
                's+=\' &nbsp;|&nbsp; \'+famt(r);'
                'if(r.balance!==undefined)s+=\' &nbsp;|&nbsp; יתרה: <span class="btd-val">\'+r.balance.toFixed(2)+\'</span>\';'
                's+=\' &nbsp;|&nbsp; ID: <span class="btd-val">\'+r.id+\'</span>\';'
                's+=\' &nbsp;|&nbsp; \'+esc(r.date);'
                's+=\' &nbsp;|&nbsp; <span class="btd-val">\'+esc(r.file)+\'</span></div>\';'
                'return s;}'
                'document.querySelectorAll(".bt-cell.warn").forEach(function(el){'
                'el.style.cursor="pointer";'
                'el.addEventListener("click",function(){'
                'var ym=el.getAttribute("data-month");'
                'var items=DATA[ym]||[];'
                'if(!items.length)return;'
                'var h=\'<div class="btd-title">⚠ אי-התאמה בבנק לאומי — \'+esc(ym)+\'</div>\';'
                'items.forEach(function(m,i){'
                'if(i>0)h+=\'<hr class="btd-sep">\';'
                'h+=\'<div class="btd-lbl">⚓ עוגן (יתרה ידועה אחרונה):</div>\';'
                'h+=frow(m.anchor,"btd-row");'
                'if(m.span&&m.span.length){'
                'h+=\'<div class="btd-lbl">עסקאות ביניים (\'+m.span.length+\'):</div>\';'
                'm.span.forEach(function(r){h+=frow(r,"btd-span-row");});'
                '}'
                'h+=\'<div class="btd-lbl">🔸 עסקה עם אי-התאמה:</div>\';'
                'h+=frow(m.current,"btd-row");'
                'h+=\'<div class="btd-calc">יתרה מחושבת: <span class="btd-val">\'+m.calc.toFixed(2)+\'</span>\';'
                'h+=\' &nbsp;&nbsp; יתרה רשומה: <span class="btd-val">\'+m.stored.toFixed(2)+\'</span>\';'
                'h+=\' &nbsp;&nbsp; הפרש: <span class="btd-val">\'+m.diff.toFixed(2)+\'</span></div>\';'
                '});'
                'document.getElementById("bt-detail-body").innerHTML=h;'
                'var panel=document.getElementById("bt-detail");'
                'panel.classList.add("open");'
                'panel.scrollIntoView({behavior:"smooth",block:"nearest"});'
                '});'
                '});'
                f'}})();</script>'
            )

    # ── alert content ─────────────────────────────────────────────────────────
    if not recent_chips and not older_chips:
        alert_content = ('<div class="all-good"><span class="all-good-icon">✓</span>'
                         'הכל תקין — כל הקבצים מאומתים'
                         '<span class="all-good-sub">(עדכון: <!--GENERATED_DATE-->)</span></div>')
    else:
        recent_html = ''.join(h for _, h in recent_chips)
        older_html  = ''.join(h for _, h in older_chips)
        alert_content = ''
        if recent_chips:
            alert_content += (f'<div class="alert-section-title">בעיות אחרונות (6 חודשים)</div>'
                              f'<div class="alert-chips">{recent_html}</div>')
        else:
            alert_content += ('<div class="all-good" style="margin-bottom:8px"><span class="all-good-icon">✓</span>'
                              'אין בעיות בחודשים האחרונים</div>')
        if older_chips:
            alert_content += (f'<button class="older-toggle" id="older-btn" onclick="toggleOlder()">'
                              f'▸ הצג בעיות ישנות</button>'
                              f'<div class="older-section" id="older-section">'
                              f'<div class="alert-chips">{older_html}</div></div>')

    # ── heatmap header ────────────────────────────────────────────────────────
    hm_header = '<tr><th></th>'
    for col in hm_cols:
        hm_header += f'<th class="hm-th-wrap"><div class="hm-th">{_esc(_abbrev(col))}</div></th>'
    hm_header += '</tr>'

    # ── heatmap rows (add divider between recent and older) ───────────────────
    hm_rows = ''
    prev_recent = None
    for is_recent, row_html in hm_row_parts:
        if prev_recent and not is_recent:
            row_html = row_html.replace('<tr>', '<tr class="hm-divider-row">', 1)
        hm_rows += row_html + '\n'
        prev_recent = is_recent

    from datetime import datetime as _now
    html = _ORGANIZER_HTML \
        .replace('<!--ALERT_CONTENT-->', alert_content) \
        .replace('<!--BANK_TIMELINE-->', bank_timeline_html) \
        .replace('<!--HM_HEADER-->', hm_header) \
        .replace('<!--HM_ROWS-->', hm_rows) \
        .replace('<!--GENERATED_DATE-->', _now.now().strftime('%d/%m/%Y %H:%M'))

    with open(ORGANIZER_HTML, 'w', encoding='utf-8') as _f:
        _f.write(html)

    return html



@app.route('/organizer')
def organizer_page():
    if os.path.exists(ORGANIZER_HTML):
        return send_file(ORGANIZER_HTML)
    return _organizer_splash()


@app.route('/api/organizer/regenerate')
def organizer_regenerate():
    import queue as _q

    pq = _q.Queue()

    def _run():
        try:
            # read_present_table drives 0-100 internally but only covers ~75% of
            # the total work; scale it to 0-75 so the remaining stages (HTML build,
            # file write, manifest) fill the rest of the bar accurately.
            def _scaled(p):
                pq.put(int(p * 0.75))

            deps, db_mtime = _capture_deps_and_run(
                lambda: _build_organizer_page(progress_callback=_scaled)
            )
            pq.put(88)   # HTML built and written to disk
            if os.path.exists(ORGANIZER_HTML):
                _save_manifest(ORGANIZER_HTML, deps, db_mtime)
            pq.put(95)   # manifest saved
            pq.put('done')
        except Exception as exc:
            pq.put(f'error:{exc}')

    threading.Thread(target=_run, daemon=True).start()

    def _generate():
        while True:
            val = pq.get()
            if val == 'done':
                yield 'data: 100\n\n'
                yield 'data: done\n\n'
                break
            elif isinstance(val, str) and val.startswith('error:'):
                yield 'data: error\n\n'
                break
            else:
                yield f'data: {val}\n\n'

    return Response(
        _generate(),
        mimetype='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


# ── Tagger routes ─────────────────────────────────────────────────────────────

@app.route('/tagger')
def tagger_page():
    if os.path.exists(TAGGER_HTML):
        return send_file(TAGGER_HTML)
    return "Tagger page not found", 404


@app.route('/api/tagger/untagged')
def tagger_untagged():
    from database import DataBase
    try:
        db    = DataBase()
        rows  = db.get_untagged_recent(limit=2000)
        total = db.count_untagged_total()
        return jsonify({'ok': True, 'items': rows, 'total': total})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/tagger/tagged')
def tagger_tagged():
    from database import DataBase
    try:
        rows = DataBase().get_recently_tagged(limit=30)
        return jsonify({'ok': True, 'items': rows})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/tagger/high-value')
def tagger_high_value():
    from database import DataBase
    try:
        threshold = float(request.args.get('threshold', 500))
        rows = DataBase().get_high_value_untagged(threshold=threshold)
        return jsonify({'ok': True, 'items': rows})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/tagger/auto-tag', methods=['POST'])
def tagger_auto_tag():
    """Manually trigger the same auto_tagger.json rule pass that normally runs
    after a file import, and report back what (if anything) got tagged."""
    from src_utils.utils import utils as _utils
    try:
        tagged = _utils.tagger_refresh()
        return jsonify({'ok': True, 'tagged': tagged})
    except Exception as e:
        import traceback
        print(f'[tagger] auto-tag pass failed: {e}\n{traceback.format_exc()}')
        return jsonify({'ok': False, 'error': str(e)})


# The project dir is read-only on Vercel (/var/task) — writes must go to the
# /tmp copy set up earlier (see the `if os.getenv('VERCEL')` block above),
# same as _Paths.AUTO_TAGGER_JSON. Writing to the raw project-dir path here
# raised "OSError: [Errno 30] Read-only file system" on every tag-all-by-name
# / save-rule / remap call in production — the single-transaction tag it
# follows had already committed by then, so the DB write silently succeeded
# while the request still came back as a failure.
_AT_PATH = os.path.join(_TMP_PERSONAL, 'auto_tagger.json') if os.getenv('VERCEL') \
    else os.path.join(_PROJECT_DIR, 'personal information', 'auto_tagger.json')

# Same read-only-on-Vercel reasoning as _AT_PATH above, for categories.json.
_CATEGORIES_JSON_PATH = os.path.join(_TMP_PERSONAL, 'categories.json') if os.getenv('VERCEL') \
    else os.path.join(_PROJECT_DIR, 'personal information', 'categories.json')

def _read_at() -> dict:
    import json as _j
    if os.path.exists(_AT_PATH):
        with open(_AT_PATH, encoding='utf-8-sig') as _f:
            return _j.load(_f)
    return {}

def _write_at(d: dict):
    import json as _j
    with open(_AT_PATH, 'w', encoding='utf-8') as _f:
        _j.dump(d, _f, ensure_ascii=False)


def _apply_tag_kind(db, table, tx_id, category, kind, explicit=True):
    """Record the expense type chosen in the tagger for an apartment category; never fails the tagging itself."""
    import housing_project_service as _hps
    try:
        _hps.apply_tag_kind(db, table, tx_id, category, kind, explicit)
    except Exception as e:
        print(f'[tagger] expense type of {table}#{tx_id} was not saved: {e}')


@app.route('/api/tagger/apartment-categories')
def tagger_apartment_categories():
    """{categories: [names]} — the categories for which the tagger offers "extra expense / part of the value"."""
    import housing_project_service as _hps
    from database import DataBase
    try:
        return jsonify({'ok': True, 'categories': sorted(_hps.apartment_categories(DataBase()))})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/tagger/tag', methods=['POST'])
def tagger_tag():
    """Tag a single transaction by id."""
    from database import DataBase
    body    = request.get_json() or {}
    table   = (body.get('table')    or '').strip()
    id_     = body.get('id')
    cat     = (body.get('category') or '').strip()
    is_auto = bool(body.get('auto', False))

    description = (body.get('description') or '').strip()
    kind = body.get('kind')          # for an apartment category: 'price' (went into its value) or 'cost' (extra expense)

    if not table or id_ is None or not cat:
        return jsonify({'ok': False, 'error': 'missing fields'})
    if table not in ('CardTransactions', 'BankTransactions'):
        return jsonify({'ok': False, 'error': 'invalid table'})
    try:
        DataBase().set_category_ui(table, int(id_), cat, is_auto=is_auto)
        if description:
            DataBase().set_transaction_description(description, table, int(id_))
        _apply_tag_kind(DataBase(), table, int(id_), cat, kind, explicit='kind' in body)
        return jsonify({'ok': True})
    except Exception as e:
        import traceback
        print(f'[tagger] tag failed for {table}#{id_} -> "{cat}": {e}\n{traceback.format_exc()}')
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/tagger/tag-all-by-name', methods=['POST'])
def tagger_tag_all_by_name():
    """Tag every untagged transaction matching name (across both tables) and save json rule."""
    from database import DataBase
    body = request.get_json() or {}
    name = (body.get('name') or '').strip()
    cat  = (body.get('category') or '').strip()
    if not name or not cat:
        return jsonify({'ok': False, 'error': 'missing fields'})
    try:
        db    = DataBase()
        rows  = db.get_untagged_recent(limit=5000)
        count = 0
        for row in rows:
            if row['name'] == name:
                db.set_category_ui(row['table_name'], row['id'], cat, is_auto=False)
                _apply_tag_kind(db, row['table_name'], row['id'], cat, body.get('kind'), explicit='kind' in body)
                count += 1
        # Save rule to auto_tagger.json
        at = _read_at()
        at[name] = cat
        _write_at(at)
        return jsonify({'ok': True, 'tagged': count})
    except Exception as e:
        import traceback
        print(f'[tagger] tag-all-by-name failed for "{name}" -> "{cat}": {e}\n{traceback.format_exc()}')
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/tagger/name-rule')
def tagger_name_rule():
    """Return the auto_tagger.json entry for a given name."""
    name = (request.args.get('name') or '').strip()
    if not name:
        return jsonify({'ok': False, 'error': 'missing name'})
    try:
        at     = _read_at()
        in_dict = name in at
        rule   = at.get(name)          # None / "No Match" / category string
        return jsonify({'ok': True, 'in_dict': in_dict, 'rule': rule})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/tagger/save-rule', methods=['POST'])
def tagger_save_rule():
    """Force-save a name→rule pair to auto_tagger.json (rule = category or 'No Match')."""
    body = request.get_json() or {}
    name = (body.get('name') or '').strip()
    rule = body.get('rule')           # None / "No Match" / category string
    if not name:
        return jsonify({'ok': False, 'error': 'missing name'})
    try:
        at = _read_at()
        at[name] = rule
        _write_at(at)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/tagger/categories')
def tagger_categories():
    import json as _json
    try:
        cats_path = _CATEGORIES_JSON_PATH
        with open(cats_path, encoding='utf-8-sig') as f:
            cats = _json.load(f)
        db = None
        try:
            from database import DataBase
            db = DataBase()
            usage = db.count_category_usages()
        except Exception:
            usage = {}
        result = [{'name': c, 'count': usage.get(c, 0)} for c in cats]
        result.sort(key=lambda x: -x['count'])
        return jsonify({'ok': True, 'categories': result})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/tagger/card-colors')
def tagger_card_colors():
    """Return {card_id: hex_color}, matching the same palette assignment used
    for card_color_dict in the monthly/general analysis charts, so a card's
    color stays consistent across the whole app."""
    try:
        from database import DataBase
        from Constants import Local
        card_ids = DataBase().get_card_ids()
        color_list = Local.Colors[:len(card_ids)]
        colors = {str(cid): color for cid, color in zip(card_ids, color_list)}
        return jsonify({'ok': True, 'colors': colors})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/tagger/categories/add', methods=['POST'])
def tagger_categories_add():
    import json as _json
    body = request.get_json() or {}
    name = (body.get('name') or '').strip()
    if not name:
        return jsonify({'ok': False, 'error': 'missing name'})
    try:
        cats_path = _CATEGORIES_JSON_PATH
        with open(cats_path, encoding='utf-8-sig') as f:
            cats = _json.load(f)
        if name in cats:
            return jsonify({'ok': False, 'error': 'category already exists'})
        cats.append(name)
        with open(cats_path, 'w', encoding='utf-8') as f:
            _json.dump(cats, f, ensure_ascii=False, indent=2)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


def _reserved_categories():
    """Category names the app's own logic compares against: they can be neither renamed nor merged away."""
    from Constants import ReservedNames, INVESTMENT_CATEGORY
    return {
        'NotCategorized',
        ReservedNames.EXCLUDED_CATEGORY,
        ReservedNames.FILLER_CATEGORY,
        ReservedNames.CASH_FILLER_CATEGORY,
        ReservedNames.WHITDRAWAL_CATEGORY,
        ReservedNames.CC_CHARGE_CATEGORY_NAME,
        INVESTMENT_CATEGORY,
    }


def _merge_categories(frm, into):
    """Fold category `frm` into the existing category `into`: every transaction, split and housing-project tag
    moves to `into`, auto-tag rules pointing at `frm` are redirected, `frm` leaves categories.json and its
    cached analysis page is dropped. Returns {'counts', 'rules_remapped'}; raises ValueError with a Hebrew
    message when the merge is not allowed."""
    import json as _json
    from database import DataBase

    frm, into = (frm or '').strip(), (into or '').strip()
    if not frm or not into:
        raise ValueError('חסרים שמות קטגוריות')
    if frm == into:
        raise ValueError('אי אפשר לאחד קטגוריה עם עצמה')
    reserved = _reserved_categories()
    if frm in reserved or into in reserved:
        raise ValueError('לא ניתן לאחד קטגוריה שמורה')
    with open(_CATEGORIES_JSON_PATH, encoding='utf-8-sig') as f:
        cats = _json.load(f)
    if frm not in cats or into not in cats:
        raise ValueError('אחת הקטגוריות לא נמצאה')
    old_slug = _build_slug_map(cats, 'cat').get(frm) or _make_slug('cat', frm)

    db = DataBase()
    counts = db.replace_category(frm=frm, to=into)
    db.commit_changes()

    with open(_CATEGORIES_JSON_PATH, 'w', encoding='utf-8') as f:
        _json.dump([c for c in cats if c != frm], f, ensure_ascii=False, indent=2)

    at = _read_at()
    remapped = 0
    for rule_name, rule_cat in list(at.items()):
        if rule_cat == frm:
            at[rule_name] = into
            remapped += 1
    if remapped:
        _write_at(at)

    for ext in ('.html', '.manifest.json'):
        stale = os.path.join(CATEGORY_ANALYSIS_DIR, old_slug + ext)
        try:
            if os.path.exists(stale):
                os.remove(stale)
        except Exception:
            pass
    _monthly_data_cache.clear()
    _global_data_cache.clear()
    return {'counts': counts, 'rules_remapped': remapped}


@app.route('/api/tagger/categories/merge', methods=['POST'])
def tagger_categories_merge():
    """Merge category `from` into the existing category `into` (see _merge_categories)."""
    body = request.get_json() or {}
    try:
        return jsonify({'ok': True, **_merge_categories(body.get('from'), body.get('into'))})
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)})
    except Exception as e:
        import traceback
        print(f'[tagger] category merge failed: {e}\n{traceback.format_exc()}')
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/tagger/categories/rename', methods=['POST'])
def tagger_categories_rename():
    """Rename a category everywhere: every transaction table, categories.json,
    any auto_tagger.json rule pointing at it, and the stale cached analysis
    page for its old slug. Reserved category names the app's own logic
    depends on (NotCategorized, credit-card-charge, investment, withdrawal,
    excluded, filler) can't be renamed — doing so would silently break the
    string comparisons that drive that logic elsewhere in the app."""
    import json as _json
    from Constants import ReservedNames, INVESTMENT_CATEGORY
    from database import DataBase

    RESERVED = {
        'NotCategorized',
        ReservedNames.EXCLUDED_CATEGORY,
        ReservedNames.FILLER_CATEGORY,
        ReservedNames.CASH_FILLER_CATEGORY,
        ReservedNames.WHITDRAWAL_CATEGORY,
        ReservedNames.CC_CHARGE_CATEGORY_NAME,
        INVESTMENT_CATEGORY,
    }

    body = request.get_json() or {}
    old  = (body.get('old') or '').strip()
    new  = (body.get('new') or '').strip()
    if not old or not new:
        return jsonify({'ok': False, 'error': 'missing fields'})
    if old == new:
        return jsonify({'ok': False, 'error': 'השם החדש זהה לשם הקיים'})
    if old in RESERVED or new in RESERVED:
        return jsonify({'ok': False, 'error': 'לא ניתן לשנות שם לקטגוריה זו'})

    cats_path = _CATEGORIES_JSON_PATH
    try:
        with open(cats_path, encoding='utf-8-sig') as f:
            cats = _json.load(f)
        if old not in cats:
            return jsonify({'ok': False, 'error': 'הקטגוריה לא נמצאה'})
        if new in cats:
            return jsonify({'ok': False, 'error': 'שם הקטגוריה כבר קיים'})

        # Slug of the OLD name, computed against the list that still contains
        # it, so a name that only collides with another via slugification
        # still resolves to the exact cached file that's actually on disk.
        old_slug = _build_slug_map(cats, 'cat').get(old) or _make_slug('cat', old)

        # 1. Every table that stores a Category value.
        counts = DataBase().replace_category(frm=old, to=new)
        DataBase().commit_changes()

        # 2. Master category list.
        cats = [new if c == old else c for c in cats]
        with open(cats_path, 'w', encoding='utf-8') as f:
            _json.dump(cats, f, ensure_ascii=False, indent=2)

        # 3. Auto-tag rules pointing at the old name.
        at = _read_at()
        remapped_rules = 0
        for rule_name, rule_cat in list(at.items()):
            if rule_cat == old:
                at[rule_name] = new
                remapped_rules += 1
        if remapped_rules:
            _write_at(at)

        # 4. Stale cached analysis page for the old name/slug.
        for ext in ('.html', '.manifest.json'):
            stale = os.path.join(CATEGORY_ANALYSIS_DIR, old_slug + ext)
            try:
                if os.path.exists(stale):
                    os.remove(stale)
            except Exception:
                pass

        # 5. Cached monthly/global payloads still keyed by the old name.
        _monthly_data_cache.clear()
        _global_data_cache.clear()

        return jsonify({'ok': True, 'counts': counts, 'rules_remapped': remapped_rules})
    except Exception as e:
        import traceback
        print(f'[tagger] category rename failed "{old}" -> "{new}": {e}\n{traceback.format_exc()}')
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/tagger/rules')
def tagger_rules():
    """Return all auto_tagger.json entries that map to a real category (not null/No Match),
    with count of auto-tagged transactions per name."""
    from database import DataBase
    try:
        at    = _read_at()
        db    = DataBase()
        usage = db.count_auto_tagged_per_name()
        rules = [
            {'name': name, 'category': cat, 'count': usage.get(name, 0)}
            for name, cat in at.items()
            if cat and cat != 'No Match'
        ]
        rules.sort(key=lambda x: -x['count'])
        return jsonify({'ok': True, 'rules': rules})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/tagger/rules/remap', methods=['POST'])
def tagger_rules_remap():
    """Change category for a business-name rule: update auto_tagger.json + all auto-tagged rows."""
    import json as _json
    from database import DataBase
    body    = request.get_json() or {}
    name    = (body.get('name')         or '').strip()
    new_cat = (body.get('new_category') or '').strip()
    if not name or not new_cat:
        return jsonify({'ok': False, 'error': 'missing fields'})
    cats_path = _CATEGORIES_JSON_PATH
    try:
        with open(cats_path, encoding='utf-8-sig') as f:
            cats = _json.load(f)
        if new_cat not in cats:
            return jsonify({'ok': False, 'error': 'category not found'})
        at = _read_at()
        at[name] = new_cat
        _write_at(at)
        updated = DataBase().remap_auto_tagged(name, new_cat)
        return jsonify({'ok': True, 'updated': updated})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/tagger/search-tagged')
def tagger_search_tagged():
    """Search tagged transactions by name (partial match) or exact numeric ID."""
    from database import DataBase
    q = (request.args.get('q') or '').strip()
    if not q:
        return jsonify({'ok': False, 'error': 'missing query'})
    try:
        rows = DataBase().search_tagged(q)
        return jsonify({'ok': True, 'items': rows})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


# ── Files routes ──────────────────────────────────────────────────────────────

if os.getenv('VERCEL'):  # Vercel: /var/task is read-only; use /tmp
    _INPUT_FOLDER    = '/tmp/ShmuelFamiliy_Inputs'
    _VERIFIED_FOLDER = '/tmp/Verified_ShmuelFamiliy_Inputs'
else:
    _INPUT_FOLDER    = os.path.join(_PROJECT_DIR, 'ShmuelFamiliy_Inputs')
    _VERIFIED_FOLDER = os.path.join(_PROJECT_DIR, 'Verified_ShmuelFamiliy_Inputs')
# Archived copies replaced by an updated file wait here (never deleted automatically)
_TRASH_FOLDER = ('/tmp/' if os.getenv('VERCEL') else _PROJECT_DIR + os.sep) + 'Trash_ShmuelFamiliy_Inputs'
_INSERT_LOCK = threading.Lock()  # prevent concurrent parses


def _finish_insert():
    """After rows were inserted/updated: match ATM withdrawals and auto-tag the new rows."""
    from src_utils.utils import utils
    utils.handle_withdrawals()
    utils.handle_direct_bank_withdrawals()
    utils.tagger_refresh()


def _is_card_format(fmt):
    from Configurations.Formats import Formats, Context_class
    return Formats.FORMATS.get(fmt, {}).get('Context') == Context_class.Card


import file_update_service as _file_update
from routes.file_update_routes import file_update_bp, init as _file_update_init
app.register_blueprint(file_update_bp)
_file_update_init(_file_update.Folders(_INPUT_FOLDER, _VERIFIED_FOLDER, _TRASH_FOLDER), _INSERT_LOCK, _finish_insert)


@app.route('/files')
def files_page():
    if os.path.exists(FILES_HTML):
        return send_file(FILES_HTML)
    return 'Files page not found', 404


@app.route('/api/files/scan')
def files_scan():
    """Scan the input folder and classify files as recognized / unrecognized."""
    import builtins as _bt
    try:
        import sys as _sys
        if _HERE not in _sys.path:
            _sys.path.insert(0, _HERE)

        _orig_input = _bt.input
        _bt.input = lambda *a, **k: '1'
        try:
            from Parser import Parser
            from database import DataBase
            parser = Parser.getInstance(newInstance=True)
        finally:
            _bt.input = _orig_input

        recognized   = []
        unrecognized = []

        import shutil as _shutil

        # Pre-load all known filenames from the DB so we don't rely solely on
        # the parser (which can't open locked files).
        _db_known = {}   # fname -> format
        _conn = None
        try:
            _conn = _pg_conn()
            for _row in _conn.execute("SELECT File_Name, Format FROM File"):
                _db_known[_row[0]] = _row[1]
        except Exception:
            pass
        finally:
            if _conn is not None:
                _conn.close()

        if os.path.isdir(_INPUT_FOLDER):
            for fname in sorted(os.listdir(_INPUT_FOLDER)):
                fpath = os.path.join(_INPUT_FOLDER, fname)
                if not os.path.isfile(fpath):
                    continue

                # ── Already in DB? ────────────────────────────────────────
                db_fmt = _db_known.get(fname)
                if db_fmt and _is_card_format(db_fmt):
                    # Same name as a stored credit-card statement: an identical archived copy is just
                    # cleaned up; anything else is a newer download of that statement and waits for the
                    # user's decision (compare -> update / replace) instead of being discarded.
                    state = _file_update.check_input_copy(fname, db_fmt, _file_update.Folders(
                        _INPUT_FOLDER, _VERIFIED_FOLDER, _TRASH_FOLDER))
                    if state == 'same':
                        try:
                            os.remove(fpath)
                            continue
                        except OSError:
                            pass       # still locked — show it below
                    recognized.append({'name': fname, 'format': db_fmt, 'is_new': False,
                                       'update': state != 'same', 'copy': state})
                    continue
                if db_fmt:
                    # File was previously processed. Try to move it to Verified.
                    dst_dir  = os.path.join(_VERIFIED_FOLDER, db_fmt)
                    dst_file = os.path.join(dst_dir, fname)
                    try:
                        os.makedirs(dst_dir, exist_ok=True)
                        if os.path.isfile(dst_file):
                            # Already at destination — previous move copied but couldn't
                            # delete the source (file was open).  Remove the source now.
                            os.remove(fpath)
                        else:
                            _shutil.move(fpath, dst_file)
                        continue   # cleaned up — don't show in list
                    except Exception:
                        pass       # still locked — show as "already exists"
                    recognized.append({'name': fname, 'format': db_fmt, 'is_new': False})
                    continue

                # ── Not in DB — use parser to identify ────────────────────
                fmt = parser.name_to_type.get(fname)
                if fmt:
                    recognized.append({'name': fname, 'format': fmt, 'is_new': True})
                else:
                    reasons = parser.diagnose_identification(fname)
                    details = '; '.join(
                        f'{f}: {r}' for f, r in reasons if r != 'matched'
                    ) or None
                    unrecognized.append({'name': fname, 'details': details})

        return jsonify({'ok': True, 'recognized': recognized, 'unrecognized': unrecognized})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/files/insert', methods=['POST'])
def files_insert():
    """Parse and insert a single file — runs in background thread; logs stream via /api/logs."""
    body     = request.get_json() or {}
    filename = (body.get('filename') or '').strip()
    if not filename:
        return jsonify({'ok': False, 'error': 'missing filename'})

    if not _INSERT_LOCK.acquire(blocking=False):
        return jsonify({'ok': False, 'error': 'כבר מתבצע עיבוד, נסה שוב בעוד רגע'})

    # Drain stale messages from any previous run
    while not _log_queue.empty():
        try:
            _log_queue.get_nowait()
        except queue.Empty:
            break

    def _worker():
        import builtins as _bt
        _orig_input = _bt.input
        _bt.input = lambda *a, **k: '1'
        try:
            import sys as _sys
            if _HERE not in _sys.path:
                _sys.path.insert(0, _HERE)

            from Parser import Parser
            from Context import Context
            from Configurations.Formats import Formats, Context_class
            from Card import Card
            from Bank import Bank
            from database import DataBase
            from src_utils.utils import utils

            # Reuse the Parser instance from the last scan — re-identifying files
            # from scratch can fail if the target file is transiently locked.
            parser = Parser.getInstance()
            fmt = parser.name_to_type.get(filename)
            if not fmt:
                parser = Parser.getInstance(newInstance=True)
                fmt = parser.name_to_type.get(filename)
            if not fmt:
                reasons = parser.diagnose_identification(filename)
                details = '; '.join(
                    f'{f}: {r}' for f, r in reasons if r != 'matched'
                ) or 'לא ניתן לאבחן'
                utils.log(f'קובץ לא מזוהה: {filename} — {details}', 'error')
                _log_queue.put(f'__ERROR__:קובץ לא מזוהה — {details}')
                return

            fmt_data   = Formats.FORMATS[fmt]
            class_type = fmt_data['Context']

            context = Context()
            Context.counter = 0

            if class_type == Context_class.Bank:
                context.setFile(Bank(filename, fmt_data))
            elif class_type == Context_class.Card:
                context.setFile(Card(filename, fmt_data))
            else:
                utils.log('סוג קובץ לא נתמך', 'error')
                _log_queue.put('__ERROR__:סוג קובץ לא נתמך')
                return

            if class_type == Context_class.Card:
                # the same card and month already stored under another name -> let the user compare/update
                try:
                    conflict = _file_update.find_identity_conflict(DataBase(), _file_update.read_new_file, filename, fmt)
                except Exception:
                    conflict = None
                if conflict:
                    _log_queue.put(f"__CONFLICT__:{conflict['name']}")
                    return

            Context.counter += 1
            success = context.render()

            if success:
                _finish_insert()

            _log_queue.put(f'__DONE__:{filename}' if success else '__ERROR__:העיבוד נכשל')

        except Exception as e:
            import traceback
            _log_error(e, traceback.format_exc())
            _log_queue.put(f'__ERROR__:{str(e)[:200] or type(e).__name__}')
        finally:
            _bt.input = _orig_input
            _INSERT_LOCK.release()

    threading.Thread(target=_worker, daemon=True, name='insert-worker').start()
    return jsonify({'status': 'started', 'filename': filename})


@app.route('/api/files/insert-all', methods=['POST'])
def files_insert_all():
    """Parse and insert all NEW (unprocessed) files from the input folder."""
    import builtins as _bt
    if not _INSERT_LOCK.acquire(blocking=False):
        return jsonify({'ok': False, 'error': 'כבר מתבצע עיבוד, נסה שוב בעוד רגע'})

    try:
        import sys as _sys
        if _HERE not in _sys.path:
            _sys.path.insert(0, _HERE)

        _orig_input = _bt.input
        _bt.input = lambda *a, **k: '1'
        try:
            from Parser import Parser
            from Context import Context
            from Configurations.Formats import Formats, Context_class
            from Card import Card
            from Bank import Bank
            from database import DataBase
            from src_utils.utils import utils

            parser = Parser.getInstance()
            results = []

            context = Context()
            Context.counter = 0

            for fname in list(parser.names):   # parser.names = new files only
                fmt      = parser.name_to_type.get(fname)
                if not fmt:
                    results.append({'filename': fname, 'ok': False, 'error': 'unrecognized'})
                    continue
                fmt_data   = Formats.FORMATS[fmt]
                class_type = fmt_data['Context']

                if class_type == Context_class.Bank:
                    context.setFile(Bank(fname, fmt_data))
                elif class_type == Context_class.Card:
                    context.setFile(Card(fname, fmt_data))
                else:
                    results.append({'filename': fname, 'ok': False, 'error': 'unsupported type'})
                    continue

                if class_type == Context_class.Card:
                    try:
                        conflict = _file_update.find_identity_conflict(DataBase(), _file_update.read_new_file, fname, fmt)
                    except Exception:
                        conflict = None
                    if conflict:
                        results.append({'filename': fname, 'ok': False,
                                        'error': f"קיים כבר קובץ לאותו כרטיס וחודש: {conflict['name']} — השתמשו בהשוואה ועדכון"})
                        continue

                Context.counter += 1
                try:
                    ok = context.render()
                    results.append({'filename': fname, 'ok': ok, 'format': fmt})
                except Exception as ex:
                    results.append({'filename': fname, 'ok': False, 'error': str(ex)})

            if any(r['ok'] for r in results):
                _finish_insert()

            return jsonify({'ok': True, 'results': results})
        finally:
            _bt.input = _orig_input
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})
    finally:
        _INSERT_LOCK.release()


@app.route('/api/files/upload', methods=['POST'])
def files_upload():
    """Accept a file upload and save it to the input folder."""
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify({'ok': False, 'error': 'no file'})
    fname = os.path.basename(f.filename)
    # Strip characters invalid on Windows/most filesystems; keep Hebrew/Unicode intact
    fname = _re.sub(r'[<>:"|?*\x00-\x1f]', '_', fname).strip(' .')
    if not fname:
        return jsonify({'ok': False, 'error': 'invalid filename'})
    try:
        os.makedirs(_INPUT_FOLDER, exist_ok=True)
        dest = os.path.join(_INPUT_FOLDER, fname)
        f.save(dest)
    except OSError as e:
        return jsonify({'ok': False, 'error': f'שגיאה בשמירת הקובץ: {e}'})
    return jsonify({'ok': True, 'filename': fname})


@app.route('/api/files/db-files')
def files_db_list():
    """Return all rows from the File table (files already in the database)."""
    conn = None
    try:
        try:
            from database import DataBase as _DBU
            _history = _file_update.group_history(_DBU().get_file_update_history())
        except Exception:
            _history = {}
        conn = _pg_conn()
        rows = conn.execute('''
            SELECT File_Name, Format, Card_Number, Date,
                   New_Transactions, Transaction_count, Last_update,
                   Updated_At, Update_Kind, Update_Added, Update_Changed, Update_Removed
            FROM File
            ORDER BY Date DESC, Last_update DESC
        ''').fetchall()

        files = []
        total_tx = 0
        for r in rows:
            card = r['card_number']
            if not card or str(card).lower() in ('not_relevant', 'none', ''):
                card = None
            files.append({
                'name':             r['file_name'],
                'format':           r['format'],
                'card':             card,
                'date':             str(r['date'] or '')[:10],
                'new_transactions': r['new_transactions'] or 0,
                'transaction_count': r['transaction_count'] or 0,
                'last_update':      str(r['last_update'] or '')[:10],
                'history': _history.get(f"{r['format']}|{r['card_number']}|{str(r['date'])[:10]}", []),
                'updated': ({'at': str(r['updated_at'])[:16].replace('T', ' '), 'kind': r['update_kind'],
                             'added': r['update_added'] or 0, 'changed': r['update_changed'] or 0,
                             'removed': r['update_removed'] or 0} if r['updated_at'] else None),
            })
            total_tx += r['transaction_count'] or 0

        return jsonify({'ok': True, 'files': files, 'total_transactions': total_tx})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})
    finally:
        if conn is not None:
            conn.close()


@app.route('/api/transactions/split-info')
def tx_split_info():
    """Return original transaction details + its splits."""
    tbl = (request.args.get('table') or '').strip()
    oid = request.args.get('id', type=int)
    if tbl not in ('BankTransactions', 'CardTransactions') or oid is None:
        return jsonify({'ok': False, 'error': 'invalid table or id'})
    conn = None
    try:
        conn = _pg_conn()
        # Fetch original row
        if tbl == 'BankTransactions':
            row = conn.execute(
                'SELECT ID, Name, Category, Description, Out, Income, Date FROM BankTransactions WHERE ID=%s', (oid,)
            ).fetchone()
            if not row:
                return jsonify({'ok': False, 'error': 'not found'})
            amount = float(row['income'] or 0) - float(row['out'] or 0)
            orig = {'id': row['id'], 'name': row['name'], 'category': row['category'] or '',
                    'description': row['description'] or '', 'amount': amount,
                    'date': str(row['date'] or '')[:10]}
        else:
            row = conn.execute(
                'SELECT ID, Name, Category, Description, Transaction_Value, Executed_Date FROM CardTransactions WHERE ID=%s', (oid,)
            ).fetchone()
            if not row:
                return jsonify({'ok': False, 'error': 'not found'})
            orig = {'id': row['id'], 'name': row['name'], 'category': row['category'] or '',
                    'description': row['description'] or '',
                    'amount': float(row['transaction_value'] or 0),
                    'date': str(row['executed_date'] or '')[:10]}
        # Fetch splits
        splits_rows = conn.execute(
            'SELECT ID, Amount, Description, Category FROM TransactionSplits WHERE Original_Table=%s AND Original_ID=%s ORDER BY ID',
            (tbl, oid)
        ).fetchall()
        splits = [{'id': r['id'], 'amount': float(r['amount']),
                   'description': r['description'] or '', 'category': r['category']} for r in splits_rows]
        return jsonify({'ok': True, 'original': orig, 'splits': splits})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})
    finally:
        if conn is not None:
            conn.close()


def _regen_month_for_tx(tbl: str, tx_id: int) -> None:
    """
    Background helper: look up the transaction date, then regenerate the
    monthly HTML so split changes are reflected on the next page load.
    """
    conn = None
    try:
        col  = 'Date' if tbl == 'BankTransactions' else 'Executed_Date'
        conn = _pg_conn()
        row  = conn.execute(f'SELECT {col} FROM {tbl} WHERE ID=%s', (tx_id,)).fetchone()
        if not row or not row[0]:
            return
        from datetime import datetime as _dt2
        t = _dt2.strptime(str(row[0])[:10], '%Y-%m-%d')
        from AppManager import AppManager as _AM
        _AM(skip_parser=True).general_analysis(t=t)
    except Exception as _e:
        print(f'[split regen] {_e}')
    finally:
        if conn is not None:
            conn.close()


@app.route('/api/transactions/split', methods=['POST'])
def tx_split_create():
    """Create split rows for a transaction."""
    body   = request.get_json(force=True) or {}
    tbl    = (body.get('table') or '').strip()
    tx_id  = body.get('id')
    splits = body.get('splits') or []
    if tbl not in ('BankTransactions', 'CardTransactions') or not tx_id or len(splits) < 2:
        return jsonify({'ok': False, 'error': 'invalid request'})
    # Validate each split
    for s in splits:
        if not s.get('category') or not s.get('amount') or float(s['amount']) <= 0:
            return jsonify({'ok': False, 'error': 'each split needs amount > 0 and category'})
    try:
        from database import DataBase as _DB3
        db = _DB3()
        # Make sure not already split
        existing = db.get_splits_for_transaction(tbl, int(tx_id))
        if existing:
            return jsonify({'ok': False, 'error': 'transaction is already split'})
        created_ids = db.create_splits(tbl, int(tx_id), splits)
        db.commit_changes()
        result_splits = [{'split_id': sid, 'amount': float(splits[i]['amount']),
                          'description': splits[i].get('description', ''),
                          'category': splits[i]['category']}
                         for i, sid in enumerate(created_ids)]
        # Regenerate the monthly HTML in the background so the split is
        # visible on next page load without a manual analysis run.
        threading.Thread(target=_regen_month_for_tx, args=(tbl, int(tx_id)),
                         daemon=True, name='split-regen').start()
        return jsonify({'ok': True, 'splits': result_splits})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/transactions/revert-split', methods=['POST'])
def tx_split_revert():
    """Remove all splits for a transaction, restoring the original."""
    body = request.get_json(force=True) or {}
    tbl  = (body.get('table') or '').strip()
    oid  = body.get('id')
    if tbl not in ('BankTransactions', 'CardTransactions') or oid is None:
        return jsonify({'ok': False, 'error': 'invalid table or id'})
    try:
        from database import DataBase as _DB4
        db = _DB4()
        deleted = db.revert_splits(tbl, int(oid))
        db.commit_changes()
        # Regenerate the monthly HTML so the revert is visible on next page load.
        threading.Thread(target=_regen_month_for_tx, args=(tbl, int(oid)),
                         daemon=True, name='revert-regen').start()
        return jsonify({'ok': True, 'deleted': deleted})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/files/delete', methods=['POST'])
def files_delete():
    """Delete a file entry and all its transactions from the database."""
    body = request.get_json(force=True) or {}
    name = (body.get('name') or '').strip()
    fmt  = (body.get('format') or '').strip()
    card = (body.get('card') or '').strip()
    if not name or not fmt:
        return jsonify({'ok': False, 'error': 'missing name or format'})
    try:
        from database import DataBase as _DB2
        db = _DB2()
        if not card:
            row = db.cursor.execute(
                'SELECT Card_Number FROM File WHERE File_Name = %s AND Format = %s',
                (name, fmt)
            ).fetchone()
            if row:
                card = row[0] or ''
        db.drop_file(name, fmt, card)
        db.commit_changes()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


BILLS_HTML = os.path.join(_HERE, 'html', 'Bills.html')

# ── Bills tracker routes ───────────────────────────────────────────────────────

@app.route('/bills')
def bills_page():
    try:
        from database import DataBase
        DataBase().ensure_bill_tables()
    except Exception:
        pass
    if os.path.exists(BILLS_HTML):
        return send_file(BILLS_HTML)
    return "Bills page not found", 404


@app.route('/api/bills/types', methods=['GET', 'POST'])
def api_bills_types():
    from database import DataBase
    try:
        db = DataBase()
        if request.method == 'GET':
            return jsonify({'ok': True, 'types': db.get_bill_types()})
        body = request.get_json(force=True) or {}
        name  = (body.get('name')  or '').strip()
        color = (body.get('color') or '#1e9d8b').strip()
        if not name:
            return jsonify({'ok': False, 'error': 'Name required'})
        group = (body.get('group') or '').strip()
        tid = db.add_bill_type(name, color, group)
        db.commit_changes()
        return jsonify({'ok': True, 'id': tid})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/bills/types/<int:type_id>', methods=['PUT', 'DELETE'])
def api_bills_type(type_id):
    from database import DataBase
    try:
        db = DataBase()
        if request.method == 'PUT':
            body  = request.get_json(force=True) or {}
            name  = (body.get('name')  or '').strip()
            color = (body.get('color') or '#1e9d8b').strip()
            group = (body.get('group') or '').strip()
            if not name:
                return jsonify({'ok': False, 'error': 'Name required'})
            db.update_bill_type(type_id, name, color, group)
            db.commit_changes()
            return jsonify({'ok': True})
        db.delete_bill_type(type_id)
        db.commit_changes()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/bills/entries', methods=['GET', 'POST'])
def api_bills_entries():
    from database import DataBase
    try:
        db = DataBase()
        if request.method == 'GET':
            return jsonify({'ok': True, 'entries': db.get_bill_entries()})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})
    body = request.get_json(force=True) or {}
    try:
        overlap = db.check_bill_entry_overlap(
            int(body['bill_type_id']), body['start_month'], body['end_month']
        )
        if overlap:
            return jsonify({'ok': False, 'error': overlap})
        # is_filler is derived, never trusted from the client — a bar is only
        # ever "real" (colored) once it actually has a matched transaction.
        eid = db.add_bill_entry(
            bill_type_id      = int(body['bill_type_id']),
            start_month       = body['start_month'],
            end_month         = body['end_month'],
            transaction_table = body.get('transaction_table'),
            transaction_id    = body.get('transaction_id'),
            amount            = body.get('amount'),
            note              = body.get('note', ''),
            is_filler         = body.get('transaction_id') is None,
        )
        if eid is None:
            # A concurrent request already created an entry for this exact span.
            return jsonify({'ok': False, 'error': 'רשומה עם אותו טווח חודשים כבר קיימת'})
        db.commit_changes()
        return jsonify({'ok': True, 'id': eid})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/bills/entries/<int:entry_id>', methods=['PUT', 'DELETE'])
def api_bills_entry(entry_id):
    from database import DataBase
    try:
        db = DataBase()
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})
    if request.method == 'DELETE':
        try:
            db.delete_bill_entry(entry_id)
            db.commit_changes()
            return jsonify({'ok': True})
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)})
    body = request.get_json(force=True) or {}
    try:
        current = db.cursor.execute(
            "SELECT BillType_ID, Transaction_Table, Transaction_ID, Amount, Note, "
            "Secondary_Transaction_Table, Secondary_Transaction_ID, Start_Month, End_Month "
            "FROM BillEntries WHERE ID=%s", (entry_id,)
        ).fetchone()
        if not current:
            return jsonify({'ok': False, 'error': 'רשומה לא נמצאה'})

        # A field's absence from the request body means "leave it alone", not
        # "clear it" — editing just the note or dragging the dates must not
        # silently detach an already-linked transaction (and its amount).
        transaction_table = body['transaction_table'] if 'transaction_table' in body else current[1]
        transaction_id    = body['transaction_id']    if 'transaction_id'    in body else current[2]
        amount            = body['amount']            if 'amount'            in body else current[3]
        note              = body['note']              if 'note'             in body else current[4]
        sec_table = body['secondary_transaction_table'] if 'secondary_transaction_table' in body else current[5]
        sec_id    = body['secondary_transaction_id']    if 'secondary_transaction_id'    in body else current[6]
        # The only rule for the secondary transaction: it can't exist without a
        # primary one. If the primary is being cleared (or was never set),
        # silently drop the secondary too rather than erroring out.
        if transaction_id is None:
            sec_table, sec_id = None, None
        # is_filler is derived here, never trusted from the client — a bar is
        # only ever "real" (colored) when it actually has a matched
        # transaction; setting a price/note alone can't flip it.
        is_filler = transaction_id is None

        # Only re-check neighbour overlap when the entry is actually being moved.
        # If Start/End month are unchanged, the entry already legitimately holds
        # that span — linking/unlinking a transaction or editing note/amount
        # must not be blocked by some other entry that already overlaps it.
        span_unchanged = (str(body['start_month']) == str(current[7])
                          and str(body['end_month']) == str(current[8]))
        if not span_unchanged:
            overlap = db.check_bill_entry_overlap(
                current[0], body['start_month'], body['end_month'], exclude_id=entry_id
            )
            if overlap:
                return jsonify({'ok': False, 'error': overlap})

        db.update_bill_entry(
            entry_id,
            start_month       = body['start_month'],
            end_month         = body['end_month'],
            note              = note,
            transaction_table = transaction_table,
            transaction_id    = transaction_id,
            amount            = amount,
            is_filler         = is_filler,
            secondary_transaction_table = sec_table,
            secondary_transaction_id    = sec_id,
        )
        db.commit_changes()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


# ── Timeline (housing panel) routes ─────────────────────────────────────────

# Palette for new timeline categories — picked to sit alongside the seeded
# blue/amber/purple and the app's teal/navy. Once exhausted, _tl_pick_color
# generates further hues on the same saturation/lightness band.
TIMELINE_COLOR_PALETTE = (
    '#1e9d8b', '#ec4899', '#10b981', '#0ea5e9',
    '#f97316', '#6366f1', '#84cc16', '#ef4444',
)


def _tl_pick_color(used_colors):
    import colorsys
    used = {c.lower() for c in used_colors}
    for c in TIMELINE_COLOR_PALETTE:
        if c not in used:
            return c
    # Golden-angle hue walk keeps generated colours well apart.
    for i in range(1, 360):
        h = (i * 137.508) % 360 / 360.0
        r, g, b = colorsys.hls_to_rgb(h, 0.55, 0.70)
        c = '#%02x%02x%02x' % (int(r * 255), int(g * 255), int(b * 255))
        if c not in used:
            return c
    return '#1e9d8b'


def _tl_next_color(db):
    return _tl_pick_color(c['color'] for c in db.get_timeline_categories())


@app.route('/api/timeline/categories', methods=['GET', 'POST'])
def api_timeline_categories():
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_timeline_tables()
        if request.method == 'GET':
            include_deleted = request.args.get('include_deleted') == '1'
            return jsonify({
                'ok': True,
                'categories': db.get_timeline_categories(include_deleted=include_deleted),
                'next_color': _tl_next_color(db),
            })
        body  = request.get_json(force=True) or {}
        label = (body.get('label') or '').strip()
        if not label:
            return jsonify({'ok': False, 'error': 'נא להזין שם קטגוריה'})
        if len(label) > 30:
            return jsonify({'ok': False, 'error': 'שם הקטגוריה ארוך מדי'})
        for c in db.get_timeline_categories(include_deleted=True):
            if c['label'] == label:
                if c['deleted']:
                    return jsonify({'ok': False, 'error': 'קטגוריה בשם זה נמחקה — ניתן לשחזר אותה ברשימת הפריטים שנמחקו'})
                return jsonify({'ok': False, 'error': 'קטגוריה בשם זה כבר קיימת'})
        key = 'cat_' + _secrets.token_hex(4)
        color = _tl_next_color(db)
        db.add_timeline_category(key, label, color)
        db.commit_changes()
        return jsonify({'ok': True, 'key': key, 'color': color})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/timeline/categories/<key>', methods=['DELETE'])
def api_timeline_category_delete(key):
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_timeline_tables()
        if key in db.TIMELINE_PROTECTED_CATEGORIES:
            return jsonify({'ok': False, 'error': 'לא ניתן למחוק קטגוריה זו'})
        if not db.timeline_category_exists(key):
            return jsonify({'ok': False, 'error': 'קטגוריה לא נמצאה'})
        db.delete_timeline_category(key)
        db.commit_changes()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/timeline/categories/<key>/restore', methods=['POST'])
def api_timeline_category_restore(key):
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_timeline_tables()
        if not db.timeline_category_exists(key, active_only=False):
            return jsonify({'ok': False, 'error': 'קטגוריה לא נמצאה'})
        db.restore_timeline_category(key)
        db.commit_changes()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/timeline/deleted', methods=['GET'])
def api_timeline_deleted():
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_timeline_tables()
        cats = [c for c in db.get_timeline_categories(include_deleted=True) if c['deleted']]
        return jsonify({'ok': True, 'categories': cats, 'events': db.get_deleted_timeline_events()})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/timeline/events/<int:event_id>/restore', methods=['POST'])
def api_timeline_event_restore(event_id):
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_timeline_tables()
        db.restore_timeline_event(event_id)
        db.commit_changes()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/timeline/events', methods=['GET', 'POST'])
def api_timeline_events():
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_timeline_tables()
        if request.method == 'GET':
            category = (request.args.get('category') or '').strip()
            if category and not db.timeline_category_exists(category):
                return jsonify({'ok': False, 'error': 'Invalid category'})
            if not category:
                category = None
            return jsonify({'ok': True, 'events': db.get_timeline_events(category=category)})
        body     = request.get_json(force=True) or {}
        name     = (body.get('name') or '').strip()
        date     = (body.get('event_date') or '').strip()
        color    = (body.get('color') or '#1e9d8b').strip()
        desc     = (body.get('description') or '').strip()
        category = (body.get('category') or '').strip()
        if not name:
            return jsonify({'ok': False, 'error': 'Name required'})
        if not date:
            return jsonify({'ok': False, 'error': 'Date required'})
        if category and not db.timeline_category_exists(category):
            return jsonify({'ok': False, 'error': 'Invalid category'})
        if not category:
            category = 'general'
        eid = db.add_timeline_event(name, date, desc, color, category)
        db.commit_changes()
        return jsonify({'ok': True, 'id': eid})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/timeline/events/<int:event_id>', methods=['PUT', 'DELETE'])
def api_timeline_event(event_id):
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_timeline_tables()
        if request.method == 'PUT':
            body     = request.get_json(force=True) or {}
            name     = (body.get('name') or '').strip()
            date     = (body.get('event_date') or '').strip()
            color    = (body.get('color') or '#1e9d8b').strip()
            desc     = (body.get('description') or '').strip()
            category = (body.get('category') or '').strip()
            if not name:
                return jsonify({'ok': False, 'error': 'Name required'})
            if not date:
                return jsonify({'ok': False, 'error': 'Date required'})
            if category and not db.timeline_category_exists(category):
                return jsonify({'ok': False, 'error': 'Invalid category'})
            if not category:
                category = 'general'
            db.update_timeline_event(event_id, name, date, desc, color, category)
            db.commit_changes()
            return jsonify({'ok': True})
        db.delete_timeline_event(event_id)
        db.commit_changes()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/timeline/events/<int:event_id>/transactions', methods=['POST'])
def api_timeline_event_add_transaction(event_id):
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_timeline_tables()
        body  = request.get_json(force=True) or {}
        table = (body.get('transaction_table') or '').strip()
        tx_id = body.get('transaction_id')
        note  = (body.get('note') or '').strip()
        if table not in ('BankTransactions', 'CardTransactions') or tx_id is None:
            return jsonify({'ok': False, 'error': 'Invalid transaction reference'})
        link_id = db.add_timeline_link(event_id, table, int(tx_id), note)
        db.commit_changes()
        return jsonify({'ok': True, 'link_id': link_id})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/timeline/events/<int:event_id>/transactions/<int:link_id>', methods=['PUT', 'DELETE'])
def api_timeline_event_transaction(event_id, link_id):
    from database import DataBase
    try:
        db = DataBase()
        if request.method == 'PUT':
            body = request.get_json(force=True) or {}
            db.update_timeline_link_note(link_id, (body.get('note') or '').strip())
            db.commit_changes()
            return jsonify({'ok': True})
        db.delete_timeline_link(link_id)
        db.commit_changes()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/bills/suggestions')
def api_bills_suggestions():
    conn = _pg_conn()
    try:
        from database import DataBase
        db = DataBase()
        dismissed = db.get_bill_suggestions_dismissed()

        linked = conn.execute("""
            SELECT DISTINCT b.Name FROM BillEntries e
            JOIN BankTransactions b
              ON e.Transaction_Table='BankTransactions' AND e.Transaction_ID=b.ID
            UNION
            SELECT DISTINCT c.Name FROM BillEntries e
            JOIN CardTransactions c
              ON e.Transaction_Table='CardTransactions' AND e.Transaction_ID=c.ID
        """).fetchall()
        linked_names = [r[0] for r in linked if r[0]]
        if not linked_names:
            return jsonify({'ok': True, 'suggestions': []})

        already = conn.execute(
            "SELECT Transaction_Table, Transaction_ID FROM BillEntries WHERE Transaction_Table IS NOT NULL"
            " UNION ALL "
            "SELECT Secondary_Transaction_Table, Secondary_Transaction_ID FROM BillEntries"
            " WHERE Secondary_Transaction_ID IS NOT NULL"
        ).fetchall()
        linked_bank = {r[1] for r in already if r[0] == 'BankTransactions'}
        linked_card = {r[1] for r in already if r[0] == 'CardTransactions'}

        # Filter out dismissed names upfront
        active_names = [n for n in linked_names if n not in dismissed]
        if not active_names:
            return jsonify({'ok': True, 'suggestions': []})

        # Fetch all matching rows in 2 queries (IN clause) instead of N×2 loops
        ph = ','.join(['?'] * len(active_names))
        bank_rows = conn.execute(
            f"SELECT ID, Date, Name, Out, Income FROM BankTransactions"
            f" WHERE Name IN ({ph}) ORDER BY Date DESC",
            tuple(active_names)
        ).fetchall()
        card_rows = conn.execute(
            f"SELECT ID, Executed_Date, Name, Transaction_Value FROM CardTransactions"
            f" WHERE Name IN ({ph}) ORDER BY Executed_Date DESC",
            tuple(active_names)
        ).fetchall()

        suggestions = []
        seen = set()
        for r in bank_rows:
            if r[0] in linked_bank or ('B', r[0]) in seen:
                continue
            seen.add(('B', r[0]))
            suggestions.append({
                'table': 'BankTransactions', 'id': r[0],
                'date': str(r[1] or '')[:10], 'name': r[2] or '',
                'amount': float(r[3] or 0) or float(r[4] or 0),
                'matched_name': r[2] or '',
            })
        for r in card_rows:
            if r[0] in linked_card or ('C', r[0]) in seen:
                continue
            seen.add(('C', r[0]))
            suggestions.append({
                'table': 'CardTransactions', 'id': r[0],
                'date': str(r[1] or '')[:10], 'name': r[2] or '',
                'amount': abs(float(r[3] or 0)),
                'matched_name': r[2] or '',
            })
        suggestions.sort(key=lambda x: x['date'], reverse=True)
        return jsonify({'ok': True, 'suggestions': suggestions[:100]})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})
    finally:
        conn.close()


@app.route('/api/bills/suggestions/dismiss', methods=['POST'])
def api_bills_suggestions_dismiss():
    from database import DataBase
    body = request.get_json(force=True) or {}
    name = (body.get('name') or '').strip()
    if not name:
        return jsonify({'ok': False, 'error': 'name required'})
    try:
        db = DataBase()
        db.dismiss_bill_suggestion(name)
        db.commit_changes()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


# ── Card Analysis routes ────────────────────────────────────────────────────

@app.route('/card-analysis')
def card_analysis_page():
    # Page shell only, RC_DATA-null style (see recurring_page) — the DB call
    # happens client-side via /api/card-analysis/data so a slow/unavailable
    # DB never blocks the page itself from rendering.
    return _render_card_analysis_html('null')


@app.route('/api/card-analysis/data')
def card_analysis_data():
    from database import DataBase
    from CardAnalysis import get_card_analysis_data
    try:
        db = DataBase()
        db.ensure_card_limits_table()
        month = (request.args.get('month') or '').strip() or None
        data = get_card_analysis_data(db, month)
        return jsonify({'ok': True, **data})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/api/card-analysis/progress')
def card_analysis_progress():
    """SSE variant of /api/card-analysis/data — streams real progress ticks
    from get_card_analysis_data's own progress_callback (one per pipeline
    stage, plus one per card verified) instead of returning the finished
    payload in one shot, then carries that same payload in the final 'done'
    message so the page never needs a second request."""
    import queue as _q
    from database import DataBase
    month = (request.args.get('month') or '').strip() or None
    pq = _q.Queue()

    def _run():
        try:
            db = DataBase()
            db.ensure_card_limits_table()

            def _report(pct, label):
                pq.put({'progress': pct, 'label': label})

            from CardAnalysis import get_card_analysis_data
            data = get_card_analysis_data(db, month, progress_callback=_report)
            pq.put({'progress': 100, 'label': 'הושלם', 'done': True, 'payload': data})
        except Exception as exc:
            import traceback
            _log_error(exc, traceback.format_exc())
            pq.put({'error': str(exc)})

    threading.Thread(target=_run, daemon=True).start()

    def _generate():
        while True:
            val = pq.get()
            yield f'data: {_json.dumps(val, ensure_ascii=False)}\n\n'
            if val.get('done') or val.get('error'):
                break

    return Response(
        _generate(),
        mimetype='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


@app.route('/api/card-analysis/limits/<card_id>', methods=['POST'])
def card_analysis_set_limit(card_id):
    from database import DataBase
    try:
        card_id = _normalize_percent_encoded(card_id)
        body = request.get_json(force=True) or {}
        amount = body.get('amount')
        if amount is None:
            return jsonify({'ok': False, 'error': 'amount נדרש'})
        amount = float(amount)
        if amount <= 0:
            return jsonify({'ok': False, 'error': 'הסכום חייב להיות חיובי'})
        db = DataBase()
        db.ensure_card_limits_table()
        db.set_card_limit(card_id, amount)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/card-analysis/limits/<card_id>', methods=['DELETE'])
def card_analysis_clear_limit(card_id):
    from database import DataBase
    try:
        card_id = _normalize_percent_encoded(card_id)
        db = DataBase()
        db.ensure_card_limits_table()
        db.clear_card_limit(card_id)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


# ── Recurring Charges routes ──────────────────────────────────────────────────

@app.route('/recurring')
def recurring_page():
    from database import DataBase
    db = DataBase()
    db.ensure_recurring_tables()
    cached = db.get_recurring_cache()
    if cached:
        # Cached data, current page shell: template changes (menu, layout) show without a
        # regeneration. The stored html column is still written for older deployments.
        return _render_recurring_html(cached['data_json'])
    # No cache yet — serve the SAME page shell with no data embedded (RC_DATA
    # = null). The page's own JS shows animated skeleton placeholders and
    # auto-starts the regen SSE stream itself; there is no separate "loading"
    # screen and no redirect/reload once it's done.
    return _render_recurring_html('null')


@app.route('/api/recurring/staleness')
def recurring_staleness():
    """Whether the cached recurring-charges page predates the last file
    import or tag edit — the page never auto-refreshes on its own (the
    regen button is manual), so without this the user has no way to know
    new data is waiting to be picked up."""
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_recurring_tables()
        cached = db.get_recurring_cache()
        last_change = db.get_last_data_change()
        if not cached or not last_change:
            return jsonify({'ok': True, 'stale': False})
        stale = last_change > cached['generated_at']
        return jsonify({
            'ok': True, 'stale': stale,
            'generated_at': str(cached['generated_at']),
            'last_change': str(last_change),
        })
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/recurring/data')
def recurring_data():
    """Return the cached data payload (groups/hidden/kpis/trend) as JSON,
    without regenerating. Used by the frontend to refresh in place after a
    regen completes, instead of a full page reload."""
    try:
        from database import DataBase
        db = DataBase()
        db.ensure_recurring_tables()
        cached = db.get_recurring_cache()
        if cached:
            return Response(cached['data_json'], mimetype='application/json')
        # Fallback: nothing cached yet — compute fresh (rare; regen normally
        # writes the cache before the SSE stream reports 'done').
        from RecurringCharges import get_recurring_groups
        groups = get_recurring_groups(db)
        data = _build_recurring_data(db, groups)
        return Response(_recurring_data_json(data), mimetype='application/json')
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/api/recurring/forecast')
def recurring_forecast():
    """How much money is free to spend until the next salary (see SpendingForecast).
    Returns both scenarios (harsh 'max' and 'avg') at once, so the page switches between them
    without another request; the safety buffer is applied by the page on top.
    Computed live from the DB each time, so a new bank file shows at once; the recurring
    groups come from the cached analysis (or are computed when none is cached)."""
    try:
        from database import DataBase
        from SpendingForecast import get_forecast
        db = DataBase()
        db.ensure_recurring_tables()
        cached = db.get_recurring_cache()
        if cached:
            groups = _json.loads(cached['data_json']).get('groups', [])
        else:
            from RecurringCharges import get_recurring_groups
            groups = get_recurring_groups(db)
        return Response(_recurring_data_json(get_forecast(db, groups)), mimetype='application/json')
    except Exception as e:
        import traceback
        _log_error(e, traceback.format_exc())
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/api/recurring/regenerate')
def recurring_regenerate():
    import queue as _q
    from database import DataBase
    pq = _q.Queue()

    def _run():
        try:
            db = DataBase()
            db.ensure_recurring_tables()
            pq.put(10)

            from RecurringCharges import get_recurring_groups, apply_history_tracking
            groups = get_recurring_groups(db)
            pq.put(40)

            history_alerts = apply_history_tracking(db, groups)
            pq.put(50)

            data = _build_recurring_data(db, groups, history_alerts)
            data_json = _recurring_data_json(data)
            pq.put(70)

            html = _render_recurring_html(data_json)
            # Postgres is the authoritative cache — persists across Vercel
            # serverless cold starts, unlike /tmp. The local HTML/JSON files
            # are also written for local-dev convenience/inspection only.
            db.save_recurring_cache(html, data_json)
            try:
                os.makedirs(os.path.dirname(RECURRING_HTML), exist_ok=True)
                with open(RECURRING_HTML, 'w', encoding='utf-8') as f:
                    f.write(html)
                with open(RECURRING_DATA_JSON, 'w', encoding='utf-8') as f:
                    f.write(data_json)
                _save_manifest(RECURRING_HTML, {}, 0.0)
            except Exception:
                pass  # local file cache is best-effort only
            pq.put(90)
            pq.put('done')
        except Exception as exc:
            import traceback
            _log_error(exc, traceback.format_exc())
            pq.put(f'error:{exc}')

    threading.Thread(target=_run, daemon=True).start()

    def _generate():
        while True:
            val = pq.get()
            if val == 'done':
                yield 'data: 100\n\n'
                yield 'data: done\n\n'
                break
            elif isinstance(val, str) and val.startswith('error:'):
                yield f'data: {val}\n\n'
                break
            else:
                yield f'data: {val}\n\n'

    return Response(
        _generate(),
        mimetype='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


def _normalize_percent_encoded(value: str) -> str:
    """Defensively URL-decode a path segment or query-string value that may
    have arrived still percent-encoded. Werkzeug's dev server always hands
    routes/args already-decoded, but some serverless WSGI environments
    (observed in production, including Vercel's Services model) don't decode
    first — so a Hebrew value like 'משיכת שיק' or 'מצרכים' arrived here as
    the literal string '%D7%9E%D7%A9...' and got persisted as garbage
    (breaking dismiss/restore/folder-assign, or baking the garbled text into
    a generated category/business report with zero matching transactions).
    Decoding an already-plain string is a no-op, so this is safe everywhere."""
    if '%' not in value:
        return value
    try:
        decoded = urllib.parse.unquote(value)
        return decoded if decoded != value else value
    except Exception:
        return value


def _normalize_group_key(group_key: str) -> str:
    return _normalize_percent_encoded(group_key)


@app.route('/api/recurring/groups/<path:group_key>/dismiss', methods=['POST'])
def recurring_dismiss(group_key):
    from database import DataBase
    try:
        group_key = _normalize_group_key(group_key)
        db = DataBase()
        db.ensure_recurring_tables()
        db.dismiss_recurring_group(group_key)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/recurring/groups/<path:group_key>/restore', methods=['POST'])
def recurring_restore(group_key):
    from database import DataBase
    try:
        group_key = _normalize_group_key(group_key)
        db = DataBase()
        db.ensure_recurring_tables()
        db.restore_recurring_group(group_key)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/recurring/groups/merge', methods=['POST'])
def recurring_merge():
    from database import DataBase
    try:
        body = request.get_json(force=True) or {}
        secondary_key = (body.get('secondary_key') or '').strip()
        primary_key = (body.get('primary_key') or '').strip()
        if not secondary_key or not primary_key:
            return jsonify({'ok': False, 'error': 'missing keys'})
        db = DataBase()
        db.ensure_recurring_tables()
        db.add_recurring_merge(secondary_key, primary_key)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/recurring/groups/<path:group_key>/exclude-tx', methods=['POST'])
def recurring_exclude_tx(group_key):
    from database import DataBase
    try:
        body = request.get_json(force=True) or {}
        table = (body.get('table') or '').strip()
        tx_id = body.get('tx_id')
        if table not in ('BankTransactions', 'CardTransactions') or tx_id is None:
            return jsonify({'ok': False, 'error': 'invalid table/tx_id'})
        db = DataBase()
        db.ensure_recurring_tables()
        db.exclude_recurring_tx(table, int(tx_id))
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/recurring/folders', methods=['GET'])
def recurring_folders_list():
    """Returns folders + assignments — fetched independently of the
    detection cache so moving a bill between folders never needs a regen
    and a stale cached page still reflects the current organization."""
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_recurring_tables()
        return jsonify({
            'ok': True,
            'folders': db.get_recurring_folders(),
            'assignments': db.get_recurring_folder_assignments(),
        })
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/recurring/folders', methods=['POST'])
def recurring_folders_create():
    from database import DataBase
    try:
        body = request.get_json(force=True) or {}
        name = (body.get('name') or '').strip()
        if not name:
            return jsonify({'ok': False, 'error': 'שם קבוצה נדרש'})
        db = DataBase()
        db.ensure_recurring_tables()
        folder_id = db.create_recurring_folder(name)
        return jsonify({'ok': True, 'id': folder_id})
    except Exception as e:
        return jsonify({'ok': False, 'error': 'קבוצה בשם זה כבר קיימת' if 'unique' in str(e).lower() else str(e)})


@app.route('/api/recurring/folders/<int:folder_id>/rename', methods=['POST'])
def recurring_folders_rename(folder_id):
    from database import DataBase
    try:
        body = request.get_json(force=True) or {}
        name = (body.get('name') or '').strip()
        if not name:
            return jsonify({'ok': False, 'error': 'שם קבוצה נדרש'})
        db = DataBase()
        db.ensure_recurring_tables()
        db.rename_recurring_folder(folder_id, name)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': 'קבוצה בשם זה כבר קיימת' if 'unique' in str(e).lower() else str(e)})


@app.route('/api/recurring/folders/<int:folder_id>/delete', methods=['POST'])
def recurring_folders_delete(folder_id):
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_recurring_tables()
        db.delete_recurring_folder(folder_id)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/recurring/groups/<path:group_key>/assign-folder', methods=['POST'])
def recurring_assign_folder(group_key):
    from database import DataBase
    try:
        group_key = _normalize_group_key(group_key)
        body = request.get_json(force=True) or {}
        folder_id = body.get('folder_id')
        if folder_id is None:
            return jsonify({'ok': False, 'error': 'missing folder_id'})
        db = DataBase()
        db.ensure_recurring_tables()
        db.set_recurring_folder_assignment(group_key, int(folder_id))
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/recurring/display-names', methods=['GET'])
def recurring_display_names_list():
    """Returns every user-made-up display name — fetched independently of the
    detection cache, same as folders, so renaming a bill never needs a regen."""
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_recurring_tables()
        return jsonify({'ok': True, 'display_names': db.get_recurring_display_names()})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/recurring/groups/<path:group_key>/display-name', methods=['POST'])
def recurring_set_display_name(group_key):
    from database import DataBase
    try:
        group_key = _normalize_group_key(group_key)
        body = request.get_json(force=True) or {}
        name = (body.get('name') or '').strip()
        if not name:
            return jsonify({'ok': False, 'error': 'שם נדרש'})
        db = DataBase()
        db.ensure_recurring_tables()
        db.set_recurring_display_name(group_key, name)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/recurring/groups/<path:group_key>/display-name', methods=['DELETE'])
def recurring_clear_display_name(group_key):
    from database import DataBase
    try:
        group_key = _normalize_group_key(group_key)
        db = DataBase()
        db.ensure_recurring_tables()
        db.clear_recurring_display_name(group_key)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


# ── Plant tracker (מעקב עציצים) — routes live in routes/plant_routes.py ──────
from routes.plant_routes import plants_bp
app.register_blueprint(plants_bp)

# ── New-build apartments (Mona) on /housing — routes in routes/housing_project_routes.py
from routes.housing_project_routes import housing_projects_bp
app.register_blueprint(housing_projects_bp)

# ── Landing dashboard — routes in routes/landing_routes.py, KPI builders in landing_service.py
from routes.landing_routes import landing_bp, register_loader as _landing_register
import landing_service as _landing_svc
from landing_loaders import register_default_loaders as _landing_defaults, load_month_keys as _landing_month_keys
from landing_loaders import load_card_validation_misses as _landing_card_misses, mona_payload as _landing_mona_payload
app.register_blueprint(landing_bp)
_landing_defaults()


def _view_json(rv):
    """(json, status) from a view's return value: Response or (Response, status[, headers])."""
    resp, status = (rv[0], rv[1]) if isinstance(rv, tuple) else (rv, rv.status_code)
    return resp.get_json(), status


def _landing_monthly(today):
    months = _landing_month_keys()
    key = _landing_svc.pick_month(months, today)
    payload = None
    if key:
        # key comes from months that have BankTransactions, so a non-200 here is a
        # failure (isolated, uncached 500) — not a grey "no analysis" cached for 5 min.
        data, status = _view_json(monthly_data_api(key))
        if status != 200:
            raise RuntimeError((data or {}).get('error') or f'monthly data for {key} failed ({status})')
        payload = data
    try:
        card_misses = _landing_card_misses(today)
    except Exception as e:   # the alert is extra; never let it take the monthly block down
        print(f'[landing] card validation check failed: {e}')
        card_misses = None
    return _landing_svc.build_monthly(months, key, payload, today, card_misses=card_misses)


def _landing_accounts(today):
    import psycopg2
    payload = _accounts_with_projects(_accounts_cached_payload() or _compute_accounts())
    try:
        cash_map = _cash_balance_map(strict=True)
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        # Neon drops idle pooled connections; the broken one was discarded by
        # _PGConn.close(), so one retry gets a live connection.
        cash_map = _cash_balance_map(strict=True)
    return _landing_svc.build_accounts(payload, cash_map, _get_fx_rates(), today)


def _landing_housing(today):
    data, status = _view_json(housing_data_api())
    if status != 200:
        raise RuntimeError((data or {}).get('error', 'housing data failed'))
    return _landing_svc.build_housing(data.get('mortgage'), _landing_mona_payload(today), today)


_landing_register('monthly', _landing_monthly)
_landing_register('accounts', _landing_accounts)
_landing_register('housing', _landing_housing)

SPOTIFY_HTML = os.path.join(_HERE, 'html', 'SpotifyTracker.html')

# ── Spotify Tracker routes ─────────────────────────────────────────────────────

@app.route('/spotify')
def spotify_page():
    try:
        from database import DataBase
        DataBase().ensure_spotify_tables()
    except Exception:
        pass
    if os.path.exists(SPOTIFY_HTML):
        return send_file(SPOTIFY_HTML)
    return "Spotify Tracker page not found", 404


@app.route('/api/spotify/members', methods=['GET', 'POST'])
def api_spotify_members():
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_spotify_tables()
        if request.method == 'GET':
            return jsonify({'ok': True, 'members': db.get_spotify_members()})
        body = request.get_json(force=True) or {}
        name = (body.get('name') or '').strip()
        if not name:
            return jsonify({'ok': False, 'error': 'name required'})
        mid = db.add_spotify_member(name, is_exempt=int(body.get('is_exempt', 0)))
        return jsonify({'ok': True, 'id': mid})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/spotify/members/<int:member_id>', methods=['PUT', 'DELETE'])
def api_spotify_member(member_id):
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_spotify_tables()
        if request.method == 'DELETE':
            db.delete_spotify_member(member_id)
            return jsonify({'ok': True})
        body = request.get_json(force=True) or {}
        db.update_spotify_member(
            member_id,
            name=body.get('name', '').strip(),
            is_exempt=int(body.get('is_exempt', 0)),
            is_active=int(body.get('is_active', 1)),
        )
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/spotify/charges', methods=['GET', 'POST'])
def api_spotify_charges():
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_spotify_tables()
        if request.method == 'GET':
            return jsonify({'ok': True, 'charges': db.get_spotify_charges()})
        body = request.get_json(force=True) or {}
        members = db.get_spotify_members()
        active_count = sum(1 for m in members if m['is_active'])
        month = body.get('month', '')
        total_amount = float(body.get('total_amount', 0))
        member_count = int(body.get('member_count', active_count))
        confirmed = int(body.get('confirmed', 1))
        existing = [c for c in db.get_spotify_charges() if (c.get('month') or '').startswith(month)]
        if existing:
            db.update_spotify_charge(existing[0]['id'], total_amount=total_amount, member_count=member_count, confirmed=confirmed)
            return jsonify({'ok': True, 'id': existing[0]['id']})
        cid = db.add_spotify_charge(
            month=month,
            total_amount=total_amount,
            member_count=member_count,
            tx_id=body.get('tx_id'),
            confirmed=confirmed,
        )
        return jsonify({'ok': True, 'id': cid})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/spotify/charges/<int:charge_id>', methods=['PUT'])
def api_spotify_charge(charge_id):
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_spotify_tables()
        body = request.get_json(force=True) or {}
        db.update_spotify_charge(
            charge_id,
            total_amount=float(body.get('total_amount', 0)),
            member_count=int(body.get('member_count', 1)),
            confirmed=int(body.get('confirmed', 1)),
        )
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/spotify/charges/suggestions')
def api_spotify_charge_suggestions():
    try:
        import sys as _sys
        _sys.path.insert(0, _HERE)
        from SpotifyTracker import get_charge_suggestions
        from database import DataBase
        db = DataBase()
        db.ensure_spotify_tables()
        suggestions = get_charge_suggestions(db)
        return jsonify({'ok': True, 'suggestions': suggestions})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/spotify/payments', methods=['GET', 'POST'])
def api_spotify_payments():
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_spotify_tables()
        if request.method == 'GET':
            member_id = request.args.get('member_id', type=int)
            return jsonify({'ok': True, 'payments': db.get_spotify_payments(member_id)})
        body = request.get_json(force=True) or {}
        tx_id = body.get('tx_id')
        if tx_id is not None:
            if int(tx_id) in db.get_spotify_assigned_tx_ids():
                return jsonify({'ok': False, 'error': 'עסקה זו כבר שויכה לחבר אחר'})
        tx_source = (body.get('tx_source') or '').strip() or None
        pid = db.add_spotify_payment(
            member_id=int(body.get('member_id', 0)),
            amount=float(body.get('amount', 0)),
            payment_date=(body.get('payment_date') or '').strip(),
            tx_id=tx_id,
            tx_source=tx_source,
            note=(body.get('note') or '').strip() or None,
        )
        return jsonify({'ok': True, 'id': pid})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/spotify/payments/assigned-tx-ids')
def api_spotify_assigned_tx_ids():
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_spotify_tables()
        return jsonify({'ok': True, 'tx_ids': list(db.get_spotify_assigned_tx_ids())})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e), 'tx_ids': []})


@app.route('/api/spotify/payments/<int:payment_id>', methods=['DELETE'])
def api_spotify_payment(payment_id):
    from database import DataBase
    try:
        db = DataBase()
        db.ensure_spotify_tables()
        db.delete_spotify_payment(payment_id)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/spotify/unmatched')
def api_spotify_unmatched():
    try:
        import sys as _sys
        _sys.path.insert(0, _HERE)
        from SpotifyTracker import get_unmatched_payments
        from database import DataBase
        db = DataBase()
        db.ensure_spotify_tables()
        return jsonify({'ok': True, 'transactions': get_unmatched_payments(db)})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/spotify/unmatched/<int:tx_id>/dismiss', methods=['POST'])
def api_spotify_dismiss_payment(tx_id):
    from database import DataBase
    db = DataBase()
    try:
        db.dismiss_spotify_unmatched(tx_id)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/spotify/balance')
def api_spotify_balance():
    try:
        import sys as _sys
        _sys.path.insert(0, _HERE)
        from database import DataBase
        from SpotifyTracker import compute_all_balances
        db = DataBase()
        db.ensure_spotify_tables()
        return jsonify({'ok': True, 'balances': compute_all_balances(db)})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/api/spotify/report')
def api_spotify_report():
    import sys as _sys
    _sys.path.insert(0, _HERE)
    from database import DataBase
    from SpotifyTracker import generate_pdf_report
    raw = request.args.get('member_id', '')
    if raw == 'all' or not raw:
        member_ids = []
    else:
        try:
            member_ids = [int(x) for x in raw.split(',') if x.strip()]
        except ValueError:
            return jsonify({'ok': False, 'error': 'invalid member_id'}), 400
    try:
        db = DataBase()
        db.ensure_spotify_tables()
        pdf_bytes = generate_pdf_report(member_ids, db)
        from flask import Response
        return Response(
            pdf_bytes,
            mimetype='application/pdf',
            headers={'Content-Disposition': 'attachment; filename="spotify_report.pdf"'},
        )
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.route('/admin/upload-db', methods=['GET', 'POST'])
def admin_upload_db():
    """Upload a local ShmuelFamiliy.db to /tmp so Vercel has real data.
    Protected by UPLOAD_SECRET env var. Only meaningful when DATABASE_URL is set."""
    secret = os.getenv('UPLOAD_SECRET', '')
    if not secret:
        return "UPLOAD_SECRET env var not configured.", 403

    if request.method == 'GET':
        return '''<!doctype html><html lang="he" dir="rtl">
<head><meta charset="utf-8"><title>העלאת מסד נתונים</title>
<style>
  body{font-family:sans-serif;max-width:480px;margin:80px auto;padding:0 16px;background:#121212;color:#e0e0e0}
  h2{color:#1db954}
  input,button{width:100%;box-sizing:border-box;padding:10px;margin:8px 0;border-radius:6px;border:1px solid #333;background:#1e1e1e;color:#e0e0e0;font-size:1em}
  button{background:#1db954;color:#000;font-weight:bold;cursor:pointer;border:none}
  button:hover{background:#17a349}
  .note{font-size:.82em;color:#888;margin-top:12px}
</style></head>
<body>
<h2>העלאת מסד נתונים</h2>
<form method="post" enctype="multipart/form-data">
  <input type="password" name="password" placeholder="סיסמה" required>
  <input type="file" name="db_file" accept=".db" required>
  <button type="submit">העלה</button>
</form>
<p class="note">הקובץ יישמר ב־/tmp ויישאר זמין עד שהמכולה מתחלפת (cold start).</p>
</body></html>'''

    # POST — validate password then save file
    if request.form.get('password', '') != secret:
        return "סיסמה שגויה.", 403

    db_file = request.files.get('db_file')
    if not db_file or not db_file.filename.endswith('.db'):
        return "יש לבחור קובץ .db תקין.", 400

    dest = '/tmp/ShmuelFamiliy.db'
    db_file.save(dest)

    # Reset the DataBase singleton so the next query uses the new file.
    try:
        from database import DataBase
        with DataBase._DataBase__lock:
            inst = DataBase._DataBase__instance
            if inst is not None:
                try:
                    inst.connection.close()
                except Exception:
                    pass
            DataBase._DataBase__instance = None
    except Exception:
        pass

    size_kb = os.path.getsize(dest) // 1024
    return f"✓ מסד הנתונים הועלה בהצלחה ({size_kb} KB). <a href='/'>חזרה לדף הבית</a>"


def start(port: int = 5050, open_browser: bool = True):
    """Start the Flask server and optionally open the browser."""
    import webbrowser
    os.environ['BANKAPP_WEB'] = '1'
    _run_acct_migrations()
    _run_tagger_migrations()
    if open_browser:
        threading.Timer(1.2, lambda: webbrowser.open(f'http://localhost:{port}')).start()
    app.run(host='127.0.0.1', port=port, threaded=True, debug=False, use_reloader=False)


if __name__ == '__main__':
    start(open_browser=False)
