import contextlib
import os
import threading
import time
import weakref
import psycopg2
import psycopg2.pool
from dotenv import load_dotenv
from db_pool import PoolGate

load_dotenv()
from datetime import datetime
import pandas as pd
from typing import Literal, Optional


# local imports
from decorators import try_catch, error_handler
from src_utils.utils import utils
from Constants import Local, Paths
from typing import Tuple


# PostgreSQL lowercases all unquoted identifiers.  This map restores the
# original mixed-case column names that the rest of the codebase expects.
_PG_COL_CASE = {
    # universal
    'id': 'ID', 'name': 'Name', 'category': 'Category',
    'description': 'Description', 'currency': 'Currency',
    'amount': 'Amount', 'reserved': 'Reserved', 'format': 'Format',
    'date': 'Date', 'value': 'Value', 'source': 'Source',
    # Card
    'cardid': 'CardID',
    # File
    'file_name': 'File_Name', 'card_number': 'Card_Number',
    'new_transactions': 'New_Transactions', 'transaction_count': 'Transaction_count',
    'last_update': 'Last_update',
    # BankTransactions
    'value_date': 'Value_Date', 'ref': 'Ref', 'out': 'Out',
    'income': 'Income', 'balance': 'Balance', 'extra_info': 'Extra_Info',
    'source_file': 'Source_file',
    # CardTransactions
    'executed_date': 'Executed_Date', 'charge_date': 'Charge_Date',
    'charge_value': 'Charge_Value', 'charge_currency': 'Charge_Currency',
    'transaction_value': 'Transaction_Value', 'value_currency': 'Value_Currency',
    # CashTransactions
    'execution_date': 'Execution_Date', 'insertion_date': 'Insertion_Date',
    # TableMeta
    'initial_index': 'Initial_index', 'initial_col': 'Initial_col',
    'row_count': 'Row_count', 'bad_rows': 'Bad_rows',
    # DevisionTransactions
    'devisionofbank': 'DevisionOfBank', 'devisionofcard': 'DevisionOfCard',
    # SQL aliases used in queries
    'tablename': 'TableName',
    # OtherAccountStatus
    'accountname': 'AccountName', 'statusdate': 'StatusDate',
    'transactionid': 'TransactionID',
}


class _ChainableCursor:
    """
    Cursor proxy that makes execute() return self (matching sqlite3's API).

    Creates a new underlying psycopg2 cursor on every execute() call so that
    a failed query (which puts the transaction in an error state) never leaves
    the shared cursor in a broken state for subsequent queries.

    The active cursor is kept in thread-local storage. The DataBase instance
    (and this wrapper) is a process-wide singleton shared across Flask's
    worker threads (threaded=True); without thread-local storage, concurrent
    requests race on the single shared `_c` attribute — one thread's execute()
    can overwrite another's cursor before it fetches, raising
    "no results to fetch".
    """
    def __init__(self, conn, owner):
        self._conn = conn
        self._owner = owner
        self._local = threading.local()

    @property
    def _c(self):
        return getattr(self._local, 'c', None)

    @_c.setter
    def _c(self, value):
        self._local.c = value

    def execute(self, sql, params=()):
        # If a prior query left the connection in an aborted transaction, roll
        # back before attempting the next query so subsequent queries succeed.
        if (self._conn.get_transaction_status() ==
                psycopg2.extensions.TRANSACTION_STATUS_INERROR):
            try:
                self._conn.rollback()
            except Exception:
                pass
        # Only a statement that starts a new transaction can be safely replayed on a fresh
        # connection; mid-transaction, the earlier statements died with the old connection.
        starts_transaction = (not self._conn.closed and self._conn.get_transaction_status() ==
                              psycopg2.extensions.TRANSACTION_STATUS_IDLE)
        try:
            self._c = self._conn.cursor()
            self._c.execute(sql, params)
            self._owner._local.verified_at = time.monotonic()      # a statement just ran: the connection is alive
        except psycopg2.Error as e:
            # Neon closes idle SSL connections server-side (pooler idle timeout,
            # compute auto-suspend) without updating psycopg2's state until the
            # next query fails — as OperationalError ("SSL connection has been
            # closed unexpectedly") or DatabaseError ("SSL SYSCALL error").
            if not (starts_transaction and _connection_lost(self._conn, e)):
                raise
            self._owner._replace_thread_connection()
            self._conn = self._owner.connection
            self._c = self._conn.cursor()
            self._c.execute(sql, params)
            self._owner._local.verified_at = time.monotonic()
        return self

    def fetchall(self):     return self._c.fetchall() if self._c else []
    def fetchone(self):     return self._c.fetchone() if self._c else None
    def fetchmany(self, n): return self._c.fetchmany(n) if self._c else []

    @property
    def description(self):
        if not self._c or not self._c.description:
            return None
        # Wrap each Column so d[0] is the original mixed-case name.
        return [(_PG_COL_CASE.get(d[0], d[0]),) + tuple(d[1:]) for d in self._c.description]

    @property
    def rowcount(self):    return self._c.rowcount if self._c else 0

    def __getattr__(self, name):
        if self._c is not None:
            return getattr(self._c, name)
        raise AttributeError(name)


def _connection_lost(conn, error):
    """True when `error` means the connection itself is gone (not a bad query).

    A dropped SSL connection doesn't always mark the connection closed and may surface as a plain
    DatabaseError ("SSL SYSCALL error"), so: an error carrying a SQLSTATE came from a live server
    (the query was bad); anything else is confirmed with a ping.
    """
    if conn.closed:
        return True
    if getattr(error, 'pgcode', None):
        return False
    try:
        probe = conn.cursor()
        probe.execute('SELECT 1')
        probe.close()
        return False
    except psycopg2.Error:
        return True


# ----------------------------------------------------------------------
def validate_table_name(func):
    def wrapper(self, table_name, *args, **kwargs):
        if table_name not in ["CardTransactions", "BankTransactions"]:
            utils.log(f"TableName must be either 'CardTransactions' or 'BankTransactions', got '{TableName}'", "error")
            return None  # or return an empty DataFrame, or raise Exception as needed
        return func(self, table_name, *args, **kwargs)
    return wrapper
# ----------------------------------------------------------------------
def check_for_empty_df(func):
    """Decorator for database functions.

    - If the wrapped function returns a pandas.DataFrame and it's empty, log a warning.
    - If the wrapped function returns a Warning instance or a string containing 'warning', log it.
    """
    def wrapper(*args, **kwargs):
        res = func(*args, **kwargs)
        try:
            # pandas DataFrame empty check
            if isinstance(res, pd.DataFrame):
                if res.empty:
                    utils.log(f"Query returned an empty DataFrame for function '{func.__name__}'", "warning")

        except Exception as e:
            utils.log(f"operator decorator processing error: {e}", "error")

        return res

    return wrapper
# ----------------------------------------------------------------------
# ----------------------------------------------------------------------

class _Lease:
    """Marks a pooled connection as borrowed by one thread (kept in that thread's local storage).

    When the thread ends without returning its connection — background workers, streamed responses
    whose generator runs after teardown_request — its thread-local storage is freed, the lease is
    collected, and a weakref finalizer hands the connection back to the pool.
    """
    __slots__ = ('holder', '__weakref__')


class DataBase:

    # The tables _bootstrap_tables() creates (lower-case, as the catalogue stores them).
    _BASE_TABLES = ('card', 'file', 'cashtransactions', 'tablemeta', 'banktransactions', 'cardtransactions',
                    'devisiontransactions', 'billtypes', 'billentries', 'billsuggestionsdismissed', 'spotifymembers',
                    'spotifymonthlycharge', 'spotifymemberpayments')
    _prefetch = threading.local()   # per-thread month_prefetch() store; see there
    # A connection that ran a statement within this many seconds is not probed again by DataBase() (Neon closes
    # idle connections after minutes, so this is well inside that; the cursor wrapper also retries a lost connection
    # when the statement starts a new transaction). Kept short on purpose: a connection left idle in a transaction
    # cannot be replayed, so the longer this is, the longer such a connection could fail instead of being replaced.
    _PROBE_AFTER_IDLE_SECONDS = 5
    __instance = None
    __spotify_tables_ready = False
    __recurring_tables_ready = False
    __card_limits_ready = False
    __timeline_ready = False
    __account_settings_ready = False
    __housing_projects_ready = False
    __housing_info_ready = False
    __categories_ready = False
    __auto_tag_rules_ready = False
    __file_update_ready = False
    __bootstrap_lock = threading.Lock()
    __tables_bootstrapped = False
    __pool = None
    __pool_lock = threading.Lock()
    POOL_MIN, POOL_MAX = 6, 10
    _gate = PoolGate(POOL_MAX, timeout=30)   # borrowers wait for a free connection (db_pool.py)

    @classmethod
    def _get_pool(cls):
        """Lazily create the process-wide connection pool.

        A single shared connection serialized every concurrent request behind
        it (measured: 5 parallel API calls each taking 900ms-1.4s instead of
        running concurrently) because psycopg2/libpq can only process one
        query at a time per connection. A plain "one connection per OS
        thread" fix doesn't work either: Flask's dev server (threaded=True)
        spawns a brand-new thread per request, so thread-local caching would
        force every single request to pay a fresh TCP+SSL handshake to Neon
        (measured ~550ms) instead of reusing a warm connection.
        A connection pool solves both: requests borrow an already-open
        connection (fast, no handshake) and concurrent requests get distinct
        connections (no serialization), up to maxconn.
        """
        if cls.__pool is None:
            with cls.__pool_lock:
                if cls.__pool is None:
                    # minconn is pre-created eagerly here (outside any
                    # per-request lock); getconn() only opens a fresh
                    # connection on-demand — while holding the pool's
                    # internal lock — once minconn connections are all
                    # checked out. A low minconn meant a cold concurrent
                    # burst (e.g. this app's pages firing several parallel
                    # fetches on load) mostly serialized on that lock anyway,
                    # each paying a full connect() while blocking the rest.
                    # minconn=6 covers the app's largest known burst (the
                    # Spotify page's 5 parallel fetches) with headroom.
                    # TCP keepalives let the OS notice a dropped connection
                    # quickly instead of hanging on it.
                    cls.__pool = psycopg2.pool.ThreadedConnectionPool(
                        cls.POOL_MIN, cls.POOL_MAX, os.environ['DATABASE_URL'],
                        keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
                    )
        return cls.__pool

    # A pooled connection idle longer than this is checked with SELECT 1 before use: Neon drops
    # idle connections server-side (pooler idle timeout, compute auto-suspend after a few minutes),
    # and the first query on such a connection fails with "SSL connection has been closed
    # unexpectedly". Recently used connections skip the check (no extra round-trip).
    STALE_AFTER_SECONDS = 30
    __idle_since = {}          # id(connection) -> time.monotonic() when it went back to the pool

    @classmethod
    def _mark_idle_since(cls, conn, when):
        cls.__idle_since[id(conn)] = when

    @classmethod
    def _discard(cls, conn):
        """Close a dead connection and free its pool slot."""
        cls.__idle_since.pop(id(conn), None)
        try:
            cls._get_pool().putconn(conn, close=True)
        except Exception:
            pass

    @classmethod
    def _checkout(cls, verify_all=False):
        """Borrow a working connection, waiting (PoolGate) for a free one.

        Stale connections are pinged and dead ones discarded. verify_all: ping even recently used
        connections — after one connection turned out dead, the rest of the pool was likely
        dropped at the same time (e.g. Neon compute suspend). The caller owns one gate permit
        for the returned connection until _give_back().
        """
        return cls._gate.borrow(lambda: cls._checkout_unlocked(verify_all))

    @classmethod
    def _checkout_unlocked(cls, verify_all):
        """The pool part of _checkout (the caller already holds a gate permit)."""
        pool = cls._get_pool()
        last_error = None
        for _ in range(pool.maxconn + 1):      # enough to cycle through every pooled connection
            conn = pool.getconn()
            idle_since = cls.__idle_since.pop(id(conn), None)
            if conn.closed:
                cls._discard(conn)
                continue
            if not verify_all and idle_since is not None and time.monotonic() - idle_since < cls.STALE_AFTER_SECONDS:
                return conn
            try:
                probe = conn.cursor()
                probe.execute('SELECT 1')
                probe.close()
                conn.rollback()
                return conn
            except psycopg2.Error as e:
                last_error = e
                cls._discard(conn)
        raise psycopg2.OperationalError(f'no working database connection: {last_error}')

    @classmethod
    def _give_back(cls, conn, close=False):
        """Return a borrowed connection to the pool (or close it) and free its gate permit."""
        try:
            if close or conn.closed:
                cls._discard(conn)
            else:
                cls._mark_idle_since(conn, time.monotonic())
                try:
                    cls._get_pool().putconn(conn)
                except Exception:
                    pass
        finally:
            cls._gate.release()

    @classmethod
    def _reclaim(cls, holder):
        """Lease finalizer: the borrowing thread ended without returning its connection."""
        conn, holder[0] = holder[0], None
        if conn is not None:
            cls._give_back(conn)

    def _take_thread_connection(self):
        """Detach the current thread's connection (None if it has none) and cancel its lease."""
        lease = getattr(self._local, 'lease', None)
        if lease is not None:
            lease.holder[0] = None
        conn = getattr(self._local, 'connection', None)
        self._local.connection = None
        self._local.cursor = None
        self._local.lease = None
        return conn

    def _connect_thread(self, verify_all=False):
        """Borrow a (verified) connection from the pool for the CURRENT thread."""
        conn = DataBase._checkout(verify_all)
        conn.autocommit = False
        # Return numeric/decimal columns as float instead of decimal.Decimal so
        # existing arithmetic (Decimal + float) doesn't raise TypeError.
        _DEC2FLOAT = psycopg2.extensions.new_type(
            psycopg2.extensions.DECIMAL.values,
            'DEC2FLOAT',
            lambda v, c: float(v) if v is not None else None,
        )
        psycopg2.extensions.register_type(_DEC2FLOAT, conn)
        lease = _Lease()
        lease.holder = [conn]     # the finalizer gets the holder, not the lease (or it would never be collected)
        weakref.finalize(lease, DataBase._reclaim, lease.holder).atexit = False
        self._local.connection = conn
        self._local.cursor = _ChainableCursor(conn, self)
        self._local.lease = lease
        self._local.verified_at = time.monotonic()

    @classmethod
    def release_thread_connection(cls):
        """Return this thread's borrowed connection to the pool.

        Call at the end of each request (e.g. via Flask's teardown_request)
        so the next request — handled by a different OS thread — can reuse
        it instead of opening a brand-new connection.
        """
        inst = cls.__instance
        if inst is None or not hasattr(inst, '_local'):
            return
        conn = inst._take_thread_connection()
        if conn is not None:
            cls._give_back(conn)

    def _replace_thread_connection(self):
        """Drop this thread's (dead) connection and borrow a working one."""
        conn = self._take_thread_connection()
        if conn is not None:
            DataBase._give_back(conn, close=True)
        self._connect_thread(verify_all=True)

    @property
    def connection(self):
        return getattr(self._local, 'connection', None)

    @property
    def cursor(self):
        return getattr(self._local, 'cursor', None)

    def __new__(cls):
        if cls.__instance is None:
            cls.__instance = super().__new__(cls)
            cls.__instance._local = threading.local()
        self = cls.__instance

        needs_probe = False
        conn = self.connection
        if conn is None:
            self._connect_thread()
        elif conn.get_transaction_status() == psycopg2.extensions.TRANSACTION_STATUS_INERROR:
            # Previous request left this thread's connection in an aborted-
            # transaction state. Roll back to recover without a full reconnect.
            try:
                conn.rollback()
            except Exception:
                self._replace_thread_connection()
        elif conn.closed:
            pass  # handled by the block below (kept separate: it also recreates tables)
        else:
            # DataBase() is constructed many times per request; probing every time costs a network round trip
            # each (on a remote database, ~60 ms). A connection that ran a statement a moment ago is alive.
            needs_probe = (time.monotonic() - getattr(self._local, 'verified_at', 0.0)) > DataBase._PROBE_AFTER_IDLE_SECONDS

        if needs_probe:
            # A connection reaching here isn't locally known to be dead, but many
            # read-only DataBase methods leave the connection idle-in-
            # transaction (or plain idle) after they return, and Neon kills
            # idle/idle-in-transaction connections server-side to allow
            # scale-to-zero — psycopg2's local .closed flag doesn't reflect that
            # until an operation is actually attempted and fails. Left unchecked,
            # that first failing operation is whatever unrelated route happens to
            # run next, surfacing as a generic, hard-to-explain error there.
            # Probe explicitly so a server-killed connection is replaced
            # transparently instead of failing whatever call happens to be next.
            try:
                probe = self.connection.cursor()
                probe.execute("SELECT 1")
                probe.close()
                self._local.verified_at = time.monotonic()
            except Exception:
                try:
                    self.connection.rollback()
                except Exception:
                    pass
                self._replace_thread_connection()

        if self.connection.closed:
            # Connection dropped (e.g. Neon idle timeout) — reconnect transparently.
            self._replace_thread_connection()

        with DataBase.__bootstrap_lock:
            if not DataBase.__tables_bootstrapped:
                self._bootstrap_tables()
                DataBase.__tables_bootstrapped = True

        return cls.__instance

    def _bootstrap_tables(self):
        """Create the base tables if they don't exist yet. Runs at most once
        per process (guarded by __bootstrap_lock/__tables_bootstrapped), not
        on every reconnect — table creation is idempotent but each statement
        is a network round-trip, so re-running it per thread/reconnect would
        add needless latency.

        On a serverless host every cold start runs this, so when all the base tables are already there (the normal
        case) one catalogue query replaces the thirteen CREATE TABLE IF NOT EXISTS round trips."""
        found = self.cursor.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = current_schema() "
            "AND table_name = ANY(%s)", (list(DataBase._BASE_TABLES),)).fetchone()
        if found and found[0] == len(DataBase._BASE_TABLES):
            self.connection.commit()
            return
        if True:
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS Card (
                CardID          CHAR(4)     PRIMARY KEY,
                description     TEXT
                );""")
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS File (
                File_Name           CHAR        NOT NULL,
                Format              CHAR        NOT NULL,
                Card_Number         CHAR        NOT NULL,
                Date                DATE        NOT NULL,
                New_Transactions    INT                 ,
                Transaction_count   INT         NOT NULL,
                Last_update         DATE        NOT NULL,
                PRIMARY KEY(File_Name, Format, Card_Number)
                );""") # Should also add card as primary key for 2 holders of the same format, trying to upload
                # a file for the same month for 2 different cards

            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS CashTransactions (
                ID                  SERIAL          PRIMARY KEY,
                Name                CHAR            NOT NULL    ,
                Execution_Date      DATE            NOT NULL    ,
                Amount              INT             NOT NULL    ,
                Currency            CHAR            NOT NULL    ,
                Category            CHAR            NOT NULL    ,
                Insertion_Date      DATE            NOT NULL    ,
                Description         CHAR                                                                       
                );""")
            
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS TableMeta (
                ID                  SERIAL          PRIMARY KEY,
                File_Name           CHAR            NOT NULL    ,
                Format              CHAR            NOT NULL    ,
                Card_Number         CHAR            NOT NULL    ,
                Initial_index       INT             NOT NULL    ,
                Initial_col         INT             NOT NULL    ,
                Row_count           INT             NOT NULL    ,
                Bad_rows            CHAR                        ,
                FOREIGN KEY(File_Name, Format, Card_Number)    REFERENCES File(File_Name, Format, Card_Number)
                );""")

            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS BankTransactions (
                ID                  SERIAL      PRIMARY KEY,
                Date                DATE        NOT NULL    ,
                Value_Date          DATE                    ,
                Name                CHAR        NOT NULL    ,
                Ref                 CHAR                    ,
                Out                 INT         NOT NULL    ,
                Income              INT         NOT NULL    ,
                Balance             TEXT                    ,
                Extra_Info          CHAR                    ,
                Source_file         CHAR        NOT NULL    ,
                Category            CHAR                    ,
                Description         CHAR                    ,
                Reserved            INT
                );""")

            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS CardTransactions (
                ID                  SERIAL      PRIMARY KEY,
                CardID              CHAR        NOT NULL    ,
                Name                CHAR        NOT NULL    ,
                Executed_Date       DATE        NOT NULL    ,
                Charge_Date         DATE                    ,
                Charge_Value        INT                     ,
                Charge_Currency     CHAR                    ,
                Transaction_Value   INT                     ,
                Value_Currency      CHAR                    ,
                Extra_Info          CHAR                    ,
                Source_file         CHAR        NOT NULL    ,
                Category            CHAR                    ,
                Description         CHAR                    ,
                Reserved            INT                     ,
                FOREIGN KEY(CardID)         REFERENCES Card(CardID)
                );""")

            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS DevisionTransactions (
                ID                  SERIAL          PRIMARY KEY,
                DevisionOfBank      INT             NOT NULL    ,
                DevisionOfCard      INT             NOT NULL    ,
                Name                CHAR            NOT NULL    ,
                Execution_Date      DATE            NOT NULL    ,
                Amount              INT             NOT NULL    ,
                Currency            CHAR            NOT NULL    ,
                Description         CHAR                        ,
                Category            CHAR            NOT NULL    ,
                FOREIGN KEY(DevisionOfBank)    REFERENCES BankTransactions(ID),
                FOREIGN KEY(DevisionOfCard)    REFERENCES CardTransactions(ID)
                );""")
            # Charge value - The initial value/ The total sum of payments of the transaction.
            # Transaction value - The actual amount credited for
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS BillTypes (
                    ID        SERIAL  PRIMARY KEY,
                    Name      TEXT    NOT NULL,
                    Color     TEXT    NOT NULL DEFAULT '#1e9d8b',
                    BillGroup TEXT
                )""")
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS BillEntries (
                    ID                SERIAL   PRIMARY KEY,
                    BillType_ID       INTEGER  NOT NULL REFERENCES BillTypes(ID) ON DELETE CASCADE,
                    Start_Month       TEXT     NOT NULL,
                    End_Month         TEXT     NOT NULL,
                    Transaction_Table TEXT,
                    Transaction_ID    INTEGER,
                    Amount            FLOAT,
                    Note              TEXT,
                    Is_Filler         INTEGER  DEFAULT 0
                )""")
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS BillSuggestionsDismissed (
                    Name TEXT PRIMARY KEY
                )""")
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS SpotifyMembers (
                    ID             SERIAL  PRIMARY KEY,
                    Name           TEXT    NOT NULL,
                    Is_Exempt      INTEGER DEFAULT 0,
                    Is_Active      INTEGER DEFAULT 1,
                    Insertion_Date TEXT    NOT NULL
                )""")
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS SpotifyMonthlyCharge (
                    ID           SERIAL  PRIMARY KEY,
                    Month        TEXT    NOT NULL,
                    TotalAmount  FLOAT   NOT NULL,
                    MemberCount  INTEGER NOT NULL,
                    TX_ID        INTEGER,
                    Confirmed    INTEGER DEFAULT 1
                )""")
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS SpotifyMemberPayments (
                    ID           SERIAL  PRIMARY KEY,
                    Member_ID    INTEGER NOT NULL REFERENCES SpotifyMembers(ID) ON DELETE CASCADE,
                    Amount       FLOAT   NOT NULL,
                    Payment_Date TEXT    NOT NULL,
                    TX_ID        INTEGER,
                    TX_Source    TEXT,
                    Note         TEXT,
                    Dismissed    INTEGER DEFAULT 0
                )""")
            self.connection.commit()



    def insert_bank_transaction(self,
                                Date: datetime,
                                Value_Date: datetime,
                                Name: str,
                                Ref: str,
                                Out: float,
                                Income: float,
                                Balance: float,
                                Source_file: str,
                                Extra_Info: str = "None",
                                Category: str = "NotCategorized"):
        '''
        Insert a new Bank transaction to local DB.
        BankTransactions are transaction taken from the BankTransaction File.
        '''

        query = """ INSERT INTO BankTransactions(
                Date,
                Value_Date,
                Name,
                Ref,
                Out,
                Income,
                Balance,
                Extra_Info,
                Source_file,
                Category)
            VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        self.cursor.execute(query, (
                                Date,
                                Value_Date,
                                Name,
                                Ref,
                                Out,
                                Income,
                                Balance,
                                Extra_Info,
                                Source_file,
                                Category)
                            )

    def insert_table_meta_data(self,
                               file_name: str,
                               file_format: str,
                               card_number: str,
                               initial_index: str,
                               initial_col: int,
                               row_count: int,
                               bad_rows: str):
        """
        Insert meta data about a table.
        A table could be one or more transactions taken from the same file and
        it is defined by the index of its first row, source file name and number of transactions.
        Tables are created according to specific parameters in the code.
        """
        self.cursor.execute("""
            INSERT INTO TableMeta(File_Name, Format, Card_Number, Initial_index, Initial_col, Row_count, Bad_rows)
            VALUES(%s, %s, %s, %s, %s, %s, %s)""", (file_name, file_format, card_number, initial_index, initial_col, row_count, bad_rows))

    def get_table_Meta(self, file_name: str, format_name: str, card_number: str ):
        """
        Return a list of table's meta data according to the given file name.
        """
        query = """ SELECT *
                    From TableMeta
                    WHERE File_name = %s
                    AND Format = %s
                    AND Card_number = %s
                """
        res = self.cursor.execute(query, (file_name, format_name, card_number, )).fetchall()
        res_dicts = []
        for item in res:
            res_dicts.append(dict(zip([d[0] for d in self.cursor.description], item)))
        return res_dicts

    def insert_card_transaction(self,
                                CardID: str,
                                Name: str,
                                Executed_Date: datetime,
                                Charge_Date: datetime,
                                Charge_Value: float,
                                Source_file: str,
                                Charge_Currency: str = "NotSpecified",
                                Transaction_Value: float = 0.00,
                                Value_Currency: str = "NotSpecified",
                                Extra_Info: str = "None",
                                Category: str = "NotCategorized"
                                ):
        '''
        Insert a new transaction to the data base.
        Currently, the transactions are inserted from the Files associated with credit files,
        into the Transactions data base.
        The function also checks it the associated credit card is present in the db.
        '''
        if not self.is_card_exists(CardID):
            utils.log(f'New card found: ->{CardID}<-', 'db')
            if not self.insert_card(CardID, "Auto Insertion"):
                return False
            utils.log(f'Card ID {CardID} has been added!', 'db')

        query = """ INSERT INTO CardTransactions(
                        CardID,
                        Name,
                        Executed_Date,
                        Charge_Date,
                        Charge_Value,
                        Charge_Currency,
                        Transaction_Value,
                        Value_Currency,
                        Extra_Info,
                        Source_file,
                        Category)
                    VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """
        self.cursor.execute(query, (
                                CardID,
                                Name,
                                Executed_Date,
                                Charge_Date,
                                Charge_Value,
                                Charge_Currency,
                                Transaction_Value,
                                Value_Currency,
                                Extra_Info,
                                Source_file,
                                Category)
                            )

    def insert_file(self,
                    name: str,
                    format_name: str,
                    card_number: str,
                    date: datetime,
                    new_trans_count: int,
                    trans_count: int):
        '''
        Insert a new file to local DB.
        @date: date stated in excel file.
        '''
        last_update = utils.date_ready(datetime.now().strftime("%d-%m-%Y"))
        self.cursor.execute(f"""
            INSERT INTO File(File_Name, Format, Card_Number, Date, New_Transactions, Transaction_count, Last_update)
            VALUES(%s, %s, %s, %s, %s, %s, %s)
            """, (name, format_name, card_number, date, new_trans_count, trans_count, last_update)
            )

    def set_new_trans_count(self, file_name: str, count: int) -> bool:
        self.cursor.execute("""UPDATE File
                               SET New_Transactions = %(count)s
                               WHERE File_Name = %(file_name)s""",
                            {'count': count,
                             'file_name': file_name})
        return True

    def set_transaction_count(self, file_name: str, format_name: str, card_number: str, count: int) -> bool:
        """Update Transaction_count once the real row count is known (see insert_file placeholder)."""
        self.cursor.execute("""UPDATE File
                               SET Transaction_count = %(count)s
                               WHERE File_Name = %(file_name)s AND Format = %(format_name)s AND Card_Number = %(card_number)s""",
                            {'count': count,
                             'file_name': file_name,
                             'format_name': format_name,
                             'card_number': card_number})
        return True

    @try_catch
    def is_card_exists(self, cardID: str) -> bool:
        ans = self.cursor.execute("""
                    SELECT 1
                    FROM Card
                    WHERE cardID = %s;
                """, (cardID,)).fetchone()
        return False if ans is None else True

    @try_catch
    def insert_card(self,
                    id: str,
                    description: str):
        '''
        Insert a new card to local DB.
        '''
        self.cursor.execute("""
            INSERT INTO Card VALUES(%s, %s)
            """, (id, description))

    def is_file_exists(self, file_name: str, file_format: str = None, card_number: str = '') -> bool:
        '''
        Returns True if a record with @file_name exists in the File table,
        False otherwise.

        In case file format is inserted, file existion will be checked according to both name and format.
        '''
        utils.log("warning.... card number is not being used..", 'warning')
        if file_format is None:
            ans = self.cursor.execute("""
                        SELECT 1
                        FROM File
                        WHERE File_Name = %s;
                    """, (file_name,)).fetchone()
            
        else:
            ans = self.cursor.execute("""
                        SELECT 1
                        FROM File
                        WHERE File_Name = %s
                        AND Format = %s;
                    """, (file_name, file_format,)).fetchone()

        return False if ans is None else True
   
    def is_file_exists_v2(self, file_format: str, card_number: str, date: datetime) -> bool:
        '''
        Returns True if a record with the input parameters exists in the File table,
        False otherwise.
        '''
        ans = self.cursor.execute("""
                    SELECT 1
                    FROM File
                    WHERE Format = %s
                    AND Card_Number = %s
                    AND Date = %s;
                """, (file_format, card_number, date,)).fetchone()

        return False if ans is None else True

    @try_catch
    def total_transactions(self, file_name):
        '''
        Returns True if a file with the given date exists.
        False otherwise.
        '''
        query = """ SELECT Transaction_count
                    FROM File
                    WHERE Name = %s;
                """
        return self.cursor.execute(query, (file_name,)).fetchone()[0]

    @try_catch
    def close(self):
        '''
        Close The connection to the database.
        '''
        conn = self._take_thread_connection()
        if conn is not None:
            DataBase._give_back(conn, close=True)
        DataBase.__instance = None

    # TODO: this function is currently not being used anywhere.
    def get_data_by_file_name(self, file_name: str, card_number: str):
        """
        return all transactions parsed from the file.
        """
        lst1 = self.cursor.execute("""
                                    SELECT ID,
                                        'BankTransactions' AS TableName,
                                        Name,
                                        Date, Value_Date,
                                        Ref, Out, Income, Balance,
                                        Category
                                    FROM BankTransactions
                                    WHERE source_file = %s"""
                                   , (file_name,)).fetchall()
        lst2 = self.cursor.execute("""
                                    SELECT ID,
                                        'CardTransactions' AS TableName,
                                        Name,
                                        CardID,
                                        Executed_Date, Charge_Date,
                                        Charge_Value, Charge_Currency,
                                        Transaction_Value, Value_Currency, Extra_info,
                                        Category
                                    FROM CardTransactions
                                    WHERE source_file = %s
                                    AND CardID = %s""", (file_name, card_number, )).fetchall()
        return lst1 + lst2
    
    @error_handler(default_return=-99999)
    def get_latest_Balance(self) -> int:
        """

        """
        row = self.cursor.execute("""SELECT Balance FROM BankTransactions
                                      WHERE Balance IS NOT NULL
                                      ORDER BY Date DESC, ID DESC
                                      LIMIT 1
                                   """).fetchone()
        return row[0] if row else None

    def get_all_splits(self) -> list:
        """Return all split records as a list of dicts."""
        rows = self.cursor.execute("""
            SELECT ID, Original_Table, Original_ID, Amount, Description, Category
            FROM TransactionSplits
        """).fetchall()
        return [{'split_id': r[0], 'orig_table': r[1], 'orig_id': r[2],
                 'amount': r[3], 'description': r[4] or '', 'category': r[5]}
                for r in rows]

    def apply_splits_to_df(self, df: pd.DataFrame, all_splits: list = None) -> pd.DataFrame:
        """Replace split-original rows with their individual split rows.

        `all_splits` is get_all_splits() when the caller already has it: a caller that splits several
        frames (bank and card) passes it once instead of paying a query per frame."""
        if df.empty:
            return df
        if all_splits is None:
            all_splits = self.get_all_splits()
        if not all_splits:
            return df
        if 'TableName' not in df.columns or 'ID' not in df.columns:
            return df
        split_keys = set((s['orig_table'], s['orig_id']) for s in all_splits)
        mask_orig = pd.Series(False, index=df.index)
        for tbl, oid in split_keys:
            mask_orig |= (df['TableName'] == tbl) & (df['ID'] == oid)
        if not mask_orig.any():
            return df
        df_clean = df[~mask_orig].copy()
        new_rows = []
        for _, orig_row in df[mask_orig].iterrows():
            tbl  = str(orig_row['TableName'])
            oid  = int(orig_row['ID'])
            my_splits = [s for s in all_splits
                         if s['orig_table'] == tbl and s['orig_id'] == oid]
            is_spending = (
                (tbl == 'BankTransactions' and float(orig_row.get('Out', 0) or 0) > 0) or
                (tbl == 'CardTransactions' and float(orig_row.get('Transaction_Value', 0) or 0) > 0)
            )
            for s in my_splits:
                sr = orig_row.copy()
                sr['ID']             = s['split_id']
                sr['_split_orig_id'] = oid
                sr['Category']       = s['category']
                if s['description']:
                    sr['Description'] = s['description']
                if tbl == 'BankTransactions':
                    sr['Out']    = s['amount'] if is_spending else 0
                    sr['Income'] = 0 if is_spending else s['amount']
                elif tbl == 'CardTransactions':
                    sr['Transaction_Value'] = s['amount'] if is_spending else -s['amount']
                    sr['Charge_Value']      = s['amount']
                new_rows.append(sr)
        if new_rows:
            return pd.concat([df_clean, pd.DataFrame(new_rows)], ignore_index=True)
        return df_clean

    def get_mortgage_payments(self, category: str, name_keyword: str) -> pd.DataFrame:
        """Return bank transactions whose Name contains name_keyword and Category matches.
        Returns columns: Date, Name, Amount (positive = money out)."""
        data = self.cursor.execute("""
            SELECT Date, Name, Out AS Amount
            FROM BankTransactions
            WHERE Category = %s
              AND Name ILIKE %s
              AND Out > 0
            ORDER BY Date ASC
        """, (category, f'%{name_keyword}%')).fetchall()
        return pd.DataFrame(data, columns=['Date', 'Name', 'Amount'])

    def get_all_category_transactions(self, category: str) -> pd.DataFrame:
        """Return all transactions (bank + card, with splits applied) for a category.
        Returns columns: Key ('Table:ID' / 'split:ID'), Date, Name, Out, Income, Description."""
        from src_utils.calculations import SimpleMath
        from datetime import datetime as _dt

        splits = self.get_all_splits()      # read once for both frames
        bank_raw = self.get_transactions('BankTransactions', category_filter=None, name_filter=None)
        bank_raw = self.apply_splits_to_df(bank_raw, splits)
        bank_raw = bank_raw[bank_raw['Category'] == category].reset_index(drop=True)

        card_raw = self.get_transactions('CardTransactions', category_filter=None, name_filter=None)
        card_raw = self.apply_splits_to_df(card_raw, splits)
        card_raw = card_raw[card_raw['Category'] == category].reset_index(drop=True)

        def _key(table, ids, split_col):
            """The housing-page key of each row: 'Table:ID', or 'split:ID' for a part of a split."""
            return [f"split:{int(i)}" if s else f"{table}:{int(i)}" for i, s in zip(ids, split_col)]

        bank_split = bank_raw['_split_orig_id'].notna() if '_split_orig_id' in bank_raw.columns else [False] * len(bank_raw)
        bank_df = pd.DataFrame({
            'Key':         _key('BankTransactions', bank_raw['ID'], bank_split),
            'Date':        bank_raw['Date'],
            'Name':        bank_raw['Name'],
            'Out':         bank_raw['Out'],
            'Income':      bank_raw['Income'],
            'Description': bank_raw['Description'] if 'Description' in bank_raw.columns else '',
        }) if not bank_raw.empty else pd.DataFrame(columns=['Key', 'Date', 'Name', 'Out', 'Income', 'Description'])

        if not card_raw.empty:
            card_proc = SimpleMath.process_prices(card_raw, date=_dt.now(), general_analysis=False)
            card_split = (set(card_raw.loc[card_raw['_split_orig_id'].notna(), 'ID'])
                          if '_split_orig_id' in card_raw.columns else set())
            card_result = pd.DataFrame({
                'Key':         _key('CardTransactions', card_proc['ID'], [i in card_split for i in card_proc['ID']]),
                'Date':        card_proc['Executed_Date'],
                'Name':        card_proc['Name'],
                'Out':         card_proc['Final_Value'].apply(lambda v: abs(float(v)) if v < 0 else 0.0),
                'Income':      card_proc['Final_Value'].apply(lambda v: float(v) if v > 0 else 0.0),
                'Description': card_proc['Description'] if 'Description' in card_proc.columns else '',
            })
            combined = pd.concat([bank_df, card_result], ignore_index=True)
        else:
            combined = bank_df

        combined['Date'] = pd.to_datetime(combined['Date'])
        return combined.sort_values('Date', ascending=False).reset_index(drop=True)

    def get_housing_spending(self, category: str) -> pd.DataFrame:
        """Return all Out (spending) entries for category across all time (bank + card, splits applied).
        Returns columns: Date, Name, Out."""
        from src_utils.calculations import SimpleMath
        from datetime import datetime as _dt

        bank_raw = self.get_transactions('BankTransactions', category_filter=None, name_filter=None)
        bank_raw = self.apply_splits_to_df(bank_raw)
        bank_raw = bank_raw[(bank_raw['Category'] == category) & (bank_raw['Out'] > 0)].reset_index(drop=True)

        card_raw = self.get_transactions('CardTransactions', category_filter=None, name_filter=None)
        card_raw = self.apply_splits_to_df(card_raw)
        card_raw = card_raw[card_raw['Category'] == category].reset_index(drop=True)

        bank_df = pd.DataFrame({
            'Date': bank_raw['Date'],
            'Name': bank_raw['Name'],
            'Out':  bank_raw['Out'],
        }) if not bank_raw.empty else pd.DataFrame(columns=['Date', 'Name', 'Out'])

        if not card_raw.empty:
            card_proc = SimpleMath.process_prices(card_raw, date=_dt.now(), general_analysis=False)
            spending = card_proc[card_proc['Final_Value'] < 0].copy()
            card_result = pd.DataFrame({
                'Date': spending['Executed_Date'],
                'Name': spending['Name'],
                'Out':  spending['Final_Value'].apply(lambda v: abs(float(v))),
            })
            combined = pd.concat([bank_df, card_result], ignore_index=True)
        else:
            combined = bank_df

        combined['Date'] = pd.to_datetime(combined['Date'])
        return combined.sort_values('Date').reset_index(drop=True)

    def get_housing_income(self, category: str) -> pd.DataFrame:
        """Return all Income (rent) entries for category across all time.
        Returns columns: Date, Name, Income."""
        data = self.cursor.execute("""
            SELECT Date, Name, Income
            FROM BankTransactions
            WHERE Category = %s
              AND Income > 0
            ORDER BY Date ASC
        """, (category,)).fetchall()
        return pd.DataFrame(data, columns=['Date', 'Name', 'Income'])

    def get_latest_balance_date(self):
        """Return the Date of the most recent BankTransactions row that has a Balance."""
        row = self.cursor.execute("""
            SELECT Date FROM BankTransactions
            WHERE Balance IS NOT NULL
            ORDER BY Date DESC, ID DESC
            LIMIT 1
        """).fetchone()
        return row[0] if row else None

    def get_balance_for_month(self, year: int, month: int):
        """Return the last BankTransactions balance for the given year/month, or None."""
        row = self.cursor.execute("""
            SELECT Balance FROM BankTransactions
            WHERE TO_CHAR(Date::timestamp, 'YYYY') = %s
              AND TO_CHAR(Date::timestamp, 'MM')   = %s
              AND Balance IS NOT NULL
            ORDER BY Date DESC, ID DESC
            LIMIT 1
        """, (str(year), str(month).zfill(2))).fetchone()
        return row[0] if row else None

    def get_gas_related(self, keys: list, year: str = "", month: str = ""):
        rows = []
        for k in keys:
            rows += self.cursor.execute("""
                                        SELECT transaction_date,business_name,amount FROM Transactions
                                        WHERE business_name = %s
                                        """, (k,)).fetchall()
        return rows

    def get_transactions_by_category(self, cat_name: str) -> pd.DataFrame:
        """
        Get all transactions by category name from both CardTrasactions and BankTransactions tables.
        Transactions format is:
        """
        data = self.cursor.execute("""
                                   SELECT
                                        'BankTransactions' AS TableName,
                                        ID,
                                        Name,
                                        Out AS "Out/Transaction_value",
                                        Income AS "Income/Charge_Value",
                                        Category,
                                        Description AS "Description/Charge_Currency",
                                        Reserved::text AS "Reserved/Value_Currency",
                                        Date AS "Date/Executed_Date",
                                        Value_Date AS "Value_Date/Charge_Date",
                                        Extra_Info
                                   FROM BankTransactions
                                   WHERE Category = %s
                                   UNION ALL
                                   SELECT
                                        'CardTransactions' AS TableName,
                                        ID,
                                        Name,
                                        Transaction_value,
                                        Charge_Value,
                                        Category,
                                        Charge_Currency,
                                        Value_Currency,
                                        Executed_Date,
                                        Charge_Date,
                                        Extra_info
                                   FROM CardTransactions
                                   WHERE Category = %s
                                   """,
                                   (cat_name, cat_name)).fetchall()
    
        return pd.DataFrame(data, columns=[d[0] for d in self.cursor.description])

    def get_monthly_earnings(self, year: int, month: int, category=None, name=None) -> pd.DataFrame:
        """
        The function receives a year, a month, a category name and a business name
        and returns all the Spending transactions associated with the given categories and/or bussiness
        in the given date in the same month only. 
        If category is None, transaction will not be filtered by category.
        If business name is None, transaction will not be filtered by category.
        """
        import calendar
        last_day = calendar.monthrange(year, month)[1]
        day1 = datetime(year, month, 1).strftime('%Y-%m-%d %H:%M:%S')
        day2 = datetime(year, month, last_day).strftime('%Y-%m-%d %H:%M:%S')

        # (Transaction_Value*Charge_Value < 0 
        # AND Charge_Date >= %s AND Charge_Date <= %s)
        # This section is ment for retriving refund issued to the credit card.
        data = self.cursor.execute("""
                                    SELECT
                                        ID,
                                        'BankTransactions' AS TableName,
                                        Ref AS "Ref/CardID",
                                        Name,
                                        Date AS "Date/Executed_Date",
                                        Value_Date AS "Value_Date/Charge_Date",
                                        Out AS "Out/Transaction_value",
                                        Income AS "Income/Charge_Value",
                                        Description AS "Description/Charge_Currency",
                                        Reserved::text AS "Reserved/Value_Currency",
                                        Category,
                                        Extra_Info,
                                        Source_file
                                    FROM BankTransactions
                                    WHERE Date >= %s
                                    AND Date <= %s
                                    AND Income != 0
                                    AND (Category != %s OR Category IS NULL)
                                    UNION ALL
                                    SELECT
                                        ID,
                                        'CardTransactions' AS TableName,
                                        CardID,
                                        Name,
                                        Executed_Date,
                                        Charge_Date,
                                        Transaction_Value,
                                        Charge_Value,
                                        Charge_Currency,
                                        Value_Currency,
                                        Category,
                                        Extra_Info,
                                        Source_file
                                    FROM CardTransactions
                                    WHERE (Executed_Date >= %s
                                    AND Executed_Date <= %s
                                    AND Transaction_Value < 0)
                                    OR (Transaction_Value*Charge_Value < 0 
                                    AND Charge_Date >= %s AND Charge_Date <= %s)
                                    """, (day1, day2, "אשראי", day1, day2, day1, day2)).fetchall()
        
        df = pd.DataFrame(data, columns=[d[0] for d in self.cursor.description])
        if category is not None:
            df = df[df['Category'] == category]

        if name is not None:
            df = df[df['Name'] == name]

        return df

    def get_monthly_spendings(self, year: int, month: int, category=None, name=None) -> pd.DataFrame:
        """
        The function receives a year, a month, a category name and a business name.
        and returns all the Earnings transactions associated with the given categories and or business name
        in the given date in the same month only. 
        If category is None, transaction will not be filtered by category.
        If business name is None, transaction will not be filtered by category.
        """
        import calendar
        
        # When looking for spendings. transaction will be queried by the date they will be 
        # effective in the bank account and not by the date they were exectued.
        # That is why, when given month x, we will search for transactions in month x + 1

        last_day = calendar.monthrange(year, month)[1]
        b_init = datetime(year, month, 1).strftime('%Y-%m-%d %H:%M:%S')
        b_end = datetime(year, month, last_day).strftime('%Y-%m-%d %H:%M:%S')
        next_month =  utils.next_month(datetime(year, month, 1)).month
        next_month = '0' + str(next_month) if len(str(next_month)) == 1 else str(next_month)
        current_month = '0' + str(month) if len(str(month)) == 1 else str(month)
        next_year = f"{utils.next_month(datetime(year, month, 1)).year}"
        
        # last_day = calendar.monthrange(fit_year, fit_month)[1]
        # bt_init = datetime(fit_year, fit_month, 1).strftime('%Y-%m-%d %H:%M:%S')
        # bt_end = datetime(fit_year, fit_month, last_day).strftime('%Y-%m-%d %H:%M:%S')
        # Notes about the sql command:
        # in the cardtransaction table:
        #   1. The following condition might not be relevant: (Executed_Date >= %s AND Executed_Date <= %s)
        #   2. Card transaction which represent spendings will always be positive.
        data = self.cursor.execute("""
                                    SELECT
                                        'BankTransactions' AS TableName,
                                        ID,
                                        Ref AS "Ref/CardID",
                                        Name,
                                        Date AS "Date/Executed_Date",
                                        Value_Date AS "Value_Date/Charge_Date",
                                        Out AS "Out/Transaction_value",
                                        Income AS "Income/Charge_Value",
                                        Description AS "Description/Charge_Currency",
                                        Reserved::text AS "Reserved/Value_Currency",
                                        Category,
                                        Extra_Info,
                                        Source_file
                                    FROM BankTransactions
                                    WHERE Date >= %s
                                    AND Date <= %s
                                    AND Out != 0
                                    AND (Category != %s OR Category IS NULL)
                                    UNION ALL
                                    SELECT
                                        'CardTransactions' AS TableName,
                                        ID,
                                        CardID,
                                        Name,
                                        Executed_Date,
                                        Charge_Date,
                                        Transaction_Value,
                                        Charge_Value,
                                        Charge_Currency,
                                        Value_Currency,
                                        Category,
                                        Extra_Info,
                                        Source_file
                                    FROM CardTransactions
                                    WHERE Transaction_Value > 0 AND (
                                        (Executed_Date >= %s AND Executed_Date <= %s)
                                        OR 
                                        (TO_CHAR(Charge_Date::timestamp, 'MM') = %s and TO_CHAR(Charge_Date::timestamp, 'YYYY') = %s)
                                        OR
                                        (TO_CHAR(Charge_Date::timestamp, 'MM') = %s and TO_CHAR(Charge_Date::timestamp, 'YYYY') = %s)
                                    )
                                    """, (b_init, b_end, "אשראי", b_init, b_end, next_month, next_year, current_month, year,)).fetchall()
        df = pd.DataFrame(data, columns=[d[0] for d in self.cursor.description])
        if category is not None:
            df = df[df['Category'] == category]
        
        if name is not None:
            df = df[df['Name'] == name]
        
        return df

    # Query NOTE: Executed_Date > 0 (In the CardTransaction table) represents only Negative transaction since Negative transactions
    # appears with a positive value in the Card table.

    def get_earnings(self, category=None) -> pd.DataFrame:
        """
        The function receives a category and returns all earnings transactions that are associated with this category.
        If category argument is None - all spending trasnactions will be returned.
        the dataframed format fits the process_prices function.
        """
        if not (isinstance(category, str) or category is None):
            utils.log("Argument input error in 'get_spendings'", "error")

        data = self.cursor.execute("""
                                    SELECT
                                        ID,
                                        'BankTransactions' AS TableName,
                                        Ref AS "Ref/CardID",
                                        Name,
                                        Date AS "Date/Executed_Date",
                                        Value_Date AS "Value_Date/Charge_Date",
                                        Out AS "Out/Transaction_value",
                                        Income AS "Income/Charge_Value",
                                        Description AS "Description/Charge_Currency",
                                        Reserved::text AS "Reserved/Value_Currency",
                                        Category,
                                        Extra_Info,
                                        Source_file
                                    FROM BankTransactions
                                    WHERE 
                                            Income != 0
                                        AND Category != %s 
                                    UNION ALL
                                    SELECT
                                        ID,
                                        'CardTransactions' AS TableName,
                                        CardID,
                                        Name,
                                        Executed_Date,
                                        Charge_Date,
                                        Transaction_Value,
                                        Charge_Value,
                                        Charge_Currency,
                                        Value_Currency,
                                        Category,
                                        Extra_Info,
                                        Source_file
                                    FROM CardTransactions
                                    WHERE 
                                        Charge_Value < 0
                                    """, ("אשראי", )).fetchall()
        
        df = pd.DataFrame(data, columns=[d[0] for d in self.cursor.description])
        if category is not None:
            df = df[df['Category'] == category]
        
        return df

    def get_spendings(self, category=None) -> pd.DataFrame:
        """
        The function receives a category and returns all spending transactions that are associated with this category.
        If category argument is None - all spending trasnactions will be returned.
        the dataframed format fits the process_prices function.
        """
        if not (isinstance(category, str) or category is None):
            utils.log("Argument input error in 'get_spendings'", "error")

        data = self.cursor.execute("""
                                    SELECT
                                        'BankTransactions' AS TableName,
                                        Ref AS "Ref/CardID",
                                        Name,
                                        Date AS "Date/Executed_Date",
                                        Value_Date AS "Value_Date/Charge_Date",
                                        Out AS "Out/Transaction_value",
                                        Income AS "Income/Charge_Value",
                                        Description AS "Description/Charge_Currency",
                                        Reserved::text AS "Reserved/Value_Currency",
                                        Category,
                                        Extra_Info,
                                        Source_file
                                    FROM BankTransactions
                                    WHERE 
                                        Out != 0
                                        AND (Category != %s OR Category IS NULL)
                                    UNION ALL
                                    SELECT
                                        'CardTransactions' AS TableName,
                                        CardID,
                                        Name,
                                        Executed_Date,
                                        Charge_Date,
                                        Transaction_Value,
                                        Charge_Value,
                                        Charge_Currency,
                                        Value_Currency,
                                        Category,
                                        Extra_Info,
                                        Source_file
                                    FROM CardTransactions
                                    WHERE 
                                        Charge_Value > 0 
                                        """, ("אשראי", )).fetchall()      
        df = pd.DataFrame(data, columns=[d[0] for d in self.cursor.description])
        if category is not None:
            df = df[df['Category'] == category]

        return df  

    @check_for_empty_df
    def get_transactions(self, table: Literal['BankTransactions', 'CardTransactions'],
                                        category_filter: Optional[str],
                                        name_filter: Optional[str]) -> pd.DataFrame:
        """
        get all transactions from the given table that fit the given filters.
        function is process_proces ready.

        Args:
            table (Literal['BankTransactions', 'CardTransactions']): the table to query from.
            category_filter (Optional[str]): if not None, filter by this category.
            name_filter (Optional[str]): if not None, filter by this business name.
        Returns:
            pd.DataFrame: dataframe of the queried transactions.
        """

        if table not in ['BankTransactions', 'CardTransactions']:
            utils.log(f"Bad input {table} in 'get_all_bank_transactions' in DataBase class", "error")

        query = f"""
                SELECT *, '{table}' AS TableName
                FROM {table}
                """ 
        query_values = [] 
        query_parts = []

        if not ((category_filter is None or category_filter == "") and 
                (name_filter is None or name_filter == "")):
            query += "WHERE "

        if category_filter is not None and category_filter != "":
            query_parts.append("category = %s")
            query_values.append(category_filter)

        if name_filter is not None and name_filter != "":
            query_parts.append("name = %s")
            query_values.append(name_filter)

        query += " AND ".join(query_parts)
        return pd.DataFrame(self.cursor.execute(query, query_values).fetchall(),
                            columns=[d[0] for d in self.cursor.description])
        
    # def get_transactions(self, category=None, business=None):
    #     """
    #     get all transactions that fit the given filters.
    #     function is process_proces ready.
    #     """
    #     if not (isinstance(category, str) or category is None):
    #         utils.log("Argument input 'category' error in 'get_transactions'", "error")
        
    #     if not (isinstance(business, str) or business is None):
    #         utils.log("Argument input 'business' error in 'get_transactions'", "error")

    #     data = self.cursor.execute("""
    #                                 SELECT
    #                                     'BankTransactions' AS TableName,
    #                                     Ref AS "Ref/CardID",
    #                                     Name,
    #                                     Date AS "Date/Executed_Date",
    #                                     Value_Date AS "Value_Date/Charge_Date",
    #                                     Out AS "Out/Transaction_value",
    #                                     Income AS "Income/Charge_Value",
    #                                     Description AS "Description/Charge_Currency",
    #                                     Reserved AS "Reserved/Value_Currency",
    #                                     Category,
    #                                     Extra_Info,
    #                                     Source_file,
    #                                     Description
    #                                 FROM BankTransactions
    #                                 WHERE Category != %s
    #                                 UNION ALL
    #                                 SELECT
    #                                     'CardTransactions' AS TableName,
    #                                     CardID,
    #                                     Name,
    #                                     Executed_Date,
    #                                     Charge_Date,
    #                                     Transaction_Value,
    #                                     Charge_Value,
    #                                     Charge_Currency,
    #                                     Value_Currency,
    #                                     Category,
    #                                     Extra_Info,
    #                                     Source_file,
    #                                     Description
    #                                 FROM CardTransactions
    #                                     """, ("אשראי", )).fetchall()  
    #     df = pd.DataFrame(data, columns=[d[0] for d in self.cursor.description])
        
    #     if category is not None:
    #         df = df[df['Category'] == category]
        
    #     if business is not None:
    #         df = df[df['Name'] == business]

    #     return df

    def get_visa_transactions(self):
        """
        """
        items = []
        for word in Local.VISA_KEY_WORDS:
            items += self.cursor.execute("""
                                        SELECT Date,Source_Dest,Amount,Balance FROM BankTransactions
                                        WHERE Source_Dest = %s
                                        """, (word,)).fetchall()
        return items

    def get_file_names(self):
        """
        """
        res = self.cursor.execute("""
                                    SELECT File_Name, Format, Card_Number, Last_update
                                    From File
                                    """).fetchall()
        return [tup[0:4] for tup in res] # to get result as list

    def get_file_names_by(self, format_name: str, card_number: str):
        """
        get file names by format name and card,
        can return more than one file.
        """
        res = self.cursor.execute("""
                                    SELECT File_Name
                                    FROM File
                                    WHERE Format = %s
                                    AND Card_Number = %s
                                    """, (format_name, card_number,)).fetchall()
        
        return [tup[0] for tup in res] # to get result as list

    # ── Updating a stored credit-card file with a newer copy (file_update_service.py) ──────────
    def ensure_file_update_columns(self) -> None:
        """Add the columns that mark a File row as updated over an existing file, once.

        Updated_At: when it was last updated; Update_Kind: 'update' (rows merged, work kept) or
        'replace' (everything swapped); Update_Added / _Changed / _Removed: the rows that update changed."""
        if DataBase.__file_update_ready:
            return
        for col, typ in (('Updated_At', 'TIMESTAMP'), ('Update_Kind', 'TEXT'), ('Update_Added', 'INT'),
                         ('Update_Changed', 'INT'), ('Update_Removed', 'INT')):
            self.cursor.execute(f"ALTER TABLE File ADD COLUMN IF NOT EXISTS {col} {typ}")
        # One row per update/replace, kept after the old file's own entry is gone: what the file was
        # before (name, rows, when stored) and what the update did. Keyed by the statement's identity
        # (format, card, month) because the file's name can change from one update to the next.
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS FileUpdateHistory (
                ID            SERIAL    PRIMARY KEY,
                Updated_At    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                Format        TEXT      NOT NULL,
                Card_Number   TEXT      NOT NULL,
                Month_Date    DATE      NOT NULL,
                Kind          TEXT      NOT NULL,
                Old_File_Name TEXT      NOT NULL,
                New_File_Name TEXT      NOT NULL,
                Old_Rows      INT,
                Old_Tagged    INT,
                Old_Saved_On  DATE,
                New_Rows      INT,
                Added         INT,
                Changed       INT,
                Removed       INT,
                Trash_Name    TEXT
            )
        """)
        self.connection.commit()
        DataBase.__file_update_ready = True

    def get_file_update_history(self) -> list:
        """Every recorded update, newest first, as dicts (see the FileUpdateHistory table)."""
        self.ensure_file_update_columns()
        rows = self.cursor.execute("""
            SELECT Updated_At, Format, Card_Number, Month_Date, Kind, Old_File_Name, New_File_Name, Old_Rows,
                   Old_Tagged, Old_Saved_On, New_Rows, Added, Changed, Removed, Trash_Name
            FROM FileUpdateHistory ORDER BY ID DESC
        """).fetchall()
        self.connection.commit()
        keys = ('at', 'format', 'card', 'month', 'kind', 'old_name', 'new_name', 'old_rows', 'old_tagged',
                'old_saved_on', 'new_rows', 'added', 'changed', 'removed', 'trash_name')
        return [dict(zip(keys, r)) for r in rows]

    _FILE_ROW_COLS = ('File_Name', 'Format', 'Card_Number', 'Date', 'New_Transactions', 'Transaction_count',
                      'Last_update', 'Updated_At')

    def _file_row(self, row) -> dict:
        return dict(zip(('name', 'format', 'card', 'date', 'new_transactions', 'transaction_count', 'last_update',
                         'updated_at'), row))

    def get_files_by_name(self, file_name: str) -> list:
        """The File rows with this name (one per format/card), as dicts: name, format, card, date, ..."""
        self.ensure_file_update_columns()
        rows = self.cursor.execute(
            "SELECT " + ', '.join(self._FILE_ROW_COLS) + " FROM File WHERE File_Name = %s", (file_name,)).fetchall()
        self.connection.commit()
        return [self._file_row(r) for r in rows]

    def get_files_by_identity(self, format_name: str, card_number: str, date) -> list:
        """The File rows of the same format, card and month — the same statement stored under any name."""
        self.ensure_file_update_columns()
        rows = self.cursor.execute(
            "SELECT " + ', '.join(self._FILE_ROW_COLS) + " FROM File WHERE Format = %s AND Card_Number = %s AND Date = %s",
            (format_name, card_number, date)).fetchall()
        self.connection.commit()
        return [self._file_row(r) for r in rows]

    def get_card_file_transactions(self, source_file: str, card_number: str) -> list:
        """The CardTransactions rows read from `source_file`, oldest ID (= file order) first, as dicts with
        the compared columns plus id, category, description."""
        rows = self.cursor.execute("""
            SELECT ID, CardID, Name, Executed_Date, Charge_Date, Charge_Value, Charge_Currency,
                   Transaction_Value, Value_Currency, Extra_Info, Category, Description
            FROM CardTransactions WHERE Source_file = %s AND CardID = %s ORDER BY ID
        """, (source_file, card_number)).fetchall()
        self.connection.commit()
        keys = ('id', 'cardid', 'name', 'executed_date', 'charge_date', 'charge_value', 'charge_currency',
                'transaction_value', 'value_currency', 'extra_info', 'category', 'description')
        return [dict(zip(keys, r)) for r in rows]

    def get_card_tx_links(self, ids: list) -> dict:
        """{transaction id: [what refers to it]} for the card transactions that other features point at —
        a split, a timeline event, a bill entry, a recurring-charge exclusion, a division, a Spotify
        payment or a housing payment kind. Deleting such a row would silently break that link."""
        links = {}
        if not ids:
            return links

        def mark(rows, kind):
            for (tx_id,) in rows:
                try:
                    links.setdefault(int(tx_id), []).append(kind)
                except (TypeError, ValueError):
                    pass

        q = self.cursor.execute
        mark(q("SELECT Original_ID FROM TransactionSplits WHERE Original_Table = 'CardTransactions' "
               "AND Original_ID = ANY(%s)", (ids,)).fetchall(), 'split')
        mark(q("SELECT Transaction_ID FROM TimelineEventTransactions WHERE Transaction_Table = 'CardTransactions' "
               "AND Transaction_ID = ANY(%s)", (ids,)).fetchall(), 'timeline')
        mark(q("SELECT Transaction_ID FROM BillEntries WHERE Transaction_Table = 'CardTransactions' "
               "AND Transaction_ID = ANY(%s)", (ids,)).fetchall(), 'bill')
        mark(q("SELECT Secondary_Transaction_ID FROM BillEntries WHERE Secondary_Transaction_Table = 'CardTransactions' "
               "AND Secondary_Transaction_ID = ANY(%s)", (ids,)).fetchall(), 'bill')
        mark(q("SELECT Tx_ID FROM RecurringExcludedTransactions WHERE Table_Name = 'CardTransactions' "
               "AND Tx_ID = ANY(%s)", (ids,)).fetchall(), 'recurring')
        mark(q("SELECT DevisionOfCard FROM DevisionTransactions WHERE DevisionOfCard = ANY(%s)", (ids,)).fetchall(),
             'division')
        mark(q("SELECT Tx_ID FROM SpotifyMemberPayments WHERE Tx_Source = 'CardTransactions' AND Tx_ID = ANY(%s)",
               (ids,)).fetchall(), 'spotify')
        self.connection.commit()
        housing = q("SELECT Tx_Key FROM HousingTxKinds WHERE Tx_Key LIKE 'CardTransactions:%%'").fetchall() \
            if self._table_exists('housingtxkinds') else []
        wanted = set(ids)
        for (key,) in housing:
            try:
                tx_id = int(key.split(':', 1)[1])
            except (IndexError, ValueError):
                continue
            if tx_id in wanted:
                links.setdefault(tx_id, []).append('housing')
        self.connection.commit()
        return links

    def _table_exists(self, lower_name: str) -> bool:
        row = self.cursor.execute("SELECT to_regclass(%s)", (lower_name,)).fetchone()
        return bool(row and row[0])

    def apply_card_file_update(self, plan: dict) -> None:
        """Make the stored credit-card file equal to the new one, in one transaction.

        plan (built by file_update_service):
          old_name / new_name, format, card, date          the stored file and what it becomes
          keep:    [{'id', 'record' | None}]               rows that stay (record = new values for a changed row)
          add:     [record]                                new rows to insert
          delete:  [id]                                    stored rows to remove
          meta:    [TableMeta dict]                        the new file's tables
          counts:  {'transactions', 'new', 'added', 'changed', 'removed'}, kind: 'update' | 'replace'
        Nothing is changed when anything fails (the transaction is rolled back and the error re-raised).
        """
        self.ensure_file_update_columns()
        old, new = plan['old_name'], plan['new_name']
        fmt, card, date = plan['format'], plan['card'], plan['date']
        c = self.cursor
        try:
            if old != new:
                c.execute("""INSERT INTO File(File_Name, Format, Card_Number, Date, New_Transactions,
                                              Transaction_count, Last_update)
                             VALUES (%s, %s, %s, %s, %s, %s, CURRENT_DATE)""",
                          (new, fmt, card, date, plan['counts']['new'], plan['counts']['transactions']))
            else:
                c.execute("""UPDATE File SET Date = %s, New_Transactions = %s, Transaction_count = %s,
                                             Last_update = CURRENT_DATE
                             WHERE File_Name = %s AND Format = %s AND Card_Number = %s""",
                          (date, plan['counts']['new'], plan['counts']['transactions'], new, fmt, card))
            c.execute("DELETE FROM TableMeta WHERE File_Name = %s AND Format = %s AND Card_Number = %s",
                      (old, fmt, card))
            for m in plan['meta']:
                c.execute("""INSERT INTO TableMeta(File_Name, Format, Card_Number, Initial_index, Initial_col,
                                                   Row_count, Bad_rows) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                          (new, fmt, card, m['Initial_index'], m['Initial_col'], m['Row_count'], m['Bad_rows']))

            if plan['delete']:
                c.execute("DELETE FROM TransactionSplits WHERE Original_Table = 'CardTransactions' "
                          "AND Original_ID = ANY(%s)", (plan['delete'],))
                c.execute("DELETE FROM CardTransactions WHERE ID = ANY(%s)", (plan['delete'],))
            kept_ids = [k['id'] for k in plan['keep']]
            if kept_ids and old != new:
                c.execute("UPDATE CardTransactions SET Source_file = %s WHERE ID = ANY(%s)", (new, kept_ids))
            for k in plan['keep']:
                r = k.get('record')
                if r:       # same purchase, values corrected by the card company: update in place, keep the work
                    c.execute("""UPDATE CardTransactions SET Name = %s, Executed_Date = %s, Charge_Date = %s,
                                        Charge_Value = %s, Charge_Currency = %s, Transaction_Value = %s,
                                        Value_Currency = %s, Extra_Info = %s WHERE ID = %s""",
                              (r['name'], r['executed_date'], r['charge_date'], r['charge_value'],
                               r['charge_currency'], r['transaction_value'], r['value_currency'],
                               r['extra_info'], k['id']))
            for r in plan['add']:
                self.insert_card_transaction(CardID=r['cardid'], Name=r['name'], Executed_Date=r['executed_date'],
                                             Charge_Date=r['charge_date'], Charge_Value=r['charge_value'],
                                             Source_file=new, Charge_Currency=r['charge_currency'],
                                             Transaction_Value=r['transaction_value'],
                                             Value_Currency=r['value_currency'], Extra_Info=r['extra_info'])
            if old != new:
                c.execute("DELETE FROM File WHERE File_Name = %s AND Format = %s AND Card_Number = %s",
                          (old, fmt, card))
            h = plan.get('history')
            if h:
                c.execute("""INSERT INTO FileUpdateHistory(Format, Card_Number, Month_Date, Kind, Old_File_Name,
                                 New_File_Name, Old_Rows, Old_Tagged, Old_Saved_On, New_Rows, Added, Changed,
                                 Removed, Trash_Name)
                             VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                          (fmt, card, date, plan['kind'], old, new, h['old_rows'], h['old_tagged'],
                           h['old_saved_on'], h['new_rows'], plan['counts']['added'], plan['counts']['changed'],
                           plan['counts']['removed'], h['trash_name']))
            n = plan['counts']
            if plan['kind'] == 'replace' or n['added'] or n['changed'] or n['removed']:
                c.execute("""UPDATE File SET Updated_At = CURRENT_TIMESTAMP, Update_Kind = %s, Update_Added = %s,
                                             Update_Changed = %s, Update_Removed = %s
                             WHERE File_Name = %s AND Format = %s AND Card_Number = %s""",
                          (plan['kind'], n['added'], n['changed'], n['removed'], new, fmt, card))
            self.commit_changes()
        except Exception:
            self.connection.rollback()
            raise

    def drop_file(self, file_name: str, format_name: str, card_number: str):
        """
        Remove the entries associated with the file name from the db (and its update history).
        TableMeta has a foreign key onto File, so its rows go first and the File row last.
        """
        self.ensure_file_update_columns()
        self.cursor.execute("""
                            DELETE FROM FileUpdateHistory
                            WHERE (Format, Card_Number, Month_Date) IN
                                  (SELECT Format, Card_Number, Date FROM File
                                   WHERE File_Name = %s AND Format = %s AND Card_Number = %s)
                            """, (file_name, format_name, card_number,))
        self.cursor.execute("""
                            DELETE
                            From TableMeta
                            WHERE File_Name = %s
                            AND Format = %s
                            AND Card_Number = %s
                            """, (file_name, format_name, card_number, ))
        self.cursor.execute("""
                            DELETE
                            From BankTransactions
                            WHERE source_file = %s
                            """, (file_name,))
        self.cursor.execute("""
                            DELETE
                            From CardTransactions
                            WHERE source_file = %s
                            AND CardID = %s
                            """, (file_name, card_number,))
        self.cursor.execute("""
                            DELETE
                            From File
                            WHERE File_Name = %s
                            AND Format = %s
                            AND Card_Number = %s
                            """, (file_name, format_name, card_number,))

    def get_untagged(self, table: str = None) -> Tuple[list, list]:
        """
        Get all untagged items in database.
        An untagged item is a transaction with no category.
        If table is specified as 'BankTransactions' or 'CardTransactions', only return untagged entries from that table.
        Otherwise, return both as before.
        """
        valid_tables = [None, "BankTransactions", "CardTransactions"]
        if table not in valid_tables:
            from src_utils.utils import utils
            utils.log(f"Invalid table argument '{table}' in get_untagged. Must be one of {valid_tables}.", "error")

        if table == "BankTransactions":
            res = self.cursor.execute("""
                                    SELECT
                                        'BankTransactions' as TableName,
                                        ID,
                                        Date,
                                        Name,
                                        Ref,
                                        Out,
                                        Income,
                                        Extra_Info,
                                        Source_file,
                                        Null
                                    FROM BankTransactions
                                    WHERE Category = 'NotCategorized'
                                    ORDER BY ID DESC
                                """).fetchall()
            desc = [d[0] for d in self.cursor.description]
            self.connection.commit()
            return res, desc
        elif table == "CardTransactions":
            res = self.cursor.execute("""
                                    SELECT
                                        'CardTransactions' AS TableName,
                                        ID,
                                        Executed_Date,
                                        Name,
                                        CardID AS "CardID/Ref",
                                        Charge_Value AS "Charge_Value/Out",
                                        Transaction_Value AS "Transaction_Value/Income" ,
                                        Extra_Info,
                                        Source_file,
                                        Charge_Currency
                                    FROM CardTransactions
                                    WHERE Category = 'NotCategorized'
                                    ORDER BY ID DESC
                                """).fetchall()
            desc = [d[0] for d in self.cursor.description]
            self.connection.commit()
            return res, desc
        else:
            res1 = self.cursor.execute("""
                                    SELECT
                                        'BankTransactions' as TableName,
                                        ID,
                                        Date,
                                        Name,
                                        Ref,
                                        Out,
                                        Income,
                                        Extra_Info,
                                        Source_file,
                                        Null
                                    FROM BankTransactions
                                    WHERE Category = 'NotCategorized'
                                    ORDER BY ID DESC
                                """).fetchall()
            res2 = self.cursor.execute("""
                                    SELECT
                                        'CardTransactions' AS TableName,
                                        ID,
                                        Executed_Date,
                                        Name,
                                        CardID AS "CardID/Ref",
                                        Charge_Value AS "Charge_Value/Out",
                                        Transaction_Value AS "Transaction_Value/Income" ,
                                        Extra_Info,
                                        Source_file,
                                        Charge_Currency
                                    FROM CardTransactions
                                    WHERE Category = 'NotCategorized'
                                    ORDER BY ID DESC
                                """).fetchall()
            # Sortion order is made for better handling of tagging
            # x[2] is the location of the Date
            sorted_list = sorted(res1 + res2, key=lambda x: x[2], reverse=True)
            desc = [d[0] for d in self.cursor.description]
            self.connection.commit()
            return sorted_list, desc

    @validate_table_name
    def set_category(self, table_name: str, id: int, category: str):
        """
        Set a tag for a transaction with a given id.
        """
        match table_name:
            case "CardTransactions":
                self.cursor.execute("""
                                    UPDATE CardTransactions
                                    SET Category = %s, Tagged_At = CURRENT_TIMESTAMP
                                    WHERE ID = %s
                                    """, (category, id,))
            case "BankTransactions":
                self.cursor.execute("""
                                    UPDATE BankTransactions
                                    SET Category = %s, Tagged_At = CURRENT_TIMESTAMP
                                    WHERE ID = %s
                                    """, (category, id,))
            case _:
                utils.log(f"Bad input {table_name} in 'set_category' in DataBase class", "error")

    def tag_direct_bank_withdrawals(self, since_date, keywords: list, category: str) -> int:
        """
        Tag BankTransactions rows that are themselves direct (no-card) cash
        withdrawals — e.g. a branch machine ("סניפומט") withdrawal, which never
        has a matching "משיכת מזומנים" row in CardTransactions and so is invisible
        to the card<->bank withdrawal matcher.

        Only touches rows dated on/after @since_date (not retroactive) that are
        still NotCategorized, have money actually leaving the account (Out > 0),
        and whose Name contains one of @keywords. Returns the number tagged.
        """
        if not keywords:
            return 0
        name_conditions = ' OR '.join(['Name ILIKE %s'] * len(keywords))
        params = [category, since_date] + [f'%{kw}%' for kw in keywords]
        self.cursor.execute(f"""
            UPDATE BankTransactions
            SET Category = %s, Tagged_At = CURRENT_TIMESTAMP
            WHERE Category = 'NotCategorized'
              AND Out > 0
              AND Date >= %s
              AND ({name_conditions})
        """, params)
        count = self.cursor.rowcount
        if count:
            self.commit_changes()
        else:
            self.connection.commit()    # runs on every AppManager(): nothing tagged, so no page is stale
        return count

    @validate_table_name
    def set_description(self, table_name: str, id: int, description: str):
        """
        Set a description for a transaction with a given id.
        """
        query = """
                    UPDATE {}
                    SET Description = %s
                    WHERE ID = %s
                """.format(table_name)
        
        self.cursor.execute(query, (description, id))

    def get_transactions_by_name(self, table_name: str, name: str) -> pd.DataFrame:
        """
        Get All transactions from the given table that has the same exact name.
        """
        query = """
                    SELECT *
                    FROM {}
                    WHERE Name = %s
                """.format(table_name)
        return pd.DataFrame(self.cursor.execute(query, (name,)).fetchall(), columns=[d[0] for d in self.cursor.description])

    @validate_table_name
    def get_by_name_uncategorized(self, table_name: str, name: str) -> pd.DataFrame:
        """
        WARNING - The function only returns transactions with no category.
        Get All transactions from the given table that has the same exact name.
        """
        query = """
                    SELECT *
                    FROM {}
                    WHERE Name = %s
                    AND Category = 'NotCategorized'
                    """.format(table_name)
        return pd.DataFrame(self.cursor.execute(query, (name,)).fetchall(), columns=[d[0] for d in self.cursor.description])

    def get_file_table(self) -> pd.DataFrame:

        data = self.cursor.execute("""
                                    SELECT *
                                    FROM File
                                    """).fetchall()
        return pd.DataFrame(data=data, columns=[d[0] for d in self.cursor.description])

    def get_file_format(self, name: str) -> str:
        return self.cursor.execute("""
                                   SELECT Description
                                   FROM file
                                   WHERE Name = %s
                                   """, (name,)).fetchone()[0]

    def set_transaction_description(self, desc: str, TableName: str, id: int) -> None:
        """
        The function sets the description field of the trasaction Given its id and table.
        """
        query = """
                    UPDATE {}
                    SET Description = %s
                    WHERE ID = %s
                """.format(TableName)
        self.cursor.execute(query, (desc, id))

    def card_sum(self, date: datetime) -> pd.DataFrame:
        """
        The function Receives a datetime object and returns a dataframe object.
        The data frame will include card types transactions from all cards in the database
        which were exectued in the month of the given date.
        The function was written particularly for the card verification feature.
        """
        m_i = '0' + str(date.month) if len(str(date.month)) == 1 else str(date.month)
        y_i = str(date.year)
        m_ip1, y_ip1 = utils.next_month(date).month, str(utils.next_month(date).year)
        m_im1, y_im1 = utils.previous_month(date).month, str(utils.previous_month(date).year)
        # y_i might be equal to y_ip1
        m_ip1 = '0' + str(m_ip1) if len(str(m_ip1)) == 1 else str(m_ip1)
        m_im1 = '0' + str(m_im1) if len(str(m_im1)) == 1 else str(m_im1)

        # Executed_Date AS "Date/Executed_Date",
        # Charge_Date AS "Value_Date/Charge_Date"
        # AS key word is added in order to match the 'process_prices' function
        data = self.cursor.execute("""
                            SELECT 'CardTransactions' AS TableName,
                                   CardID,
                                   Executed_Date AS "Date/Executed_Date",
                                   Charge_Date AS "Value_Date/Charge_Date",
                                   Charge_Value AS "Income/Charge_Value",
                                   Charge_Currency AS "Description/Charge_Currency",
                                   Value_Currency AS "Reserved/Value_Currency",
                                   Transaction_Value AS "Out/Transaction_value",
                                   Category
                            FROM CardTransactions
                            WHERE ( 
                                    (TO_CHAR(Executed_Date::timestamp, 'MM') = %s AND TO_CHAR(Charge_Date::timestamp, 'MM') = %s) 
                                    OR 
                                    (TO_CHAR(Executed_Date::timestamp, 'MM') = %s AND TO_CHAR(Charge_Date::timestamp, 'MM') = %s AND Transaction_Value > 0)
                                    OR
                                   (TO_CHAR(Executed_Date::timestamp, 'MM') = %s AND TO_CHAR(Charge_Date::timestamp, 'MM') = %s)
                                   ) 
                                   AND 
                                   TO_CHAR(Charge_Date::timestamp, 'YYYY') = %s

                            """, (m_i, m_ip1, m_ip1, m_ip1, m_im1, m_ip1, y_ip1, )).fetchall()

        return pd.DataFrame(data, columns=[d[0] for d in self.cursor.description])

    def get_cards_by_charge_date(self, month: int, year: int):
        """
        Returns ALL CardTransactions whose Charge_Date falls in the given month/year,
        regardless of Executed_Date. This is the complete set of transactions the bank
        will include in a charge for that month — even old installments from many months ago.
        Used by card_charge_validation in the organizer to match card sums against bank debits.
        """
        pre = DataBase._prefetch.__dict__.get('cards')
        if pre is not None and (int(year), int(month)) in pre['span']:
            return pre['rows'].get((int(year), int(month)), pre['empty']).copy()
        m = '0' + str(month) if month < 10 else str(month)
        y = str(year)
        data = self.cursor.execute("""
            SELECT 'CardTransactions' AS "TableName",
                   CardID,
                   Executed_Date AS "Date/Executed_Date",
                   Charge_Date AS "Value_Date/Charge_Date",
                   Charge_Value AS "Income/Charge_Value",
                   Charge_Currency AS "Description/Charge_Currency",
                   Value_Currency AS "Reserved/Value_Currency",
                   Transaction_Value AS "Out/Transaction_value",
                   Category
            FROM CardTransactions
            WHERE TO_CHAR(Charge_Date::timestamp, 'MM') = %s
              AND TO_CHAR(Charge_Date::timestamp, 'YYYY') = %s
        """, (m, y)).fetchall()
        return pd.DataFrame(data, columns=[d[0] for d in self.cursor.description])

    def get_Bank_Transactions(self, month: int, year: int):
        """
        Get all bank transactions of month @month and year @year,
        day is not relevant.
        """
        pre = DataBase._prefetch.__dict__.get('bank')
        if pre is not None and (int(year), int(month)) in pre['span']:
            return pre['rows'].get((int(year), int(month)), pre['empty']).copy()
        str_month = str(month)
        if len(str_month) == 1:
            str_month = '0' + str_month

        data = self.cursor.execute("""
                            SELECT ID, Name, Date, Ref, Out, Category FROM BankTransactions
                            WHERE TO_CHAR(Date::timestamp, 'MM') = %s
                            AND TO_CHAR(Date::timestamp, 'YYYY') = %s
                            """, (str_month, str(year), )).fetchall()
                            # AND strftime('%d', Date) = %s
        return pd.DataFrame(data=data, columns=[d[0] for d in self.cursor.description])

    @contextlib.contextmanager
    def month_prefetch(self, first_ym, last_ym):
        """Answer get_Bank_Transactions / get_cards_by_charge_date for every month from first_ym to last_ym
        (inclusive, (year, month) pairs) from two range queries instead of one query per month.

        A page that walks many months (card analysis: 12+ months, each read by several helpers) used to pay a
        database round trip per month and helper — on a remote database that is the whole response time. The
        results are the same rows the per-month queries return; months outside the span, and every thread
        other than this one, still query normally. The store is dropped when the block ends."""
        months = []
        y, m = first_ym
        while (y, m) <= tuple(last_ym):
            months.append((y, m))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        if not months:
            yield
            return
        start = '%04d-%02d-01' % months[0]
        ly, lm = months[-1]
        end = '%04d-%02d-01' % ((ly + 1, 1) if lm == 12 else (ly, lm + 1))
        span = set(months)

        def _split(frame, date_col):
            by = {}
            if not frame.empty:
                dates = pd.to_datetime(frame[date_col])
                for key, part in frame.groupby([dates.dt.year, dates.dt.month]):
                    by[(int(key[0]), int(key[1]))] = part.reset_index(drop=True)
            return by

        bank = self.cursor.execute(
            "SELECT ID, Name, Date, Ref, Out, Category FROM BankTransactions "
            "WHERE Date::date >= %s::date AND Date::date < %s::date", (start, end)).fetchall()
        bank_df = pd.DataFrame(data=bank, columns=[d[0] for d in self.cursor.description])
        cards = self.cursor.execute("""
            SELECT 'CardTransactions' AS "TableName",
                   CardID,
                   Executed_Date AS "Date/Executed_Date",
                   Charge_Date AS "Value_Date/Charge_Date",
                   Charge_Value AS "Income/Charge_Value",
                   Charge_Currency AS "Description/Charge_Currency",
                   Value_Currency AS "Reserved/Value_Currency",
                   Transaction_Value AS "Out/Transaction_value",
                   Category
            FROM CardTransactions
            WHERE Charge_Date::date >= %s::date AND Charge_Date::date < %s::date
        """, (start, end)).fetchall()
        cards_df = pd.DataFrame(cards, columns=[d[0] for d in self.cursor.description])
        DataBase._prefetch.bank = {'span': span, 'rows': _split(bank_df, 'Date'), 'empty': bank_df.iloc[0:0]}
        DataBase._prefetch.cards = {'span': span, 'rows': _split(cards_df, 'Value_Date/Charge_Date'),
                                    'empty': cards_df.iloc[0:0]}
        try:
            yield
        finally:
            DataBase._prefetch.bank = None
            DataBase._prefetch.cards = None

    def get_card_ids(self) -> list:
        """
        Returns all card id's in the data base in a list format.
        """
        data = self.cursor.execute(""" SELECT CardID FROM Card""").fetchall()
        return [x[0] for x in data]

    def get_card_formats(self) -> dict:
        """Returns {card_id: format_name} from the File table (card files only)."""
        rows = self.cursor.execute(
            "SELECT DISTINCT TRIM(Card_Number), TRIM(Format) FROM File"
        ).fetchall()
        return {row[0]: row[1] for row in rows if row[0] and row[1]}

    def execute_query(self, query: str) -> bool:
        try:
            self.cursor.execute(query)
            return True
        except Exception as e:
            return False
        
    def get_all_business_names(self) -> list:
        """
        Returns all business names in the data base in a list format.
        """
        card_business = self.cursor.execute("""
                                   SELECT DISTINCT Name
                                   FROM CardTransactions 
                                   """).fetchall()
        
        bank_business = self.cursor.execute("""
                                   SELECT DISTINCT Name
                                   FROM BankTransactions 
                                   """).fetchall()
        card_business_list = [x[0] for x in card_business]
        bank_business_list = [y[0] for y in bank_business]
        all_businesses = card_business_list + bank_business_list
        return all_businesses
         
    def get_all_category_names(self) -> list:
        """
        Returns all categories names in the data base in a list format.
        """
        combined_categories_query = """
                                    SELECT DISTINCT Category
                                    FROM (
                                        SELECT Category FROM CardTransactions
                                        UNION
                                        SELECT Category FROM BankTransactions
                                    ) AS CombinedCategories
                                    """
        self.cursor.execute(combined_categories_query)
        unique_categories = self.cursor.fetchall()
        unique_categories_list = [x[0] for x in unique_categories]
        return unique_categories_list
        
  
    def months_total_calculator(self) -> int:
        """
        Returns the amount of months when transacations had taken
        """
        return int(self.cursor.execute("""
                            SELECT
                            ROUND(EXTRACT(EPOCH FROM (MAX(Charge_Date::timestamp) - MIN(Charge_Date::timestamp))) / 86400 / 30) + 1
                            FROM CardTransactions 
                            """).fetchone()[0])
    
    def total_spendings(self, name_for_analysis: str, case: Literal[0, 1]) -> float:
        """
        Returns the total amount of spendings from both card and bank data tables.
        The value is returned as a positive value.
        """
        if case not in [0, 1]:
            utils.log("Bad Argument in function 'total_spendings', case should be 0 or 1", 'error')

        condition = "Name" if case else "Category"

        query = f"""
            SELECT SUM(sum_i)
            FROM (
                SELECT Out AS sum_i
                FROM BankTransactions
                WHERE {condition} = %s
            UNION ALL
                SELECT Transaction_Value AS sum_i
                FROM CardTransactions
                WHERE {condition} = %s AND Transaction_Value > 0
                ) AS merged_table 
                """
        return self.cursor.execute(query, (name_for_analysis, name_for_analysis,)).fetchone()[0]
    

    def total_income(self, name_for_analysis: str, case: Literal[0, 1]) -> float:
        """
        Returns the total sum of all spendings of a chosen category / business transactions
        case 0: Category
        case 1: Business
        """
        if case not in [0, 1]:
            utils.log("Bad Argument in function 'total_spendings', case should be 0 or 1", 'error')

        condition = "Name" if case else "Category"

        query = f"""
                SELECT SUM(sum_i)
                FROM (
                    SELECT Income AS sum_i
                    FROM BankTransactions
                    WHERE {condition} = %s
                UNION ALL
                    SELECT Transaction_Value AS sum_i
                    FROM CardTransactions
                    WHERE {condition} = %s AND Transaction_Value < 0
                    ) AS merged_table 
                    """
        return self.cursor.execute(query, (name_for_analysis, name_for_analysis,)).fetchone()[0]
    

    def total_sum_transactions(self, name_for_analysis: str, case: Literal[0, 1]) -> float:
        """
        The function calculate the total sum of transactions taken from both card and bank tables.
        All transactions taken from the card data base are calculated as negative variables.
        @name_for_analysis will query only transactions with the given category set.
        @case - 0 is for querying the category column, 1 is for querying the name column.
        """
        if case not in [0, 1]:
            utils.log("Bad Argument in function 'total_sum_transactions', case should be 0 or 1", 'error')

        condition = "Name" if case else "Category"

        query = f"""
            SELECT SUM(sum_i)
            FROM (
                SELECT Income - Out AS sum_i
                FROM BankTransactions
                WHERE {condition} = %s
            UNION ALL
                SELECT -Transaction_Value AS sum_i
                FROM CardTransactions
                WHERE {condition} = %s
                ) AS merged_table
            """
        return self.cursor.execute(query, (name_for_analysis, name_for_analysis,)).fetchone()[0]


    def bank_transactions_sum_list(self, name_for_analysis: str, case: Literal[0, 1]) -> pd.DataFrame:
        """
        The function receives category/business name
        and returns a list of sums
        where sum_i is the sum of all the transactions in year_i, month_i for the given category/business name
        """
        if case not in [0, 1]:
            utils.log("Bad Argument in function 'total_sum_transactions', case should be 0 or 1", 'error')

        condition = "Name" if case else "Category"

        query = f"""
            SELECT SUM(sum_i), year, month
            FROM (
                SELECT Income + Out AS sum_i, TO_CHAR(Date::timestamp, 'YYYY') AS year, TO_CHAR(Date::timestamp, 'MM') AS month
                FROM BankTransactions
                WHERE {condition} = %s
            UNION ALL
                SELECT Transaction_Value AS sum_i, TO_CHAR(Executed_Date::timestamp, 'YYYY') AS year, TO_CHAR(Executed_Date::timestamp, 'MM') AS month
                FROM CardTransactions
                WHERE {condition} = %s
                ) AS merged_table
            GROUP BY year, month
            ORDER BY year, month
            """
        data = self.cursor.execute(query, (name_for_analysis, name_for_analysis,)).fetchall()
        return pd.DataFrame(data=data, columns=[d[0] for d in self.cursor.description])

    def query_Bank_Transactions_for_validation(self, last_valid_date: datetime) -> pd.DataFrame:
        """
        TODO
        """
        last_valid_date_str = last_valid_date.strftime('%Y-%m-%d %H:%M:%S')
    
        query = """
                    SELECT ID, Date, Out, Income, Balance
                    FROM BankTransactions
                    WHERE (Date >= %s)
                """
        data = self.cursor.execute(query, (last_valid_date_str,)).fetchall()
        return pd.DataFrame(data=data, columns=[d[0] for d in self.cursor.description])

    def query_by_substring(self, input_str: str) -> pd.DataFrame:
        """
        
        """
        query = """
        SELECT *
        FROM CardTransactions 
        WHERE Name LIKE %s or Description Like %s

        """

        x = '%' + input_str + '%'
        data = self.cursor.execute(query, (x,x,)).fetchall()
        return pd.DataFrame(data=data, columns=[d[0] for d in self.cursor.description])
    
    def get_all_transactions_since(self, date: datetime) -> Tuple[pd.DataFrame, pd.DataFrame]:
        """
        The function receives a date
        and returns all the transactions (spendings and incomes) from the given date.
        """
        date_str = date.strftime('%Y-%m-%d')

        data_1 = self.cursor.execute("""
                            SELECT *, 'BankTransactions' AS TableName                                
                            FROM BankTransactions
                            WHERE Date >= %s           
                            """, (date_str,)).fetchall()
        
        df_1 = pd.DataFrame(data=data_1, columns=[d[0] for d in self.cursor.description])
        
        data_2 = self.cursor.execute("""
                            SELECT *, 'CardTransactions' AS TableName                               
                            FROM CardTransactions
                            WHERE Executed_Date >= %s
                            """, (date_str,)).fetchall()
    
        df_2 = pd.DataFrame(data=data_2, columns=[d[0] for d in self.cursor.description])

        # Rename columns if necessary to make them consistent (for example, Date and Executed_Date)
        df_2.rename(columns={'Executed_Date': 'Date'}, inplace=True)  # Make column names consistent

        return df_1, df_2
    
    def create_other_account_table(self):
        """Creates or updates the other accounts status table"""
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS OtherAccountStatus (
                ID              SERIAL      PRIMARY KEY,
                AccountName     TEXT        NOT NULL,
                StatusDate      DATE        NOT NULL,
                Value          REAL        NOT NULL,
                TransactionID  INTEGER,
                FOREIGN KEY(TransactionID) REFERENCES BankTransactions(ID)
            );
        """)
        self.connection.commit()

    def insert_other_account_status(self, account_name: str, status_date: str, value: float, transaction_id: int = None):
        """Insert a new status record for another account"""
        query = """
            INSERT INTO OtherAccountStatus (AccountName, StatusDate, Value, TransactionID)
            VALUES (%s, %s, %s, %s)
        """
        self.cursor.execute(query, (account_name, status_date, value, transaction_id))
        self.connection.commit()

    def get_account_entries_with_dates(self, account_name: str = None, from_date: datetime = None) -> pd.DataFrame:
        """
        Get historical values for one or all other accounts after a given date.
        
        Args:
            account_name (str, optional): If provided, get data only for this account.
                                        If None, get data for all accounts.
            from_date (datetime, optional): Only get entries after this date.
                                          If None, defaults to 1 year ago.
        Returns:
            pd.DataFrame: DataFrame with columns ['Date', 'Value', 'AccountName'] 
                         containing the account history from the given date.
        """
        # Default to 1 year ago if no date provided
        if from_date is None:
            from_date = datetime.now() - pd.DateOffset(years=1)
        
        # Convert date to string format SQLite understands
        from_date_str = from_date.strftime('%Y-%m-%d')

        # Base query with date filter
        query = """
            SELECT
                StatusDate as Date,
                Value,
                AccountName,
                Currency
            FROM OtherAccountStatus
            WHERE StatusDate >= %s
            {}
            ORDER BY StatusDate ASC, ID ASC
        """

        if account_name:
            where_clause = "AND AccountName = %s"
            data = self.cursor.execute(query.format(where_clause),
                                     (from_date_str, account_name)).fetchall()
        else:
            data = self.cursor.execute(query.format(""),
                                     (from_date_str,)).fetchall()

        df = pd.DataFrame(data, columns=['Date', 'Value', 'AccountName', 'Currency'])
        df['Date'] = pd.to_datetime(df['Date'])
        return df

    def upsert_auto_account_status(self, account_name: str, year: int, month: int,
                                   status_date: str, value: float) -> None:
        """Keep exactly one auto-generated balance point for (account, year, month).

        Used by general_analysis() to backfill 'Main Bank' (from the bank file)
        and 'Cash' (from cash history) so the accounts panel stays current
        without manual entry — including the in-progress current month, which is
        refreshed on every run.

        - A manual entry for that month always wins: if any non-auto row exists
          for (account, year, month), this does nothing.
        - Otherwise the month's single Source='auto' row is updated in place, or
          inserted if absent.

        Auto rows are hidden from the manage-entries UI
        (WHERE Source IS NULL OR Source != 'auto'). Caller commits.
        """
        has_manual = self.cursor.execute(
            "SELECT 1 FROM OtherAccountStatus "
            "WHERE AccountName = %s "
            "  AND CAST(EXTRACT(YEAR  FROM StatusDate) AS INTEGER) = %s "
            "  AND CAST(EXTRACT(MONTH FROM StatusDate) AS INTEGER) = %s "
            "  AND (Source IS NULL OR Source <> 'auto') LIMIT 1",
            (account_name, year, month)
        ).fetchone()
        if has_manual:
            return
        updated = self.cursor.execute(
            "UPDATE OtherAccountStatus SET StatusDate = %s, Value = %s "
            "WHERE AccountName = %s AND Source = 'auto' "
            "  AND CAST(EXTRACT(YEAR  FROM StatusDate) AS INTEGER) = %s "
            "  AND CAST(EXTRACT(MONTH FROM StatusDate) AS INTEGER) = %s",
            (status_date, float(value), account_name, year, month)
        ).rowcount
        if not updated:
            self.cursor.execute(
                "INSERT INTO OtherAccountStatus "
                "(AccountName, StatusDate, Value, TransactionID, Currency, Source) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (account_name, status_date, float(value), None, 'ILS', 'auto')
            )

    def get_all_account_names(self) -> list[str]:
        """
        Get list of all accounts from OtherAccountStatus table
        
        Returns:
            list[str]: List of unique account names
        """
        query = "SELECT DISTINCT AccountName FROM OtherAccountStatus"
        result = self.cursor.execute(query).fetchall()
        return [row[0] for row in result]

    def delete_account(self, account_name: str) -> bool:
        """
        Delete all records for a given account
        
        Args:
            account_name (str): Name of account to delete
            
        Returns:
            bool: True if successful, False if error occurred
        """
        try:
            self.cursor.execute(
                "DELETE FROM OtherAccountStatus WHERE AccountName = %s", 
                (account_name,)
            )
            self.connection.commit()
            return True
        except Exception as e:
            utils.log(f"Error deleting account: {str(e)}", "error")
            return False

    def get_account_entries(self) -> list:
        """
        Get all entries from OtherAccountStatus with their IDs
        
        Returns:
            list: List of tuples containing (ID, StatusDate, Value)
        """
        query = """
            SELECT ID, StatusDate, Value 
            FROM OtherAccountStatus 
            ORDER BY StatusDate DESC
        """
        return self.cursor.execute(query).fetchall()

    def delete_account_entry(self, entry_id: int) -> bool:
        """
        Delete a single entry from OtherAccountStatus by ID
        
        Args:
            entry_id (int): ID of entry to delete
            
        Returns:
            bool: True if successful, False if error occurred
        """
        try:
            self.cursor.execute(
                "DELETE FROM OtherAccountStatus WHERE ID = %s", 
                (entry_id,)
            )
            self.connection.commit()
            return True
        except Exception as e:
            utils.log(f"Error deleting entry: {str(e)}", "error")
            return False


# ----------------------------------------------------------------------
#                            User SQL commands
# ----------------------------------------------------------------------
    def change_category_by_id(self) -> None:
        param1 = utils.template_menu(['Bank', 'Card'], msg='Choose the relevant table:')
        param2 = input('Insert transaction ID:')
        param3, _ = utils.handle_categories()
        if param1 == 0:
            query = """SELECT * FROM BankTransactions WHERE id = %s"""
            prev = self.cursor.execute(query, (param2,)).fetchall()
            
            query = """UPDATE BankTransactions SET category = %s WHERE id = %s"""            
            self.cursor.execute(query, (param3, param2,)).fetchall()
            
            query = """SELECT * FROM BankTransactions WHERE id = %s"""
            after = self.cursor.execute(query, (param2,)).fetchall()
        else:   # 1
            query = """SELECT * FROM CardTransactions WHERE id = %s"""
            prev = self.cursor.execute(query, (param2,)).fetchall()
            
            query = """UPDATE CardTransactions SET category = %s WHERE id = %s"""            
            self.cursor.execute(query, (param3, param2,)).fetchall()
            
            query = """SELECT * FROM CardTransactions WHERE id = %s"""
            after = self.cursor.execute(query, (param2,)).fetchall()

        utils.log(f"Before: {prev}")
        utils.log(f"After: {after}")


    def reset_category_by_id(self) -> None:
        param1 = utils.template_menu(['Bank', 'Card'], msg='Choose the relevant table:')
        param2 = input('Insert transaction ID:')
        param3 = "NotCategorized"
        if param1 == 0:
            query = """SELECT * FROM BankTransactions WHERE id = %s"""
            prev = self.cursor.execute(query, (param2,)).fetchall()
            
            query = """UPDATE BankTransactions SET category = %s WHERE id = %s"""            
            self.cursor.execute(query, (param3, param2,)).fetchall()
            
            query = """SELECT * FROM BankTransactions WHERE id = %s"""
            after = self.cursor.execute(query, (param2,)).fetchall()
        else:   # 1
            query = """SELECT * FROM CardTransactions WHERE id = %s"""
            prev = self.cursor.execute(query, (param2,)).fetchall()
            
            query = """UPDATE CardTransactions SET category = %s WHERE id = %s"""            
            self.cursor.execute(query, (param3, param2,)).fetchall()
            
            query = """SELECT * FROM CardTransactions WHERE id = %s"""
            after = self.cursor.execute(query, (param2,)).fetchall()

        utils.log(f"Before: {prev}")
        utils.log(f"After: {after}")        

    def replace_category(self, frm: str, to: str) -> dict:
        """
        The function receives 2 categories, an existing category to change
        and another category (could be a new category or an existing one) to change to.
        Updates every table that stores a Category value, and the category list itself (in the same
        transaction). Returns a dict of {table_name: rows_affected} and also logs it, same as before.
        """
        self.ensure_categories_table()      # it commits, so it runs before the updates
        counts = {}
        for table_name in ['BankTransactions', 'CardTransactions', 'CashTransactions', 'TransactionSplits']:

            self.cursor.execute(f"""
                    UPDATE {table_name}
                    SET category = %s
                    WHERE category = %s
                """, (to, frm,))

            rows_affected = self.cursor.rowcount
            counts[table_name] = rows_affected
            utils.log(f"Rows updated in {table_name}: {rows_affected}", 'system')
        # a housing project reads its payments by this tag (see ensure_housing_project_tables)
        if self._table_exists('housingprojects'):
            self.cursor.execute("UPDATE HousingProjects SET Tx_Category = %s WHERE Tx_Category = %s", (to, frm))
            counts['HousingProjects'] = self.cursor.rowcount
        # the list: merging into a listed category drops the old name, a rename keeps its place
        if frm != to:
            if self.cursor.execute("SELECT 1 FROM Categories WHERE Name = %s", (to,)).fetchone():
                self.cursor.execute("DELETE FROM Categories WHERE Name = %s", (frm,))
            else:
                self.cursor.execute("UPDATE Categories SET Name = %s WHERE Name = %s", (to, frm))
        return counts
    
    def delete_transactions(self, ids: Tuple[list[str], str]):
        """
        The function will receive a single id or a list of id's of transaction from the
        Card transaction table.
        the function will delete the transaction and update the relevant file 'update time'.
        please note that currently there is no method to log deleted transactions except for the
        logger txt file.
        """
        ids = [ids] if not isinstance(ids, list) else ids   # In case more than 1 id was inserted
        last_update = datetime.now().strftime("%d-%m-%Y")
        for id in ids:
            query_info = """SELECT Source_file, CardID
                            From CardTransactions
                            WHERE ID = %s
                            """
            (file_name, card_id) = self.cursor.execute(query_info, (id,)).fetchone()
            
            query_del = """ DELETE 
                            FROM CardTransactions
                            WHERE Id = %s
                        """

            query_upd = """ UPDATE File
                            SET Last_update = %s
                            WHERE File_Name = %s AND Card_Number = %s
                        """
                            # SET Bad_rows = Bad_rows || %s
                            # WHERE some_condition;  # Modify this as per your condition
            self.cursor.execute(query_del, (id,))
            self.cursor.execute(query_upd, (last_update, file_name, card_id))
            utils.log(f"Transaction of ID ({id}) from file ({file_name}) [{card_id}] was deleted, Please commit the changes...")


    def insert_Cash_Transaction(self,
                                name: str, 
                                executed_date: datetime,
                                amount: float,
                                currency: str,
                                category: str = "NotCategorized",
                                description: str = "") -> bool:
        """
        The function will insert a cash transaction to the bank transactions table.
        """
        insertion_date = datetime.now()
        self.cursor.execute("""
                INSERT INTO CashTransactions (Name, Execution_Date, Amount, Currency, Category, insertion_date, Description)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (name, executed_date, amount, currency, category, insertion_date, description))

        return True

# ----------------------------------------------------------------------
# ----------------------------------------------------------------------

    def commit_changes(self) -> None:
        """Commit, and mark every generated monthly page stale."""
        self.connection.commit()
        try:
            import page_status as _ps
            _ps.mark_db_changed()
        except Exception:
            pass

    def commit_without_stale_mark(self) -> None:
        """Commit a write that no monthly page shows (bills, timeline, account balances)."""
        self.connection.commit()

    def get_monthly_bank_balances(self, from_date: datetime = None) -> pd.DataFrame:
        """
        Get end-of-month balances from BankTransactions after a given date.
        Filters out rows where Balance is NULL, empty string, or only whitespace.
        
        Args:
            from_date (datetime, optional): Only get entries after this date.
                                          If None, defaults to 1 year ago.
        Returns:
            pd.DataFrame: DataFrame with columns ['Date', 'Balance'] containing 
                         valid end-of-month balances
        """
        if from_date is None:
            from_date = datetime.now() - pd.DateOffset(years=1)
        
        from_date_str = from_date.strftime('%Y-%m-%d')

        query = """
            WITH MonthlyBalances AS (
                SELECT 
                    Date,
                    Balance,
                    TO_CHAR(Date::timestamp, 'YYYY-MM') as YearMonth,
                    ROW_NUMBER() OVER (
                        PARTITION BY TO_CHAR(Date::timestamp, 'YYYY-MM')
                        ORDER BY Date DESC, ID DESC
                    ) as rn
                FROM BankTransactions
                WHERE Date >= %s
                AND Balance IS NOT NULL
            )
            SELECT 
                Date,
                Balance
            FROM MonthlyBalances
            WHERE rn = 1
            ORDER BY Date ASC
        """
        
        data = self.cursor.execute(query, (from_date_str,)).fetchall()
        df = pd.DataFrame(data, columns=['Date', 'Balance'])
        df['Date'] = pd.to_datetime(df['Date'])
        df = df.dropna(subset=['Balance'])
        # Convert Balance to numeric, removing any non-numeric entries
        df['Balance'] = pd.to_numeric(df['Balance'], errors='coerce')
        df = df.dropna(subset=['Balance'])
        return df

    def get_monthly_bank_balances(self, from_date: datetime = None) -> pd.DataFrame:
        """
        Get end-of-month balances from BankTransactions after a given date.
        Filters out rows where Balance is NULL, empty string, or only whitespace.
        
        Args:
            from_date (datetime, optional): Only get entries after this date.
                                          If None, defaults to 1 year ago.
        Returns:
            pd.DataFrame: DataFrame with columns ['Date', 'Balance'] containing 
                         valid end-of-month balances
        """
        # Default to 1 year ago if no date provided 
        if from_date is None:
            from_date = datetime.now() - pd.DateOffset(years=1)
        
        # Convert date to string format SQLite understands
        from_date_str = from_date.strftime('%Y-%m-%d')

        query = """
            WITH MonthlyBalances AS (
                SELECT 
                    Date,
                    Balance,
                    TO_CHAR(Date::timestamp, 'YYYY-MM') as YearMonth,
                    ROW_NUMBER() OVER (
                        PARTITION BY TO_CHAR(Date::timestamp, 'YYYY-MM')
                        ORDER BY Date DESC, ID DESC
                    ) as rn
                FROM BankTransactions
                WHERE Date >= %s
                AND Balance IS NOT NULL
            )
            SELECT 
                Date,
                Balance
            FROM MonthlyBalances
            WHERE rn = 1
            ORDER BY Date ASC
        """
        
        data = self.cursor.execute(query, (from_date_str,)).fetchall()
        df = pd.DataFrame(data, columns=['Date', 'Balance'])
        df['Date'] = pd.to_datetime(df['Date'])
        df = df.dropna(subset=['Balance'])
        # Convert Balance to numeric, removing any non-numeric entries
        df['Balance'] = pd.to_numeric(df['Balance'], errors='coerce') 
        df = df.dropna(subset=['Balance'])
        return df

    def fix_cal_date_bug(self) -> None:
        """
        The function will find all the dates in the in the Date column, in File table,
        which have have the first 4 chars equal to '0025' and will change them to '2025'.
        the function will only change the first 4 chars of the specific date string.
        print the queried rows before and after the change and only then commit the changes.
        """
        query = """
            SELECT Date
            FROM File
            WHERE Date LIKE '0025%'
        """
        rows = self.cursor.execute(query).fetchall()
        utils.log(f"Rows before fix: {rows}", 'system')
        if not rows:
            utils.log("No rows to fix.", 'system')
            return
        # Update the dates
        self.cursor.execute("""
            UPDATE File
            SET Date = '2025' || SUBSTRING(Date FROM 5)
            WHERE Date LIKE '0025%'
        """)
        

    def search_transactions(self, params: dict) -> pd.DataFrame:
        """
        Search transactions with multiple filters
        params can include:
        - date_range: tuple(start_date, end_date)
        - name: str
        - value_range: tuple(min_val, max_val)
        - table: str ("BankTransactions" or "CardTransactions")
        - category: str
        """
        query_parts = []
        query_values = []
        
        # Base query
        query = """
            SELECT * FROM (
            SELECT 
                'BankTransactions' as TableName,
                ID,
                Date as 'Date_Executed_Date',
                Name,
                Category,
                Out as 'Out_Transaction_Value',
                Income as 'Income_Charge_Value',
                Extra_Info,
                Description
            FROM BankTransactions
            UNION ALL
            SELECT
                'CardTransactions' as TableName,
                ID,
                Executed_Date as 'Date_Executed_Date',
                Name,
                Category,
                Transaction_Value as 'Out_Transaction_Value',
                Charge_value as 'Income_Charge_Value',
                Extra_Info,
                Description
            FROM CardTransactions) AS combined
        """

        # Add WHERE clause if we have any filters
        if params:
            query += " WHERE "
            
            if 'date_range' in params:
                start, end = params['date_range']
                if start:
                    query_parts.append("Date_Executed_Date >= %s")
                    query_values.append(start)
                if end:
                    query_parts.append("Date_Executed_Date <= %s")
                    query_values.append(end)

            if 'name' in params:
                query_parts.append("(Name LIKE %s OR Extra_Info LIKE %s OR Description LIKE %s)")
                query_values.extend([f"%{params['name']}%", f"%{params['name']}%", f"%{params['name']}%"])

            if 'value_range' in params:
                min_val, max_val = params['value_range']
                if min_val is not None and max_val is not None:
                    query_parts.append("((Out_Transaction_Value >= %s AND Out_Transaction_Value <= %s) OR (Income_Charge_Value >= %s AND Income_Charge_Value <= %s))")
                    query_values.extend([min_val, max_val, min_val, max_val])

            if 'table' in params:
                query_parts.append("TableName = %s")
                query_values.append(params['table'])

            if 'category' in params:
                query_parts.append("Category = %s")
                query_values.append(params['category'])

            query += " AND ".join(query_parts)

        # Execute query
        results = self.cursor.execute(query, query_values).fetchall()
        
        # Convert to DataFrame
        df = pd.DataFrame(results, columns=[d[0] for d in self.cursor.description])
        return df

    def get_Cash_Transactions(self, datetime: datetime | None = None) -> pd.DataFrame:
        """
        The function will return all the transactions in the CashTransactions table.
        given a date that is not None, the function will return only transactions
        that were executed in the same month of the given date.
        """
        if datetime is None:
            data = self.cursor.execute("""
                                SELECT * FROM CashTransactions
                                """).fetchall()
        else:
            month_str = str(datetime.month).zfill(2)
            year_str = str(datetime.year)
            data = self.cursor.execute("""
                                SELECT * FROM CashTransactions
                                WHERE TO_CHAR(Execution_Date::timestamp, 'MM') = %s
                                AND TO_CHAR(Execution_Date::timestamp, 'YYYY') = %s
                                """, (month_str, year_str,)).fetchall()
        
        return pd.DataFrame(data=data, columns=[d[0] for d in self.cursor.description])


    def change_description_by_id(self) -> None:
        """Edit transaction description by ID and table"""
        param1 = utils.template_menu(['Bank', 'Card'], msg='Choose the relevant table:')
        param2 = input('Insert transaction ID: ')
        param3 = input('Insert new description: ')

        if param1 == 0:
            table = "BankTransactions"
        else:
            table = "CardTransactions"

        query = f"""SELECT * FROM {table} WHERE id = %s"""
        prev = self.cursor.execute(query, (param2,)).fetchall()
            
        query = f"""UPDATE {table} SET Description = %s WHERE id = %s"""            
        self.cursor.execute(query, (param3, param2,))
            
        query = f"""SELECT * FROM {table} WHERE id = %s"""
        after = self.cursor.execute(query, (param2,)).fetchall()

        utils.log(f"Before: {prev}")
        utils.log(f"After: {after}")


    def is_cash_transaction_exists(self, transaction_id: int) -> bool:
        """
        Check if a cash transaction with the given ID exists.
        
        Args:
            transaction_id (int): ID of the cash transaction to check.
        Returns:
            bool: True if the transaction exists, False otherwise.
        """
        query = "SELECT 1 FROM CashTransactions WHERE ID = %s"
        result = self.cursor.execute(query, (transaction_id,)).fetchone()
        return result is not None
    
    def delete_cash_transaction(self, transaction_id: int) -> bool:
        """
        Delete a cash transaction by ID.
        use is_cash_transaction_exists to make sure transaction exists before using
        
        Args:
            transaction_id (int): ID of the cash transaction to delete.
        Returns:
            bool: True if deletion was successful, False otherwise.
        """
        try:
            self.cursor.execute("DELETE FROM CashTransactions WHERE ID = %s", (transaction_id,))
            self.connection.commit()
            utils.log(f"Cash transaction with ID {transaction_id} deleted successfully.", "system")
            return True
        except Exception as e:
            utils.log(f"Error deleting cash transaction: {str(e)}", "error")
            return False
        

    def query_monthly_transactions(self, date: datetime, tables: list[str]) -> pd.DataFrame:
        """
        The function receives a date and a list of table names (BankTransactions and/or CardTransactions).
        The function will return all the transactions from the given month in a single dataframe.
        """
        month_str = str(date.month).zfill(2)
        year_str = str(date.year)
        all_data = []

        # the following month and year
        next_month_str = str((date.month % 12) + 1).zfill(2)
        next_year_str = str(date.year + (1 if date.month == 12 else 0))
        

        if "BankTransactions" in tables:
            bank_data = self.cursor.execute("""
                                SELECT *, 'BankTransactions' AS TableName
                                FROM BankTransactions
                                WHERE 
                                    (TO_CHAR(Date::timestamp, 'MM') = %s AND TO_CHAR(Date::timestamp, 'YYYY') = %s)
                                """, (month_str, year_str, )).fetchall()
            bank_df = pd.DataFrame(data=bank_data, columns=[d[0] for d in self.cursor.description])
            all_data.append(bank_df)

        if "CardTransactions" in tables:
            card_data = self.cursor.execute("""
                                SELECT *, 'CardTransactions' AS TableName
                                FROM CardTransactions
                                WHERE 
                                    (TO_CHAR(Executed_Date::timestamp, 'MM') = %s AND TO_CHAR(Executed_Date::timestamp, 'YYYY') = %s)
                                    or
                                    (TO_CHAR(Charge_Date::timestamp, 'MM') = %s AND TO_CHAR(Charge_Date::timestamp, 'YYYY') = %s)
                                """, (month_str, year_str, next_month_str, next_year_str,)).fetchall()
            card_df = pd.DataFrame(data=card_data, columns=[d[0] for d in self.cursor.description])
            all_data.append(card_df)

        non_empty = [df for df in all_data if not df.empty]
        if non_empty:
            import warnings as _w
            with _w.catch_warnings():
                # Bank and card tables have intentionally different schemas; columns missing
                # from one table are all-NA in those rows after concat — this is correct.
                _w.simplefilter('ignore', FutureWarning)
                return pd.concat(non_empty, ignore_index=True)
        return pd.DataFrame()

    def query_bulk_transactions(self, lookback_months: int = 13):
        """Fetch BankTransactions and CardTransactions for the last N months in two queries.
        Returns (bank_df, card_df) with date columns pre-parsed as datetime.
        Replaces N×query_monthly_transactions calls in get_monthly_shifted.
        """
        from datetime import datetime as _dt
        import pandas as pd

        start_str = (_dt.now() - pd.DateOffset(months=lookback_months)).strftime('%Y-%m-%d')

        bank_data = self.cursor.execute("""
            SELECT *, 'BankTransactions' AS TableName
            FROM BankTransactions
            WHERE TO_CHAR(Date::timestamp, 'YYYY-MM-DD') >= %s
        """, (start_str,)).fetchall()
        bank_df = pd.DataFrame(
            data=bank_data,
            columns=[d[0] for d in self.cursor.description]
        ) if bank_data else pd.DataFrame()

        card_data = self.cursor.execute("""
            SELECT *, 'CardTransactions' AS TableName
            FROM CardTransactions
            WHERE TO_CHAR(Executed_Date::timestamp, 'YYYY-MM-DD') >= %s
        """, (start_str,)).fetchall()
        card_df = pd.DataFrame(
            data=card_data,
            columns=[d[0] for d in self.cursor.description]
        ) if card_data else pd.DataFrame()

        # Pre-parse date columns once so per-month filtering is just integer comparison
        if not bank_df.empty and 'Date' in bank_df.columns:
            bank_df['_date'] = pd.to_datetime(bank_df['Date'], errors='coerce')
            bank_df['_m'] = bank_df['_date'].dt.month
            bank_df['_y'] = bank_df['_date'].dt.year

        if not card_df.empty:
            if 'Executed_Date' in card_df.columns:
                card_df['_exec'] = pd.to_datetime(card_df['Executed_Date'], errors='coerce')
                card_df['_em']   = card_df['_exec'].dt.month
                card_df['_ey']   = card_df['_exec'].dt.year
            if 'Charge_Date' in card_df.columns:
                card_df['_chg']  = pd.to_datetime(card_df['Charge_Date'], errors='coerce')
                card_df['_cm']   = card_df['_chg'].dt.month
                card_df['_cy']   = card_df['_chg'].dt.year

        return bank_df, card_df

    def fix_column_date_format(self, table_name: str, column_name: str) -> pd.DataFrame:
        """
        The function will fix the date format in the specified column of the specified table using the date_ready function.
        a df will be returned, indicating if the entery was fixed, failed to be fixed or was already correct.
        """
        query = f"""
            SELECT ID, {column_name}
            FROM {table_name}
        """
        rows = self.cursor.execute(query).fetchall()
        results = []

        for row in rows:
            entry_id, date_str = row
            try:
                fixed_date = utils.date_ready(date_str)
                # Update the database with the fixed date
                update_query = f"""
                    UPDATE {table_name}
                    SET {column_name} = %s
                    WHERE ID = %s
                """
                self.cursor.execute(update_query, (fixed_date, entry_id))
                results.append((entry_id, fixed_date, 'Fixed'))

            except Exception:
                results.append((entry_id, date_str, 'Failed to fix'))

        self.connection.commit()
        return pd.DataFrame(results, columns=['ID', column_name, 'Status'])

    # ── Bills / Payment-tracking ───────────────────────────────────────────────

    def ensure_bill_tables(self) -> None:
        """Create BillTypes, BillEntries and BillSuggestionsDismissed if absent."""
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS BillTypes (
                ID        SERIAL  PRIMARY KEY,
                Name      TEXT    NOT NULL,
                Color     TEXT    NOT NULL DEFAULT '#1e9d8b',
                BillGroup TEXT
            )
        """)
        self.cursor.execute(
            "ALTER TABLE BillTypes ADD COLUMN IF NOT EXISTS BillGroup TEXT"
        )
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS BillEntries (
                ID                SERIAL   PRIMARY KEY,
                BillType_ID       INTEGER  NOT NULL REFERENCES BillTypes(ID) ON DELETE CASCADE,
                Start_Month       TEXT     NOT NULL,
                End_Month         TEXT     NOT NULL,
                Transaction_Table TEXT,
                Transaction_ID    INTEGER,
                Amount            FLOAT,
                Note              TEXT,
                Is_Filler         INTEGER  DEFAULT 0
            )
        """)
        # Secondary transaction — a second, unrelated transaction attached to the
        # same entry (e.g. a bill paid by the house owner and reimbursed by the
        # resident). It carries none of the primary's date/overlap rules; the
        # only rule is that it can only be set once a primary transaction exists.
        self.cursor.execute(
            "ALTER TABLE BillEntries ADD COLUMN IF NOT EXISTS Secondary_Transaction_Table TEXT"
        )
        self.cursor.execute(
            "ALTER TABLE BillEntries ADD COLUMN IF NOT EXISTS Secondary_Transaction_ID INTEGER"
        )
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS BillSuggestionsDismissed (
                name TEXT PRIMARY KEY
            )
        """)
        self.connection.commit()

        # A check-then-insert race in the "add bill entry" path (no lock, no DB
        # constraint) could store two identical entries for the same bill-type
        # month span — both then block each other from ever being filled. Drop
        # the empty duplicates (keep the lowest ID, never touch one that already
        # carries a transaction) and enforce span-uniqueness at the DB so it
        # can't recur.
        self.cursor.execute("""
            DELETE FROM BillEntries a
            USING BillEntries b
            WHERE a.BillType_ID = b.BillType_ID
              AND a.Start_Month = b.Start_Month
              AND a.End_Month   = b.End_Month
              AND a.ID <> b.ID
              AND a.Transaction_ID IS NULL
              AND a.Secondary_Transaction_ID IS NULL
              AND (b.Transaction_ID IS NOT NULL OR b.ID < a.ID)
        """)
        self.connection.commit()
        try:
            self.cursor.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS ux_billentries_span
                ON BillEntries (BillType_ID, Start_Month, End_Month)
            """)
            self.connection.commit()
        except Exception:
            # Only reachable if duplicates remain that BOTH carry a transaction —
            # can't be auto-resolved. Leave the index off rather than break
            # bill-table setup for everything else.
            self.connection.rollback()

    def get_bill_types(self) -> list:
        c = self.connection.cursor()
        c.execute("SELECT ID, Name, Color, BillGroup FROM BillTypes ORDER BY Name")
        rows = c.fetchall()
        c.close()
        return [{'id': r[0], 'name': r[1], 'color': r[2], 'group': r[3] or ''} for r in rows]

    def add_bill_type(self, name: str, color: str, group: str = '') -> int:
        row = self.cursor.execute(
            "INSERT INTO BillTypes (Name, Color, BillGroup) VALUES (%s, %s, %s) RETURNING ID",
            (name, color, group or None)
        ).fetchone()
        return row[0]

    def update_bill_type(self, type_id: int, name: str, color: str, group: str = '') -> None:
        self.cursor.execute(
            "UPDATE BillTypes SET Name=%s, Color=%s, BillGroup=%s WHERE ID=%s",
            (name, color, group or None, type_id)
        )

    def delete_bill_type(self, type_id: int) -> None:
        self.cursor.execute("DELETE FROM BillTypes WHERE ID=%s", (type_id,))

    def get_bill_entries(self) -> list:
        c = self.connection.cursor()
        c.execute("""
            SELECT
                e.id, e.billtype_id, e.start_month, e.end_month,
                e.transaction_table, e.transaction_id, e.amount, e.note, e.is_filler,
                CASE WHEN e.transaction_table='BankTransactions' THEN b.name
                     WHEN e.transaction_table='CardTransactions' THEN cc.name
                END AS tx_name,
                CASE WHEN e.transaction_table='BankTransactions' THEN CAST(b.date AS text)
                     WHEN e.transaction_table='CardTransactions' THEN CAST(cc.executed_date AS text)
                END AS tx_date,
                CAST(b.value_date AS text)   AS tx_value_date,
                CAST(cc.charge_date AS text) AS tx_charge_date,
                cc.charge_value              AS tx_charge_value,
                cc.charge_currency           AS tx_charge_currency,
                CASE WHEN e.transaction_table='BankTransactions' THEN (b.income - b.out)
                     WHEN e.transaction_table='CardTransactions' THEN cc.transaction_value
                END AS tx_amount,
                CASE WHEN e.transaction_table='BankTransactions' THEN b.category
                     WHEN e.transaction_table='CardTransactions' THEN cc.category
                END AS tx_category,
                b.ref          AS tx_ref,
                cc.cardid      AS tx_card_id,
                b.balance      AS tx_balance,
                CASE WHEN e.transaction_table='BankTransactions' THEN b.description
                     WHEN e.transaction_table='CardTransactions' THEN cc.description
                END AS tx_description,
                CASE WHEN e.transaction_table='BankTransactions' THEN b.extra_info
                     WHEN e.transaction_table='CardTransactions' THEN cc.extra_info
                END AS tx_extra_info,
                e.secondary_transaction_table, e.secondary_transaction_id,
                CASE WHEN e.secondary_transaction_table='BankTransactions' THEN sb.name
                     WHEN e.secondary_transaction_table='CardTransactions' THEN scc.name
                END AS sec_tx_name,
                CASE WHEN e.secondary_transaction_table='BankTransactions' THEN CAST(sb.date AS text)
                     WHEN e.secondary_transaction_table='CardTransactions' THEN CAST(scc.executed_date AS text)
                END AS sec_tx_date,
                CAST(sb.value_date AS text)   AS sec_tx_value_date,
                CAST(scc.charge_date AS text) AS sec_tx_charge_date,
                scc.charge_value               AS sec_tx_charge_value,
                scc.charge_currency            AS sec_tx_charge_currency,
                CASE WHEN e.secondary_transaction_table='BankTransactions' THEN (sb.income - sb.out)
                     WHEN e.secondary_transaction_table='CardTransactions' THEN scc.transaction_value
                END AS sec_tx_amount,
                CASE WHEN e.secondary_transaction_table='BankTransactions' THEN sb.category
                     WHEN e.secondary_transaction_table='CardTransactions' THEN scc.category
                END AS sec_tx_category,
                sb.ref         AS sec_tx_ref,
                scc.cardid     AS sec_tx_card_id,
                sb.balance     AS sec_tx_balance,
                CASE WHEN e.secondary_transaction_table='BankTransactions' THEN sb.description
                     WHEN e.secondary_transaction_table='CardTransactions' THEN scc.description
                END AS sec_tx_description,
                CASE WHEN e.secondary_transaction_table='BankTransactions' THEN sb.extra_info
                     WHEN e.secondary_transaction_table='CardTransactions' THEN scc.extra_info
                END AS sec_tx_extra_info
            FROM BillEntries e
            LEFT JOIN BankTransactions b
                ON e.transaction_table='BankTransactions' AND e.transaction_id=b.id
            LEFT JOIN CardTransactions cc
                ON e.transaction_table='CardTransactions' AND e.transaction_id=cc.id
            LEFT JOIN BankTransactions sb
                ON e.secondary_transaction_table='BankTransactions' AND e.secondary_transaction_id=sb.id
            LEFT JOIN CardTransactions scc
                ON e.secondary_transaction_table='CardTransactions' AND e.secondary_transaction_id=scc.id
            ORDER BY e.start_month DESC
        """)
        rows = c.fetchall()
        c.close()
        def _f(v):
            try: return float(v) if v is not None else None
            except: return None
        return [
            {
                'id': r[0], 'bill_type_id': r[1],
                'start_month': r[2], 'end_month': r[3],
                'transaction_table': r[4], 'transaction_id': r[5],
                'amount':             _f(r[6]),
                'note': r[7] or '', 'is_filler': bool(r[8]),
                'tx_name':            r[9],
                'tx_date':            str(r[10])[:10] if r[10] else None,
                'tx_value_date':      str(r[11])[:10] if r[11] else None,
                'tx_charge_date':     str(r[12])[:10] if r[12] else None,
                'tx_charge_value':    _f(r[13]),
                'tx_charge_currency': r[14],
                'tx_amount':          _f(r[15]),
                'tx_category':        r[16],
                'tx_ref':             r[17],
                'tx_card_id':         r[18],
                'tx_balance':         _f(r[19]),
                'tx_description':     r[20],
                'tx_extra_info':      r[21],
                'secondary_transaction_table': r[22],
                'secondary_transaction_id':    r[23],
                'sec_tx_name':                 r[24],
                'sec_tx_date':                 str(r[25])[:10] if r[25] else None,
                'sec_tx_value_date':           str(r[26])[:10] if r[26] else None,
                'sec_tx_charge_date':          str(r[27])[:10] if r[27] else None,
                'sec_tx_charge_value':         _f(r[28]),
                'sec_tx_charge_currency':      r[29],
                'sec_tx_amount':               _f(r[30]),
                'sec_tx_category':             r[31],
                'sec_tx_ref':                  r[32],
                'sec_tx_card_id':              r[33],
                'sec_tx_balance':              _f(r[34]),
                'sec_tx_description':          r[35],
                'sec_tx_extra_info':           r[36],
            }
            for r in rows
        ]

    def check_bill_entry_overlap(
        self, bill_type_id: int, start_month: str, end_month: str, exclude_id: int = None
    ) -> str:
        # Mirrors the client's clientOverlapCheck() exactly: "YYYY-MM" is padded to a
        # whole-month span ("-01".."-31") and mid-month markers ("YYYY-MM-15") are left
        # as-is, then compared with STRICT inequalities so entries that merely touch at
        # a month boundary or at the same mid-month point are not treated as overlapping.
        norm_start = start_month if len(start_month) > 7 else start_month + '-01'
        norm_end   = end_month   if len(end_month)   > 7 else end_month   + '-31'
        sql = """
            SELECT ID FROM BillEntries
            WHERE BillType_ID = %s
              AND (CASE WHEN LENGTH(Start_Month) = 7 THEN Start_Month || '-01' ELSE Start_Month END) < %s
              AND (CASE WHEN LENGTH(End_Month)   = 7 THEN End_Month   || '-31' ELSE End_Month   END) > %s
              {exclude}
            LIMIT 1
        """
        params = [bill_type_id, norm_end, norm_start]
        if exclude_id is not None:
            sql = sql.format(exclude="AND ID <> %s")
            params.append(exclude_id)
        else:
            sql = sql.format(exclude="")
        c = self.connection.cursor()
        c.execute(sql, params)
        row = c.fetchone()
        c.close()
        if row:
            return f"חפיפה עם רשומה קיימת (ID={row[0]})"
        return ''

    def add_bill_entry(
        self, bill_type_id: int, start_month: str, end_month: str,
        transaction_table=None, transaction_id=None, amount=None,
        note: str = '', is_filler: bool = False,
    ) -> int:
        # ON CONFLICT closes the check-then-insert race window: if a concurrent
        # request already inserted the same (bill type, span) between the
        # caller's overlap check and here, this insert is a no-op and returns
        # no row. Caller must treat a None return as "duplicate, rejected".
        row = self.cursor.execute("""
            INSERT INTO BillEntries
                (BillType_ID, Start_Month, End_Month, Transaction_Table,
                 Transaction_ID, Amount, Note, Is_Filler)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (BillType_ID, Start_Month, End_Month) DO NOTHING
            RETURNING ID
        """, (
            bill_type_id, start_month, end_month,
            transaction_table, transaction_id,
            float(amount) if amount is not None else None,
            note or None, int(is_filler),
        )).fetchone()
        return row[0] if row else None

    def update_bill_entry(
        self, entry_id: int, start_month: str, end_month: str,
        note=None, transaction_table=None, transaction_id=None,
        amount=None, is_filler=None,
        secondary_transaction_table=None, secondary_transaction_id=None,
    ) -> None:
        self.cursor.execute("""
            UPDATE BillEntries SET
                Start_Month=%s, End_Month=%s, Note=%s,
                Transaction_Table=%s, Transaction_ID=%s,
                Amount=%s, Is_Filler=%s,
                Secondary_Transaction_Table=%s, Secondary_Transaction_ID=%s
            WHERE ID=%s
        """, (
            start_month, end_month, note or None,
            transaction_table, transaction_id,
            float(amount) if amount is not None else None,
            int(is_filler) if is_filler is not None else 0,
            secondary_transaction_table, secondary_transaction_id,
            entry_id,
        ))

    def delete_bill_entry(self, entry_id: int) -> None:
        self.cursor.execute("DELETE FROM BillEntries WHERE ID=%s", (entry_id,))

    def get_bill_suggestions_dismissed(self) -> set:
        try:
            c = self.connection.cursor()
            c.execute("SELECT name FROM BillSuggestionsDismissed")
            rows = c.fetchall()
            c.close()
            return {r[0] for r in rows}
        except Exception:
            # Table exists with a wrong column name (e.g. case-sensitive "Name").
            # Recreate it with the correct lowercase column and return empty set.
            try:
                self.connection.rollback()
            except Exception:
                pass
            try:
                self.cursor.execute("DROP TABLE IF EXISTS BillSuggestionsDismissed")
                self.cursor.execute(
                    "CREATE TABLE BillSuggestionsDismissed (name TEXT PRIMARY KEY)"
                )
                self.connection.commit()
            except Exception:
                pass
            return set()

    def dismiss_bill_suggestion(self, name: str) -> None:
        self.cursor.execute(
            "INSERT INTO BillSuggestionsDismissed (name) VALUES (%s) ON CONFLICT DO NOTHING",
            (name,)
        )

    # ── Timeline events (housing panel) ─────────────────────────────────────

    def ensure_timeline_tables(self) -> None:
        """Create TimelineEvents and TimelineEventTransactions if absent (once per process: every timeline
        endpoint calls this, and the 12 statements below cost a database round trip each)."""
        if DataBase.__timeline_ready:
            return
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS TimelineEvents (
                ID          SERIAL    PRIMARY KEY,
                Name        TEXT      NOT NULL,
                Event_Date  DATE      NOT NULL,
                Description TEXT,
                Color       TEXT      NOT NULL DEFAULT '#1e9d8b',
                Created_At  TIMESTAMP DEFAULT now()
            )
        """)
        self.cursor.execute(
            "ALTER TABLE TimelineEvents ADD COLUMN IF NOT EXISTS Category TEXT NOT NULL DEFAULT 'mortgage'"
        )
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS TimelineEventTransactions (
                ID                SERIAL  PRIMARY KEY,
                Event_ID          INTEGER NOT NULL REFERENCES TimelineEvents(ID) ON DELETE CASCADE,
                Transaction_Table TEXT    NOT NULL,
                Transaction_ID    INTEGER NOT NULL,
                Note              TEXT
            )
        """)
        # Soft delete: rows are never removed, Deleted_At hides them and a
        # restore just clears it again.
        self.cursor.execute(
            "ALTER TABLE TimelineEvents ADD COLUMN IF NOT EXISTS Deleted_At TIMESTAMP"
        )
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS TimelineCategories (
                Key         TEXT      PRIMARY KEY,
                Label       TEXT      NOT NULL,
                Color       TEXT      NOT NULL,
                Sort_Order  INTEGER   NOT NULL DEFAULT 0,
                Deleted_At  TIMESTAMP,
                Created_At  TIMESTAMP DEFAULT now()
            )
        """)
        for key, label, color, order in self.TIMELINE_SEED_CATEGORIES:
            self.cursor.execute("""
                INSERT INTO TimelineCategories (Key, Label, Color, Sort_Order)
                VALUES (%s, %s, %s, %s) ON CONFLICT (Key) DO NOTHING
            """, (key, label, color, order))
        self.connection.commit()
        DataBase.__timeline_ready = True

    # Built-in categories seeded on first run. mortgage/general are protected:
    # the housing tab is pinned to 'mortgage' and 'general' is the add-event
    # fallback when the "all" filter is selected.
    TIMELINE_SEED_CATEGORIES = (
        ('mortgage', 'שבזי',   '#3b82f6', 1),
        ('general',  'כללי',   '#f59e0b', 2),
        ('eliana',   'אליאנה', '#a855f7', 3),
    )
    TIMELINE_PROTECTED_CATEGORIES = ('mortgage', 'general')

    def get_timeline_categories(self, include_deleted: bool = False) -> list:
        c = self.connection.cursor()
        c.execute("""
            SELECT c.Key, c.Label, c.Color, c.Sort_Order, c.Deleted_At,
                   (SELECT COUNT(*) FROM TimelineEvents e
                     WHERE e.Category = c.Key AND e.Deleted_At IS NULL)
            FROM TimelineCategories c
            ORDER BY c.Sort_Order ASC, c.Created_At ASC
        """)
        rows = c.fetchall()
        c.close()
        out = []
        for r in rows:
            if r[4] is not None and not include_deleted:
                continue
            out.append({
                'key': r[0], 'label': r[1], 'color': r[2], 'sort_order': r[3],
                'deleted': r[4] is not None,
                'deleted_at': str(r[4])[:16] if r[4] else None,
                'event_count': int(r[5] or 0),
                'protected': r[0] in self.TIMELINE_PROTECTED_CATEGORIES,
            })
        return out

    def timeline_category_exists(self, key: str, active_only: bool = True) -> bool:
        c = self.connection.cursor()
        sql = "SELECT 1 FROM TimelineCategories WHERE Key=%s"
        if active_only:
            sql += " AND Deleted_At IS NULL"
        c.execute(sql, (key,))
        found = c.fetchone() is not None
        c.close()
        return found

    def add_timeline_category(self, key: str, label: str, color: str) -> None:
        self.cursor.execute("""
            INSERT INTO TimelineCategories (Key, Label, Color, Sort_Order)
            VALUES (%s, %s, %s, (SELECT COALESCE(MAX(Sort_Order), 0) + 1 FROM TimelineCategories))
        """, (key, label, color))

    def delete_timeline_category(self, key: str) -> None:
        self.cursor.execute(
            "UPDATE TimelineCategories SET Deleted_At=now() WHERE Key=%s AND Deleted_At IS NULL", (key,)
        )

    def restore_timeline_category(self, key: str) -> None:
        self.cursor.execute("UPDATE TimelineCategories SET Deleted_At=NULL WHERE Key=%s", (key,))

    def get_deleted_timeline_events(self) -> list:
        """Events deleted individually (not ones only hidden by a deleted category)."""
        c = self.connection.cursor()
        c.execute("""
            SELECT e.ID, e.Name, e.Event_Date, e.Category, e.Deleted_At, c.Label, c.Color
            FROM TimelineEvents e
            LEFT JOIN TimelineCategories c ON c.Key = e.Category
            WHERE e.Deleted_At IS NOT NULL
            ORDER BY e.Deleted_At DESC
        """)
        rows = c.fetchall()
        c.close()
        return [{
            'id': r[0], 'name': r[1],
            'event_date': str(r[2])[:10] if r[2] else None,
            'category': r[3], 'deleted_at': str(r[4])[:16] if r[4] else None,
            'category_label': r[5] or r[3], 'category_color': r[6] or '#94a3b8',
        } for r in rows]

    def restore_timeline_event(self, event_id: int) -> None:
        """Restore an event, and its category too if that was deleted."""
        self.cursor.execute("UPDATE TimelineEvents SET Deleted_At=NULL WHERE ID=%s", (event_id,))
        self.cursor.execute("""
            UPDATE TimelineCategories SET Deleted_At=NULL
            WHERE Key = (SELECT Category FROM TimelineEvents WHERE ID=%s)
        """, (event_id,))

    def get_timeline_events(self, category: str = None) -> list:
        c = self.connection.cursor()
        if category:
            c.execute("""
                SELECT e.ID, e.Name, e.Event_Date, e.Description, e.Color, e.Category
                FROM TimelineEvents e
                LEFT JOIN TimelineCategories tc ON tc.Key = e.Category
                WHERE e.Deleted_At IS NULL AND tc.Deleted_At IS NULL
                  AND e.Category = %s
                ORDER BY e.Event_Date ASC, e.ID ASC
            """, (category,))
        else:
            c.execute("""
                SELECT e.ID, e.Name, e.Event_Date, e.Description, e.Color, e.Category
                FROM TimelineEvents e
                LEFT JOIN TimelineCategories tc ON tc.Key = e.Category
                WHERE e.Deleted_At IS NULL AND tc.Deleted_At IS NULL
                ORDER BY e.Event_Date ASC, e.ID ASC
            """)
        events = {}
        order = []
        for r in c.fetchall():
            events[r[0]] = {
                'id': r[0],
                'name': r[1],
                'event_date': str(r[2])[:10] if r[2] else None,
                'description': r[3] or '',
                'color': r[4] or '#1e9d8b',
                'category': r[5],
                'transactions': [],
            }
            order.append(r[0])
        c.execute("""
            SELECT
                l.ID, l.Event_ID, l.Transaction_Table, l.Transaction_ID, l.Note,
                CASE WHEN l.Transaction_Table='BankTransactions' THEN b.name
                     WHEN l.Transaction_Table='CardTransactions' THEN cc.name
                END AS tx_name,
                CASE WHEN l.Transaction_Table='BankTransactions' THEN CAST(b.date AS text)
                     WHEN l.Transaction_Table='CardTransactions' THEN CAST(cc.executed_date AS text)
                END AS tx_date,
                CASE WHEN l.Transaction_Table='BankTransactions' THEN (b.income - b.out)
                     -- CardTransactions.Transaction_Value is positive for a charge
                     -- (expense) — negate it to match the app-wide sign convention
                     -- (negative = expense, positive = income) used everywhere else,
                     -- e.g. /api/search/transactions and Final_Value.
                     WHEN l.Transaction_Table='CardTransactions' THEN -cc.transaction_value
                END AS tx_amount
            FROM TimelineEventTransactions l
            LEFT JOIN BankTransactions b
                ON l.Transaction_Table='BankTransactions' AND l.Transaction_ID=b.id
            LEFT JOIN CardTransactions cc
                ON l.Transaction_Table='CardTransactions' AND l.Transaction_ID=cc.id
            ORDER BY l.ID ASC
        """)
        for r in c.fetchall():
            ev = events.get(r[1])
            if ev is None:
                continue
            ev['transactions'].append({
                'link_id': r[0],
                'transaction_table': r[2],
                'transaction_id': r[3],
                'note': r[4] or '',
                'tx_name': r[5],
                'tx_date': str(r[6])[:10] if r[6] else None,
                'tx_amount': float(r[7]) if r[7] is not None else None,
            })
        c.close()
        return [events[eid] for eid in order]

    def add_timeline_event(self, name: str, event_date: str, description: str = '', color: str = '#1e9d8b', category: str = 'general') -> int:
        row = self.cursor.execute("""
            INSERT INTO TimelineEvents (Name, Event_Date, Description, Color, Category)
            VALUES (%s, %s, %s, %s, %s) RETURNING ID
        """, (name, event_date, description or None, color, category)).fetchone()
        return row[0]

    def update_timeline_event(self, event_id: int, name: str, event_date: str, description: str = '', color: str = '#1e9d8b', category: str = 'general') -> None:
        self.cursor.execute("""
            UPDATE TimelineEvents SET Name=%s, Event_Date=%s, Description=%s, Color=%s, Category=%s
            WHERE ID=%s
        """, (name, event_date, description or None, color, category, event_id))

    def delete_timeline_event(self, event_id: int) -> None:
        # Soft delete — kept in the DB so it can be restored.
        self.cursor.execute(
            "UPDATE TimelineEvents SET Deleted_At=now() WHERE ID=%s AND Deleted_At IS NULL", (event_id,)
        )

    def add_timeline_link(self, event_id: int, transaction_table: str, transaction_id: int, note: str = '') -> int:
        row = self.cursor.execute("""
            INSERT INTO TimelineEventTransactions (Event_ID, Transaction_Table, Transaction_ID, Note)
            VALUES (%s, %s, %s, %s) RETURNING ID
        """, (event_id, transaction_table, transaction_id, note or None)).fetchone()
        return row[0]

    def update_timeline_link_note(self, link_id: int, note: str = '') -> None:
        self.cursor.execute(
            "UPDATE TimelineEventTransactions SET Note=%s WHERE ID=%s",
            (note or None, link_id)
        )

    def delete_timeline_link(self, link_id: int) -> None:
        self.cursor.execute("DELETE FROM TimelineEventTransactions WHERE ID=%s", (link_id,))

    # ── Spotify Tracker ────────────────────────────────────────────────────────

    def ensure_spotify_tables(self) -> None:
        """Create Spotify tables if they don't exist yet (idempotent, runs at most once per process)."""
        if DataBase.__spotify_tables_ready:
            return
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS SpotifyMembers (
                ID             SERIAL  PRIMARY KEY,
                Name           TEXT    NOT NULL,
                Is_Exempt      INTEGER DEFAULT 0,
                Is_Active      INTEGER DEFAULT 1,
                Insertion_Date TEXT    NOT NULL
            )
        """)
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS SpotifyMonthlyCharge (
                ID           SERIAL  PRIMARY KEY,
                Month        TEXT    NOT NULL,
                TotalAmount  FLOAT   NOT NULL,
                MemberCount  INTEGER NOT NULL,
                TX_ID        INTEGER,
                Confirmed    INTEGER DEFAULT 1
            )
        """)
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS SpotifyMemberPayments (
                ID           SERIAL  PRIMARY KEY,
                Member_ID    INTEGER NOT NULL REFERENCES SpotifyMembers(ID) ON DELETE CASCADE,
                Amount       FLOAT   NOT NULL,
                Payment_Date TEXT    NOT NULL,
                TX_ID        INTEGER,
                TX_Source    TEXT,
                Note         TEXT,
                Dismissed    INTEGER DEFAULT 0
            )
        """)
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS SpotifyDismissedPayments (
                TX_ID INTEGER PRIMARY KEY
            )
        """)
        # Idempotently add columns that may be missing from tables created by older code
        self.cursor.execute(
            "ALTER TABLE SpotifyMemberPayments ADD COLUMN IF NOT EXISTS Dismissed INTEGER DEFAULT 0"
        )
        self.connection.commit()
        DataBase.__spotify_tables_ready = True

    def ensure_recurring_tables(self) -> None:
        """Create Recurring Charges override tables if they don't exist yet."""
        if DataBase.__recurring_tables_ready:
            return
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS RecurringDismissed (
                Group_Key    TEXT      PRIMARY KEY,
                Dismissed_At TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS RecurringMerges (
                ID            SERIAL    PRIMARY KEY,
                Secondary_Key TEXT      NOT NULL,
                Primary_Key   TEXT      NOT NULL,
                Created_At    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS RecurringExcludedTransactions (
                Table_Name   TEXT      NOT NULL,
                TX_ID        INTEGER   NOT NULL,
                Excluded_At  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (Table_Name, TX_ID)
            )
        """)
        # Cache lives in Postgres (not just the /tmp HTML file) so a fresh
        # Vercel serverless instance — whose /tmp is not guaranteed to
        # persist across invocations — doesn't see "no data yet" and
        # auto-regenerate on every single page load.
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS RecurringCache (
                ID           INTEGER   PRIMARY KEY DEFAULT 1,
                Html         TEXT      NOT NULL,
                Data_Json    TEXT      NOT NULL,
                Generated_At TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CHECK (ID = 1)
            )
        """)
        # Tracks every group_key ever seen qualifying as recurring, across
        # regens, so we can tell "genuinely newly introduced" apart from
        # "was already recurring" and detect bills that silently stopped
        # qualifying (Last_Seen_Month keeps whatever month it was last
        # confirmed recurring in, even after it drops out of the live set).
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS RecurringHistory (
                Group_Key       TEXT      PRIMARY KEY,
                Name            TEXT      NOT NULL,
                First_Seen_Month TEXT     NOT NULL,
                Last_Seen_Month  TEXT     NOT NULL,
                Updated_At       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Last_Status ('active'/'changed'/'stopped' as of the last regen) —
        # added after the table already existed in some deployments, hence
        # the separate defensive ALTER rather than folding it into the
        # CREATE TABLE above. Lets us detect a bill *newly* turning
        # yellow/red (status changed since last regen) instead of
        # re-alerting on every regen for as long as it stays flagged.
        self.cursor.execute("""
            ALTER TABLE RecurringHistory ADD COLUMN IF NOT EXISTS Last_Status TEXT
        """)
        # User-organized folders (purely organizational — independent of the
        # detection algorithm/cache, so moving a bill between folders never
        # needs a regen). Every bill not explicitly assigned lives in the
        # default folder, resolved at read time from the absence of a row in
        # RecurringFolderAssignments rather than written eagerly for every bill.
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS RecurringFolders (
                ID         SERIAL    PRIMARY KEY,
                Name       TEXT      NOT NULL UNIQUE,
                Is_Default BOOLEAN   NOT NULL DEFAULT FALSE,
                Sort_Order INTEGER   NOT NULL DEFAULT 0,
                Created_At TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        self.cursor.execute("""
            INSERT INTO RecurringFolders (Name, Is_Default, Sort_Order)
            SELECT 'כללי', TRUE, 0
            WHERE NOT EXISTS (SELECT 1 FROM RecurringFolders WHERE Is_Default = TRUE)
        """)
        # Assignments cascade-delete with their folder — deleting a
        # non-default folder simply drops these rows, and the affected bills
        # fall back to the default folder automatically at read time.
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS RecurringFolderAssignments (
                Group_Key  TEXT      PRIMARY KEY,
                Folder_Id  INTEGER   NOT NULL REFERENCES RecurringFolders(ID) ON DELETE CASCADE,
                Updated_At TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # A user-made-up display name for a bill — purely a page-local label
        # overlay, never touches the underlying transaction Name column, so
        # it has no effect anywhere outside this page (search, tagger, etc.).
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS RecurringDisplayNames (
                Group_Key   TEXT      PRIMARY KEY,
                Custom_Name TEXT      NOT NULL,
                Updated_At  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        self.connection.commit()
        DataBase.__recurring_tables_ready = True

    def get_recurring_cache(self):
        """Returns {'html': str, 'data_json': str, 'generated_at': datetime} or None."""
        row = self.cursor.execute(
            "SELECT Html, Data_Json, Generated_At FROM RecurringCache WHERE ID=1"
        ).fetchone()
        if not row:
            return None
        return {'html': row[0], 'data_json': row[1], 'generated_at': row[2]}

    def save_recurring_cache(self, html: str, data_json: str) -> None:
        self.cursor.execute("""
            INSERT INTO RecurringCache (ID, Html, Data_Json, Generated_At)
            VALUES (1, %s, %s, CURRENT_TIMESTAMP)
            ON CONFLICT (ID) DO UPDATE SET Html=%s, Data_Json=%s, Generated_At=CURRENT_TIMESTAMP
        """, (html, data_json, html, data_json))
        self.connection.commit()

    def get_last_data_change(self):
        """Latest known "the underlying data changed" timestamp: the newest
        File.Last_update (a file import) or transaction Tagged_At (a
        category/tag edit), whichever is more recent. Used to tell whether a
        cached page (recurring charges, etc.) was generated before or after
        the data it reflects last changed — the basis for a staleness
        indicator on manual-regen pages, since none of them auto-detect this
        on their own otherwise."""
        row = self.cursor.execute("""
            SELECT GREATEST(
                COALESCE((SELECT MAX(Last_update) FROM File), '1970-01-01'::date)::timestamp,
                COALESCE((SELECT MAX(Tagged_At) FROM BankTransactions), '1970-01-01'::timestamp),
                COALESCE((SELECT MAX(Tagged_At) FROM CardTransactions), '1970-01-01'::timestamp)
            )
        """).fetchone()
        return row[0] if row else None

    # ── Card Analysis ────────────────────────────────────────────────────────

    def ensure_card_limits_table(self) -> None:
        """Create the CardLimits table if absent. One row per card the user
        has set a credit limit for — no other table in the schema tracks
        this, so a card with no row here simply has no "available balance"
        figure shown on the Card Analysis page."""
        if DataBase.__card_limits_ready:
            return
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS CardLimits (
                CardID       TEXT      PRIMARY KEY,
                Credit_Limit NUMERIC   NOT NULL,
                Updated_At   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        self.connection.commit()
        DataBase.__card_limits_ready = True

    def get_card_limits(self) -> dict:
        """Returns {CardID: credit_limit} — only cards the user has set a
        limit for have a row here."""
        rows = self.cursor.execute(
            "SELECT CardID, Credit_Limit FROM CardLimits"
        ).fetchall()
        return {r[0]: float(r[1]) for r in rows}

    def set_card_limit(self, card_id: str, amount: float) -> None:
        self.cursor.execute("""
            INSERT INTO CardLimits (CardID, Credit_Limit) VALUES (%s, %s)
            ON CONFLICT (CardID) DO UPDATE SET Credit_Limit=%s, Updated_At=CURRENT_TIMESTAMP
        """, (card_id, amount, amount))
        self.connection.commit()

    def clear_card_limit(self, card_id: str) -> None:
        self.cursor.execute("DELETE FROM CardLimits WHERE CardID=%s", (card_id,))
        self.connection.commit()

    def ensure_account_settings_table(self) -> None:
        """Create the AccountSettings table if absent: per-account choices made on the accounts
        page (inactive flag, owner name, free-text info), keyed by the account name exactly as
        the accounts payload shows it. An account with no row is active, with no owner or info."""
        if DataBase.__account_settings_ready:
            return
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS AccountSettings (
                AccountName TEXT      PRIMARY KEY,
                Inactive    BOOLEAN   NOT NULL DEFAULT FALSE,
                Owner       TEXT,
                Info        TEXT,
                Updated_At  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        self.connection.commit()
        DataBase.__account_settings_ready = True

    def get_account_settings(self) -> dict:
        """{account name: {'inactive': bool, 'owner': str, 'info': str}} for accounts with a row."""
        rows = self.cursor.execute(
            "SELECT AccountName, Inactive, Owner, Info FROM AccountSettings"
        ).fetchall()
        self.connection.commit()   # read-only, but don't leave the shared connection idle in a transaction
        return {r[0]: {'inactive': bool(r[1]), 'owner': r[2] or '', 'info': r[3] or ''} for r in rows}

    # ── New-build housing projects (Mona) ──────────────────────────────────
    _HOUSING_COLS = {'name': 'Name', 'tx_category': 'Tx_Category', 'timeline_category': 'Timeline_Category',
                     'price': 'Price', 'down_pct': 'Down_Pct', 'contract_date': 'Contract_Date',
                     'delivery_date': 'Delivery_Date', 'growth_pct': 'Growth_Pct', 'mortgage_pct': 'Mortgage_Pct'}

    def ensure_housing_project_tables(self) -> None:
        """Create the housing-project tables if absent, and the Mona project with its defaults.

        HousingProjects: one row per project (price, down-payment %, signing/delivery dates, yearly
        growth %, and which transaction tag holds its payments). HousingTxKinds: the user's choice
        for a payment — goes into the apartment price, or an extra cost — keyed by project and a
        transaction key ('BankTransactions:12', 'CardTransactions:7', 'split:3')."""
        if DataBase.__housing_projects_ready:
            return
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS HousingProjects (
                ProjectKey        TEXT      PRIMARY KEY,
                Name              TEXT      NOT NULL,
                Tx_Category       TEXT      NOT NULL,
                Timeline_Category TEXT,
                Price             NUMERIC,
                Down_Pct          NUMERIC   NOT NULL DEFAULT 10,
                Contract_Date     DATE,
                Delivery_Date     DATE,
                Growth_Pct        NUMERIC   NOT NULL DEFAULT 3,
                Updated_At        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # share of the price the mortgage will cover at delivery (own funds = the rest)
        self.cursor.execute(
            "ALTER TABLE HousingProjects ADD COLUMN IF NOT EXISTS Mortgage_Pct NUMERIC NOT NULL DEFAULT 75")
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS HousingTxKinds (
                ProjectKey TEXT NOT NULL,
                Tx_Key     TEXT NOT NULL,
                Kind       TEXT NOT NULL,
                PRIMARY KEY (ProjectKey, Tx_Key)
            )
        """)
        # Mona's payments are the transactions tagged with the "Mona" category
        self.cursor.execute("""
            INSERT INTO HousingProjects (ProjectKey, Name, Tx_Category)
            VALUES ('mona', 'מונה', 'Mona') ON CONFLICT (ProjectKey) DO NOTHING
        """)
        self.connection.commit()
        DataBase.__housing_projects_ready = True

    # The details the user wants to remember about each apartment. Seeded once, when the table is first
    # created (so deleting a row sticks): שבזי gets the information that was once shown on its page
    # (the branch that had it was never merged), Mona gets the labels its box starts with.
    _HOUSING_INFO_SEED = {
        'shabazi': [('כתובת הנכס', 'שבזי שלום 7/18'), ('מספר מונה מים', '70B3D5A9F019A0A9'),
                    ('מספר מונה חשמל', '349305852'), ('מספר נכס', '1105337'),
                    ("מס' נכס בחשבון המים", '75508'), ('חוזה חשמל עדכני (אוגוסט 2026)', '349487146')],
        'mona': [('כתובת', ''), ('מספר מונה חשמל', ''), ('מספר מונה מים', ''), ('איש קשר בחברה', '')],
    }

    def ensure_housing_info_table(self) -> None:
        """Create HousingInfo (apartment key, position, name, detail) if absent, seeding it once."""
        if DataBase.__housing_info_ready:
            return
        is_new = self.cursor.execute("SELECT to_regclass('HousingInfo')").fetchone()[0] is None
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS HousingInfo (
                PropKey  TEXT    NOT NULL,
                Position INTEGER NOT NULL,
                Label    TEXT    NOT NULL,
                Value    TEXT    NOT NULL DEFAULT '',
                PRIMARY KEY (PropKey, Position)
            )
        """)
        if is_new:
            for prop, rows in self._HOUSING_INFO_SEED.items():
                for pos, (label, value) in enumerate(rows):
                    self.cursor.execute(
                        "INSERT INTO HousingInfo (PropKey, Position, Label, Value) VALUES (%s, %s, %s, %s)",
                        (prop, pos, label, value))
        self.connection.commit()
        DataBase.__housing_info_ready = True

    def get_housing_info(self, prop: str) -> list:
        """The apartment's rows in the user's order: [{'label', 'value'}]."""
        rows = self.cursor.execute(
            "SELECT Label, Value FROM HousingInfo WHERE PropKey = %s ORDER BY Position", (prop,)).fetchall()
        self.connection.commit()
        return [{'label': r[0], 'value': r[1]} for r in rows]

    def replace_housing_info(self, prop: str, items: list) -> None:
        """Replace all of the apartment's rows with `items` ([{'label', 'value'}]) in one transaction."""
        try:
            self.cursor.execute("DELETE FROM HousingInfo WHERE PropKey = %s", (prop,))
            for pos, item in enumerate(items):
                self.cursor.execute(
                    "INSERT INTO HousingInfo (PropKey, Position, Label, Value) VALUES (%s, %s, %s, %s)",
                    (prop, pos, item['label'], item['value']))
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

    _HOUSING_SELECT = """SELECT ProjectKey, Name, Tx_Category, Timeline_Category, Price, Down_Pct,
                                Contract_Date, Delivery_Date, Growth_Pct, Mortgage_Pct FROM HousingProjects"""

    @staticmethod
    def _housing_project_dict(row) -> dict:
        return {'key': row[0], 'name': row[1], 'tx_category': row[2], 'timeline_category': row[3],
                'price': float(row[4]) if row[4] is not None else None, 'down_pct': float(row[5]),
                'contract_date': row[6], 'delivery_date': row[7], 'growth_pct': float(row[8]),
                'mortgage_pct': float(row[9])}

    def get_housing_project(self, key: str):
        """The project's settings as a dict (numbers as floats, dates as date objects), or None."""
        row = self.cursor.execute(self._HOUSING_SELECT + " WHERE ProjectKey = %s", (key,)).fetchone()
        self.connection.commit()   # read-only: don't leave the shared connection idle in a transaction
        return self._housing_project_dict(row) if row else None

    def list_housing_projects(self) -> list:
        """Every project's settings, in creation order of their keys."""
        rows = self.cursor.execute(self._HOUSING_SELECT + " ORDER BY ProjectKey").fetchall()
        self.connection.commit()
        return [self._housing_project_dict(r) for r in rows]

    def update_housing_project(self, key: str, **fields) -> None:
        """Set the given fields (see _HOUSING_COLS; None clears) of an existing project."""
        fields = {k: v for k, v in fields.items() if k in self._HOUSING_COLS}
        if not fields:
            return
        sets = ', '.join(f'{self._HOUSING_COLS[k]} = %s' for k in fields)
        self.cursor.execute(
            f"UPDATE HousingProjects SET {sets}, Updated_At = CURRENT_TIMESTAMP WHERE ProjectKey = %s",
            list(fields.values()) + [key])
        if 'tx_category' in fields:     # the only setting the monthly pages use (which payments are investments)
            self.commit_changes()
        else:
            self.connection.commit()

    def get_housing_tx_kinds(self, key: str) -> dict:
        """{transaction key: kind} the user chose for the project's payments."""
        rows = self.cursor.execute(
            "SELECT Tx_Key, Kind FROM HousingTxKinds WHERE ProjectKey = %s", (key,)).fetchall()
        self.connection.commit()
        return {r[0]: r[1] for r in rows}

    def set_housing_tx_kind(self, key: str, tx_key: str, kind) -> None:
        """Remember the user's kind for one payment; None goes back to the automatic one."""
        if kind is None:
            self.cursor.execute("DELETE FROM HousingTxKinds WHERE ProjectKey = %s AND Tx_Key = %s", (key, tx_key))
        else:
            self.cursor.execute("""
                INSERT INTO HousingTxKinds (ProjectKey, Tx_Key, Kind) VALUES (%s, %s, %s)
                ON CONFLICT (ProjectKey, Tx_Key) DO UPDATE SET Kind = EXCLUDED.Kind
            """, (key, tx_key, kind))
        self.commit_changes()       # the monthly analysis shows price payments as investments: its pages are now stale

    def is_outgoing(self, table: str, tx_id: int) -> bool:
        """True when the transaction is money going out (a bank debit / a card charge), False for money in or
        when the row is not found."""
        if table == 'BankTransactions':
            sql = "SELECT Out > 0 FROM BankTransactions WHERE ID = %s"
        elif table == 'CardTransactions':
            sql = "SELECT Transaction_Value > 0 FROM CardTransactions WHERE ID = %s"
        else:
            return False
        row = self.cursor.execute(sql, (int(tx_id),)).fetchone()
        self.connection.commit()
        return bool(row and row[0])

    def ensure_categories_table(self) -> None:
        """Create Categories (the names the tagger offers, in order) if absent, seeding it once from
        categories.json. The list lives here because that file is read-only on the deployed server."""
        if DataBase.__categories_ready:
            return
        if self.cursor.execute("SELECT to_regclass('Categories')").fetchone()[0] is None:
            import json
            from Constants import Paths
            with open(Paths.CATEGORY_JSON, encoding='utf-8-sig') as f:
                seed = json.load(f)      # read first: an unreadable file must not leave an empty table
            self.cursor.execute(
                "CREATE TABLE IF NOT EXISTS Categories (Name TEXT PRIMARY KEY, Position INTEGER NOT NULL)")
            for name in seed:
                self._insert_category(name)
        self.connection.commit()
        DataBase.__categories_ready = True

    def _insert_category(self, name: str) -> bool:
        """Put `name` at the end of the list; False when it is already there. The caller commits."""
        self.cursor.execute("""
            INSERT INTO Categories (Name, Position)
            SELECT %s, COALESCE(MAX(Position), 0) + 1 FROM Categories WHERE TRUE
            ON CONFLICT (Name) DO NOTHING
        """, (name,))
        return self.cursor.rowcount > 0

    def get_categories(self) -> list:
        """The category names, oldest first."""
        self.ensure_categories_table()
        rows = self.cursor.execute("SELECT Name FROM Categories ORDER BY Position, Name").fetchall()
        self.connection.commit()
        return [r[0] for r in rows]

    def add_category(self, name: str) -> bool:
        """Add `name` to the list; False when it already exists."""
        self.ensure_categories_table()
        added = self._insert_category(name)
        self.connection.commit()
        return added

    def canonical_category(self, name: str) -> str:
        """`name` spelled as the category is in the list ("MONA" -> "Mona"); unchanged when there is
        no such category. Transactions are matched on the exact spelling, so a project must use that one."""
        wanted = name.strip().casefold()
        for c in self.get_categories():
            if c.strip().casefold() == wanted:
                return c
        return name

    def ensure_auto_tag_rules_table(self) -> None:
        """Create AutoTagRules (business name -> category, 'No Match', or NULL = not decided) if absent,
        seeding it once from auto_tagger.json. The rules live here because that file is read-only on the
        deployed server."""
        if DataBase.__auto_tag_rules_ready:
            return
        if self.cursor.execute("SELECT to_regclass('AutoTagRules')").fetchone()[0] is None:
            import json
            from Constants import Paths
            with open(Paths.AUTO_TAGGER_JSON, encoding='utf-8-sig') as f:
                seed = list(json.load(f).items())      # read first: an unreadable file must not leave an empty table
            self.cursor.execute("CREATE TABLE IF NOT EXISTS AutoTagRules (Name TEXT PRIMARY KEY, Category TEXT)")
            for start in range(0, len(seed), 500):     # many rows per statement: one round trip per rule is too slow
                chunk = seed[start:start + 500]
                self.cursor.execute(
                    f"INSERT INTO AutoTagRules (Name, Category) VALUES {', '.join(['(%s, %s)'] * len(chunk))} "
                    "ON CONFLICT (Name) DO NOTHING",
                    tuple(value for rule in chunk for value in rule))
        self.connection.commit()
        DataBase.__auto_tag_rules_ready = True

    def get_auto_tag_rules(self) -> dict:
        """Every rule as {name: category / 'No Match' / None}."""
        self.ensure_auto_tag_rules_table()
        rows = self.cursor.execute("SELECT Name, Category FROM AutoTagRules ORDER BY Name").fetchall()
        self.connection.commit()
        return {r[0]: r[1] for r in rows}

    def find_auto_tag_rule(self, name: str) -> tuple:
        """(exists, rule) for one name: a null rule is (True, None), no rule at all is (False, None)."""
        self.ensure_auto_tag_rules_table()
        row = self.cursor.execute("SELECT Category FROM AutoTagRules WHERE Name = %s", (name,)).fetchone()
        self.connection.commit()
        return (True, row[0]) if row else (False, None)

    def set_auto_tag_rule(self, name: str, rule) -> None:
        """Add or replace the rule of `name`."""
        self.ensure_auto_tag_rules_table()
        self.cursor.execute("""
            INSERT INTO AutoTagRules (Name, Category) VALUES (%s, %s)
            ON CONFLICT (Name) DO UPDATE SET Category = EXCLUDED.Category
        """, (name, rule))
        self.connection.commit()

    def redirect_auto_tag_rules(self, frm: str, to: str) -> int:
        """Point every rule of category `frm` at `to` (a category rename or merge); returns how many."""
        self.ensure_auto_tag_rules_table()
        self.cursor.execute("UPDATE AutoTagRules SET Category = %s WHERE Category = %s", (to, frm))
        count = self.cursor.rowcount
        self.connection.commit()
        return count

    def get_project_transactions(self, category: str) -> list:
        """Bank and card payments tagged `category` (splits applied), oldest first, as dicts:
        key, table, id, date, name, description, out, income.

        Card payments go through the same price processing as the housing page's table. `key`
        identifies the row for the user's per-payment choices; a split row has its own id space,
        so its key is 'split:<id>'. Only the tagged rows are read (not the whole tables)."""
        from src_utils.calculations import SimpleMath
        from datetime import datetime as _dt

        def _as_date(v):
            return v.date() if isinstance(v, _dt) else v if hasattr(v, 'year') else pd.to_datetime(v).date()

        # an original tagged elsewhere can still have a split row tagged `category`
        split_origs = {}
        splits = self.get_all_splits()      # read once: the tagged-elsewhere lookup and both frames below
        for s in splits:
            if s['category'] == category:
                split_origs.setdefault(s['orig_table'], set()).add(s['orig_id'])

        out = []
        for table in ('BankTransactions', 'CardTransactions'):
            raw = self.get_transactions(table, category_filter=category, name_filter=None)
            ids = split_origs.get(table)
            if ids:
                rows = self.cursor.execute(
                    f"SELECT *, '{table}' AS TableName FROM {table} WHERE ID = ANY(%s)", (sorted(ids),)).fetchall()
                more = pd.DataFrame(rows, columns=[d[0] for d in self.cursor.description])
                raw = pd.concat([raw, more], ignore_index=True).drop_duplicates(subset=['ID'])
            raw = self.apply_splits_to_df(raw, splits)
            if raw.empty:
                continue
            raw = raw[raw['Category'] == category].reset_index(drop=True)
            if raw.empty:
                continue
            is_split = raw['_split_orig_id'].notna() if '_split_orig_id' in raw.columns else pd.Series(False, index=raw.index)
            if table == 'BankTransactions':
                for i, r in raw.iterrows():
                    out.append({'table': table, 'id': int(r['ID']), 'split': bool(is_split[i]),
                                'date': _as_date(r['Date']), 'name': str(r['Name'] or ''),
                                'description': str(r.get('Description') or ''),
                                'out': float(r['Out'] or 0), 'income': float(r['Income'] or 0)})
            else:
                proc = SimpleMath.process_prices(raw, date=_dt.now(), general_analysis=False)
                split_ids = set(raw.loc[is_split, 'ID']) if is_split.any() else set()
                for _, r in proc.iterrows():
                    v = float(r['Final_Value'])
                    out.append({'table': table, 'id': int(r['ID']), 'split': r['ID'] in split_ids,
                                'date': _as_date(r['Executed_Date']), 'name': str(r['Name'] or ''),
                                'description': str(r.get('Description') or ''),
                                'out': abs(v) if v < 0 else 0.0, 'income': v if v > 0 else 0.0})
        for t in out:
            t['key'] = f"split:{t['id']}" if t.pop('split') else f"{t['table']}:{t['id']}"
        return sorted(out, key=lambda t: (t['date'], t['key']))

    def update_account_settings(self, name: str, **fields) -> None:
        """Upsert the given fields (inactive / owner / info) for one account; others keep their value."""
        cols = {'inactive': 'Inactive', 'owner': 'Owner', 'info': 'Info'}
        fields = {k: v for k, v in fields.items() if k in cols}
        if not fields:
            return
        names = [cols[k] for k in fields]
        values = list(fields.values())
        sets = ', '.join(f'{c}=EXCLUDED.{c}' for c in names)
        self.cursor.execute(
            f"INSERT INTO AccountSettings (AccountName, {', '.join(names)}) "
            f"VALUES (%s, {', '.join(['%s'] * len(names))}) "
            f"ON CONFLICT (AccountName) DO UPDATE SET {sets}, Updated_At=CURRENT_TIMESTAMP",
            [name] + values)
        self.connection.commit()

    def get_recurring_history(self) -> dict:
        """Returns {group_key: {'name', 'first_seen_month', 'last_seen_month', 'last_status'}}.
        last_status is None for rows written before this column existed, or
        for any group never yet processed by apply_history_tracking's status
        tracking (treated as "no baseline to compare against" there)."""
        rows = self.cursor.execute(
            "SELECT Group_Key, Name, First_Seen_Month, Last_Seen_Month, Last_Status FROM RecurringHistory"
        ).fetchall()
        return {
            r[0]: {'name': r[1], 'first_seen_month': r[2], 'last_seen_month': r[3], 'last_status': r[4]}
            for r in rows
        }

    def upsert_recurring_history(self, group_key: str, name: str,
                                  first_seen_month: str, last_seen_month: str,
                                  last_status: str = None) -> None:
        """Insert a new history row, or update Name/Last_Seen_Month (and
        Last_Status, when given) for an existing one (First_Seen_Month never
        changes once recorded). Does not commit — caller commits once after
        the whole batch."""
        self.cursor.execute("""
            INSERT INTO RecurringHistory (Group_Key, Name, First_Seen_Month, Last_Seen_Month, Last_Status)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (Group_Key) DO UPDATE SET
                Name=%s, Last_Seen_Month=%s,
                Last_Status=COALESCE(%s, RecurringHistory.Last_Status),
                Updated_At=CURRENT_TIMESTAMP
        """, (group_key, name, first_seen_month, last_seen_month, last_status,
              name, last_seen_month, last_status))

    def get_recurring_dismissed(self) -> set:
        rows = self.cursor.execute("SELECT Group_Key FROM RecurringDismissed").fetchall()
        return {r[0] for r in rows}

    def dismiss_recurring_group(self, group_key: str) -> None:
        self.cursor.execute(
            "INSERT INTO RecurringDismissed (Group_Key) VALUES (%s) ON CONFLICT DO NOTHING",
            (group_key,)
        )
        self.connection.commit()

    def restore_recurring_group(self, group_key: str) -> None:
        self.cursor.execute("DELETE FROM RecurringDismissed WHERE Group_Key=%s", (group_key,))
        self.connection.commit()

    def get_recurring_merges(self) -> dict:
        """Returns {secondary_key: primary_key}."""
        rows = self.cursor.execute("SELECT Secondary_Key, Primary_Key FROM RecurringMerges").fetchall()
        return {r[0]: r[1] for r in rows}

    def add_recurring_merge(self, secondary_key: str, primary_key: str) -> None:
        self.cursor.execute(
            "DELETE FROM RecurringMerges WHERE Secondary_Key=%s", (secondary_key,)
        )
        self.cursor.execute(
            "INSERT INTO RecurringMerges (Secondary_Key, Primary_Key) VALUES (%s, %s)",
            (secondary_key, primary_key)
        )
        self.connection.commit()

    def get_recurring_excluded_tx(self) -> set:
        """Returns a set of (table_name, tx_id) tuples."""
        rows = self.cursor.execute(
            "SELECT Table_Name, TX_ID FROM RecurringExcludedTransactions"
        ).fetchall()
        return {(r[0], r[1]) for r in rows}

    def exclude_recurring_tx(self, table_name: str, tx_id: int) -> None:
        self.cursor.execute(
            "INSERT INTO RecurringExcludedTransactions (Table_Name, TX_ID) VALUES (%s, %s) "
            "ON CONFLICT DO NOTHING",
            (table_name, int(tx_id))
        )
        self.connection.commit()

    def get_recurring_folders(self) -> list:
        """Returns [{'id', 'name', 'is_default', 'sort_order'}, ...] ordered for display."""
        rows = self.cursor.execute(
            "SELECT ID, Name, Is_Default, Sort_Order FROM RecurringFolders ORDER BY Is_Default, Sort_Order, ID"
        ).fetchall()
        return [{'id': r[0], 'name': r[1], 'is_default': bool(r[2]), 'sort_order': r[3]} for r in rows]

    def create_recurring_folder(self, name: str) -> int:
        row = self.cursor.execute(
            "INSERT INTO RecurringFolders (Name) VALUES (%s) RETURNING ID", (name,)
        ).fetchone()
        self.connection.commit()
        return row[0]

    def rename_recurring_folder(self, folder_id: int, name: str) -> None:
        self.cursor.execute(
            "UPDATE RecurringFolders SET Name=%s WHERE ID=%s AND Is_Default=FALSE",
            (name, int(folder_id))
        )
        self.connection.commit()

    def delete_recurring_folder(self, folder_id: int) -> None:
        """Deletes a non-default folder. Bills assigned to it fall back to the
        default folder automatically — their RecurringFolderAssignments row
        cascade-deletes with the folder, and "no row" reads as default."""
        self.cursor.execute(
            "DELETE FROM RecurringFolders WHERE ID=%s AND Is_Default=FALSE", (int(folder_id),)
        )
        self.connection.commit()

    def get_recurring_folder_assignments(self) -> dict:
        """Returns {group_key: folder_id} — only bills explicitly moved out of
        the default folder have a row here."""
        rows = self.cursor.execute(
            "SELECT Group_Key, Folder_Id FROM RecurringFolderAssignments"
        ).fetchall()
        return {r[0]: r[1] for r in rows}

    def set_recurring_folder_assignment(self, group_key: str, folder_id: int) -> None:
        self.cursor.execute("""
            INSERT INTO RecurringFolderAssignments (Group_Key, Folder_Id) VALUES (%s, %s)
            ON CONFLICT (Group_Key) DO UPDATE SET Folder_Id=%s, Updated_At=CURRENT_TIMESTAMP
        """, (group_key, int(folder_id), int(folder_id)))
        self.connection.commit()

    def get_recurring_display_names(self) -> dict:
        """Returns {group_key: custom_name} — only bills the user has
        given a made-up display name have a row here."""
        rows = self.cursor.execute(
            "SELECT Group_Key, Custom_Name FROM RecurringDisplayNames"
        ).fetchall()
        return {r[0]: r[1] for r in rows}

    def set_recurring_display_name(self, group_key: str, name: str) -> None:
        self.cursor.execute("""
            INSERT INTO RecurringDisplayNames (Group_Key, Custom_Name) VALUES (%s, %s)
            ON CONFLICT (Group_Key) DO UPDATE SET Custom_Name=%s, Updated_At=CURRENT_TIMESTAMP
        """, (group_key, name, name))
        self.connection.commit()

    def clear_recurring_display_name(self, group_key: str) -> None:
        self.cursor.execute("DELETE FROM RecurringDisplayNames WHERE Group_Key=%s", (group_key,))
        self.connection.commit()

    def get_spotify_members(self) -> list:
        rows = self.cursor.execute(
            "SELECT ID, Name, Is_Exempt, Is_Active FROM SpotifyMembers ORDER BY Name"
        ).fetchall()
        return [{'id': r[0], 'name': r[1], 'is_exempt': bool(r[2]), 'is_active': bool(r[3])} for r in rows]

    def add_spotify_member(self, name: str, is_exempt: int = 0) -> int:
        from datetime import date
        row = self.cursor.execute(
            "INSERT INTO SpotifyMembers (Name, Is_Exempt, Is_Active, Insertion_Date) VALUES (%s, %s, 1, %s) RETURNING ID",
            (name, int(is_exempt), date.today().isoformat())
        ).fetchone()
        self.connection.commit()
        return row[0]

    def update_spotify_member(self, member_id: int, name: str, is_exempt: int = 0, is_active: int = 1) -> None:
        self.cursor.execute(
            "UPDATE SpotifyMembers SET Name=%s, Is_Exempt=%s, Is_Active=%s WHERE ID=%s",
            (name, int(is_exempt), int(is_active), member_id)
        )
        self.connection.commit()

    def delete_spotify_member(self, member_id: int) -> None:
        self.cursor.execute("DELETE FROM SpotifyMembers WHERE ID=%s", (member_id,))
        self.connection.commit()

    def get_spotify_charges(self) -> list:
        rows = self.cursor.execute(
            "SELECT ID, Month, TotalAmount, MemberCount, TX_ID, Confirmed FROM SpotifyMonthlyCharge ORDER BY Month DESC"
        ).fetchall()
        return [
            {'id': r[0], 'month': r[1], 'total_amount': float(r[2]),
             'member_count': r[3], 'tx_id': r[4], 'confirmed': bool(r[5])}
            for r in rows
        ]

    def add_spotify_charge(
        self, month: str, total_amount: float, member_count: int,
        tx_id=None, confirmed: int = 1
    ) -> int:
        row = self.cursor.execute(
            "INSERT INTO SpotifyMonthlyCharge (Month, TotalAmount, MemberCount, TX_ID, Confirmed) VALUES (%s, %s, %s, %s, %s) RETURNING ID",
            (month, float(total_amount), int(member_count), tx_id, int(confirmed))
        ).fetchone()
        self.connection.commit()
        return row[0]

    def update_spotify_charge(
        self, charge_id: int, total_amount: float, member_count: int, confirmed: int = 1
    ) -> None:
        self.cursor.execute(
            "UPDATE SpotifyMonthlyCharge SET TotalAmount=%s, MemberCount=%s, Confirmed=%s WHERE ID=%s",
            (float(total_amount), int(member_count), int(confirmed), charge_id)
        )
        self.connection.commit()

    def get_spotify_payments(self, member_id: int = None) -> list:
        if member_id is not None:
            rows = self.cursor.execute(
                "SELECT ID, Member_ID, Amount, Payment_Date, TX_ID, TX_Source, Note FROM SpotifyMemberPayments WHERE Member_ID=%s AND Dismissed=0 ORDER BY Payment_Date DESC",
                (member_id,)
            ).fetchall()
        else:
            rows = self.cursor.execute(
                "SELECT ID, Member_ID, Amount, Payment_Date, TX_ID, TX_Source, Note FROM SpotifyMemberPayments WHERE Dismissed=0 ORDER BY Payment_Date DESC"
            ).fetchall()
        return [
            {'id': r[0], 'member_id': r[1], 'amount': float(r[2]),
             'payment_date': r[3], 'tx_id': r[4], 'tx_source': r[5], 'note': r[6]}
            for r in rows
        ]

    def get_spotify_assigned_tx_ids(self) -> set:
        rows = self.cursor.execute(
            "SELECT TX_ID FROM SpotifyMemberPayments WHERE TX_ID IS NOT NULL AND Dismissed=0"
        ).fetchall()
        return {r[0] for r in rows}

    def add_spotify_payment(
        self, member_id: int, amount: float, payment_date: str,
        tx_id=None, tx_source: str = None, note: str = None
    ) -> int:
        row = self.cursor.execute(
            "INSERT INTO SpotifyMemberPayments (Member_ID, Amount, Payment_Date, TX_ID, TX_Source, Note) VALUES (%s, %s, %s, %s, %s, %s) RETURNING ID",
            (int(member_id), float(amount), payment_date, tx_id, tx_source, note)
        ).fetchone()
        self.connection.commit()
        return row[0]

    def delete_spotify_payment(self, payment_id: int) -> None:
        self.cursor.execute("DELETE FROM SpotifyMemberPayments WHERE ID=%s", (payment_id,))
        self.connection.commit()

    def dismiss_spotify_payment(self, tx_id: int) -> None:
        self.cursor.execute(
            "UPDATE SpotifyMemberPayments SET Dismissed=1 WHERE TX_ID=%s",
            (int(tx_id),)
        )
        self.connection.commit()

    def dismiss_spotify_unmatched(self, tx_id: int) -> None:
        """Dismiss an unmatched Spotify transaction so it no longer appears in the list."""
        self.cursor.execute(
            "INSERT INTO SpotifyDismissedPayments (TX_ID) VALUES (%s) ON CONFLICT DO NOTHING",
            (int(tx_id),)
        )
        self.connection.commit()

    # ── Tagger UI helpers ─────────────────────────────────────────────────────

    def get_untagged_recent(self, limit: int = 2000) -> list:
        bank = self.cursor.execute("""
            SELECT ID, Name, Date, Out, Income
            FROM BankTransactions
            WHERE Category = 'NotCategorized'
            ORDER BY ID DESC LIMIT %s
        """, (limit,)).fetchall()
        card = self.cursor.execute("""
            SELECT ID, Name, Executed_Date, Charge_Date, Charge_Value,
                   Transaction_Value, Charge_Currency, Value_Currency, CardID
            FROM CardTransactions
            WHERE Category = 'NotCategorized'
            ORDER BY ID DESC LIMIT %s
        """, (limit,)).fetchall()
        result = []
        for r in bank:
            result.append({
                'table_name': 'BankTransactions', 'id': r[0], 'name': r[1] or '',
                'exec_date': str(r[2] or '')[:10], 'charge_date': str(r[2] or '')[:10],
                'charge_value': float(r[3]) if r[3] is not None else None,
                'transaction_value': float(r[4]) if r[4] is not None else None,
                'currency': 'ILS', 'value_currency': 'ILS', 'card_id': None,
            })
        for r in card:
            result.append({
                'table_name': 'CardTransactions', 'id': r[0], 'name': r[1] or '',
                'exec_date': str(r[2] or '')[:10], 'charge_date': str(r[3] or '')[:10],
                'charge_value': float(r[4]) if r[4] is not None else None,
                'transaction_value': float(r[5]) if r[5] is not None else None,
                'currency': r[6] or 'ILS', 'value_currency': r[7] or 'ILS', 'card_id': r[8],
            })
        result.sort(key=lambda x: x.get('exec_date') or '', reverse=True)
        # Read-only, but the shared connection has autocommit off — without this,
        # the transaction sits idle after we return, Neon eventually kills it, and
        # the next unrelated request (e.g. a tag UPDATE) fails on the dead connection.
        self.connection.commit()
        return result[:limit]

    def count_untagged_total(self) -> int:
        b = self.cursor.execute(
            "SELECT COUNT(*) FROM BankTransactions WHERE Category='NotCategorized'"
        ).fetchone()[0] or 0
        c = self.cursor.execute(
            "SELECT COUNT(*) FROM CardTransactions WHERE Category='NotCategorized'"
        ).fetchone()[0] or 0
        self.connection.commit()
        return b + c

    def get_recently_tagged(self, limit: int = 30) -> list:
        bank = self.cursor.execute("""
            SELECT ID, Name, Date, Out, Income, Category, Reserved, Tagged_At
            FROM BankTransactions
            WHERE Category IS NOT NULL AND Category != 'NotCategorized'
            ORDER BY Tagged_At DESC NULLS LAST, ID DESC LIMIT %s
        """, (limit,)).fetchall()
        card = self.cursor.execute("""
            SELECT ID, Name, Executed_Date, Charge_Value, Transaction_Value,
                   Charge_Currency, Value_Currency, CardID, Category, Reserved, Tagged_At
            FROM CardTransactions
            WHERE Category IS NOT NULL AND Category != 'NotCategorized'
            ORDER BY Tagged_At DESC NULLS LAST, ID DESC LIMIT %s
        """, (limit,)).fetchall()
        result = []
        for r in bank:
            result.append({
                'table_name': 'BankTransactions', 'id': r[0], 'name': r[1] or '',
                'exec_date': str(r[2] or '')[:10], 'charge_date': str(r[2] or '')[:10],
                'charge_value': float(r[3]) if r[3] is not None else None,
                'transaction_value': float(r[4]) if r[4] is not None else None,
                'currency': 'ILS', 'value_currency': 'ILS', 'card_id': None,
                'category': r[5] or '', 'reserved': r[6], 'tagged_at': r[7],
            })
        for r in card:
            result.append({
                'table_name': 'CardTransactions', 'id': r[0], 'name': r[1] or '',
                'exec_date': str(r[2] or '')[:10], 'charge_date': str(r[2] or '')[:10],
                'charge_value': float(r[3]) if r[3] is not None else None,
                'transaction_value': float(r[4]) if r[4] is not None else None,
                'currency': r[5] or 'ILS', 'value_currency': r[6] or 'ILS',
                'card_id': r[7], 'category': r[8] or '', 'reserved': r[9], 'tagged_at': r[10],
            })
        # Sort by tagged time (most recent first); rows never re-tagged since the
        # Tagged_At column was added fall back to ID so they still land in a
        # sensible (insertion) order instead of all clumping at the bottom.
        _min_dt = datetime.min
        result.sort(key=lambda x: (x.get('tagged_at') or _min_dt, x.get('id') or 0), reverse=True)
        self.connection.commit()
        return result[:limit]

    def get_high_value_untagged(self, threshold: float = 500) -> list:
        bank = self.cursor.execute("""
            SELECT ID, Name, Date, Out, Income
            FROM BankTransactions
            WHERE Category = 'NotCategorized'
              AND (COALESCE(Out,0) >= %s OR COALESCE(Income,0) >= %s)
            ORDER BY GREATEST(COALESCE(Out,0), COALESCE(Income,0)) DESC
        """, (threshold, threshold)).fetchall()
        card = self.cursor.execute("""
            SELECT ID, Name, Executed_Date, Charge_Date, Charge_Value,
                   Transaction_Value, Charge_Currency, Value_Currency, CardID
            FROM CardTransactions
            WHERE Category = 'NotCategorized'
              AND (COALESCE(Charge_Value,0) >= %s OR COALESCE(Transaction_Value,0) >= %s)
            ORDER BY GREATEST(COALESCE(Charge_Value,0), COALESCE(Transaction_Value,0)) DESC
        """, (threshold, threshold)).fetchall()
        result = []
        for r in bank:
            result.append({
                'table_name': 'BankTransactions', 'id': r[0], 'name': r[1] or '',
                'exec_date': str(r[2] or '')[:10], 'charge_date': str(r[2] or '')[:10],
                'charge_value': float(r[3]) if r[3] is not None else None,
                'transaction_value': float(r[4]) if r[4] is not None else None,
                'currency': 'ILS', 'value_currency': 'ILS', 'card_id': None,
            })
        for r in card:
            result.append({
                'table_name': 'CardTransactions', 'id': r[0], 'name': r[1] or '',
                'exec_date': str(r[2] or '')[:10], 'charge_date': str(r[3] or '')[:10],
                'charge_value': float(r[4]) if r[4] is not None else None,
                'transaction_value': float(r[5]) if r[5] is not None else None,
                'currency': r[6] or 'ILS', 'value_currency': r[7] or 'ILS', 'card_id': r[8],
            })
        self.connection.commit()
        return result

    def count_category_usages(self) -> dict:
        rows = self.cursor.execute("""
            SELECT Category, COUNT(*) FROM (
                SELECT Category FROM BankTransactions
                WHERE Category IS NOT NULL AND Category != 'NotCategorized'
                UNION ALL
                SELECT Category FROM CardTransactions
                WHERE Category IS NOT NULL AND Category != 'NotCategorized'
            ) t GROUP BY Category
        """).fetchall()
        self.connection.commit()
        return {r[0]: r[1] for r in rows}

    def count_auto_tagged_per_name(self) -> dict:
        rows = self.cursor.execute("""
            SELECT Name, COUNT(*) FROM (
                SELECT Name FROM BankTransactions WHERE Reserved = 1
                UNION ALL
                SELECT Name FROM CardTransactions WHERE Reserved = 1
            ) t GROUP BY Name
        """).fetchall()
        self.connection.commit()
        return {r[0]: r[1] for r in rows}

    def search_tagged(self, q: str) -> list:
        try:
            id_val = int(q)
            bank = self.cursor.execute("""
                SELECT ID, Name, Date, Out, Income, Category, Reserved
                FROM BankTransactions WHERE ID = %s
            """, (id_val,)).fetchall()
            card = self.cursor.execute("""
                SELECT ID, Name, Executed_Date, Charge_Value, Transaction_Value,
                       Charge_Currency, Value_Currency, CardID, Category, Reserved
                FROM CardTransactions WHERE ID = %s
            """, (id_val,)).fetchall()
        except ValueError:
            pat = '%' + q.lower() + '%'
            bank = self.cursor.execute("""
                SELECT ID, Name, Date, Out, Income, Category, Reserved
                FROM BankTransactions
                WHERE Category IS NOT NULL AND Category != 'NotCategorized'
                  AND LOWER(Name) LIKE %s
                ORDER BY ID DESC LIMIT 50
            """, (pat,)).fetchall()
            card = self.cursor.execute("""
                SELECT ID, Name, Executed_Date, Charge_Value, Transaction_Value,
                       Charge_Currency, Value_Currency, CardID, Category, Reserved
                FROM CardTransactions
                WHERE Category IS NOT NULL AND Category != 'NotCategorized'
                  AND LOWER(Name) LIKE %s
                ORDER BY ID DESC LIMIT 50
            """, (pat,)).fetchall()
        result = []
        for r in bank:
            result.append({
                'table_name': 'BankTransactions', 'id': r[0], 'name': r[1] or '',
                'exec_date': str(r[2] or '')[:10], 'charge_date': str(r[2] or '')[:10],
                'charge_value': float(r[3]) if r[3] is not None else None,
                'transaction_value': float(r[4]) if r[4] is not None else None,
                'currency': 'ILS', 'value_currency': 'ILS', 'card_id': None,
                'category': r[5] or '', 'reserved': r[6],
            })
        for r in card:
            result.append({
                'table_name': 'CardTransactions', 'id': r[0], 'name': r[1] or '',
                'exec_date': str(r[2] or '')[:10], 'charge_date': str(r[2] or '')[:10],
                'charge_value': float(r[3]) if r[3] is not None else None,
                'transaction_value': float(r[4]) if r[4] is not None else None,
                'currency': r[5] or 'ILS', 'value_currency': r[6] or 'ILS',
                'card_id': r[7], 'category': r[8] or '', 'reserved': r[9],
            })
        self.connection.commit()
        return result

    def set_category_ui(self, table: str, id_: int, category: str, is_auto: bool = False) -> None:
        reserved = 1 if is_auto else 0
        self.cursor.execute(
            f"UPDATE {table} SET Category=%s, Reserved=%s, Tagged_At=CURRENT_TIMESTAMP WHERE ID=%s",
            (category, reserved, int(id_))
        )
        self.commit_changes()

    def remap_auto_tagged(self, name: str, new_category: str) -> int:
        updated = 0
        for tbl in ('BankTransactions', 'CardTransactions'):
            self.cursor.execute(
                f"UPDATE {tbl} SET Category=%s WHERE Name=%s AND Reserved=1",
                (new_category, name)
            )
            updated += self.cursor.rowcount
        if updated:
            self.commit_changes()
        else:
            self.connection.commit()
        return updated

    def get_splits_for_transaction(self, table: str, tx_id: int) -> list:
        rows = self.cursor.execute("""
            SELECT ID, Amount, Description, Category
            FROM TransactionSplits WHERE Original_Table=%s AND Original_ID=%s ORDER BY ID
        """, (table, int(tx_id))).fetchall()
        return [{'split_id': r[0], 'amount': float(r[1]),
                 'description': r[2] or '', 'category': r[3]} for r in rows]

    def create_splits(self, table: str, tx_id: int, splits: list) -> list:
        ids = []
        for s in splits:
            self.cursor.execute("""
                INSERT INTO TransactionSplits (Original_Table, Original_ID, Amount, Description, Category)
                VALUES (%s, %s, %s, %s, %s) RETURNING ID
            """, (table, int(tx_id), float(s['amount']), s.get('description', ''), s['category']))
            ids.append(self.cursor.fetchone()[0])
        return ids

    def revert_splits(self, table: str, tx_id: int) -> int:
        self.cursor.execute(
            "DELETE FROM TransactionSplits WHERE Original_Table=%s AND Original_ID=%s",
            (table, int(tx_id))
        )
        return self.cursor.rowcount

