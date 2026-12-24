"""
services/supabase_service.py

Supabase (Postgres) integration layer, built on SQLAlchemy Core + psycopg 3.
Drop-in replacement for the previous services/mysql_service.py: the public
method surface is identical, so sync_service.py is unchanged apart from
imports.

Why a direct Postgres connection rather than supabase-py / PostgREST:
this pipeline creates and alters tables at runtime and bulk-upserts whole
pages at a time. PostgREST cannot issue DDL at all, and its per-request
overhead makes large backfills slow. Supabase is plain Postgres underneath,
so we simply connect to it as such. The service-role/postgres database user
also bypasses RLS, which is what a backend ETL wants.

Responsibilities (unchanged in intent from the MySQL version):
- create tables on the fly from inferred schema
- detect and additively apply schema drift: new columns are added, and
  legacy VARCHAR columns are PROMOTED TO TEXT when needed (never dropped
  or narrowed)
- upsert batches via INSERT ... ON CONFLICT (pk) DO UPDATE
- validate rows before insert: rows with a null/empty primary key are
  quarantined (they cannot be safely upserted) rather than failing the run
- track per-service sync state in etl_sync_state: the incremental watermark
  (last_sync_at), the backfill progress marker (history_through), and the
  in-flight pagination resume link (resume_url)
- persist failed batches to failed_records/ and quarantined rows to
  quarantine/ for inspection / replay

Postgres-specific behaviour worth knowing:
- Session time zone is pinned to UTC, so naive datetimes (the watermark)
  and tz-aware ones (parsed from BC) both land as the correct instant.
- Prepared statements are disabled by default because Supabase's
  transaction pooler (port 6543 / *.pooler.supabase.com) is PgBouncer in
  transaction mode and does not support them.
- Tables created here get RLS enabled by default so they are not readable
  through the project's public anon key. See SUPABASE_ENABLE_RLS.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event, text


class DiskGuardError(RuntimeError):
    """Raised when the database is too close to the disk limit to write safely."""
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError, ProgrammingError, SQLAlchemyError

from config import SupabaseConfig
from utils.schema_helper import (
    RAW_JSON_COL,
    SYNCED_AT_COL,
    build_create_table_sql,
    infer_schema,
    normalize_column_name,
    normalize_pk,
    qualified_table,
    quote_ident,
)

logger = logging.getLogger("bc_sync")

_BASE_DIR = Path(__file__).resolve().parent.parent
FAILED_RECORDS_DIR = _BASE_DIR / "failed_records"
QUARANTINE_DIR = _BASE_DIR / "quarantine"
FAILED_RECORDS_DIR.mkdir(parents=True, exist_ok=True)
QUARANTINE_DIR.mkdir(parents=True, exist_ok=True)

SYNC_STATE_TABLE = "etl_sync_state"

# Postgres types that must receive a JSON cast on insert: a plain text
# parameter is not implicitly coerced into jsonb.
_JSON_TYPES = {"json", "jsonb"}


def _execute_verbatim(conn, sql: str) -> None:
    """Run text that came out of Postgres (a view definition, a comment) as is.

    text() would read a ":name" inside it - a regex '(?:abc)' is enough - as a
    bind parameter. The driver's own cursor, called without parameters, touches
    neither ':' nor '%', and runs in the same transaction as `conn`.
    """
    with conn.connection.cursor() as cur:
        cur.execute(sql)


class SupabaseService:
    def __init__(self, sb_config: SupabaseConfig):
        self._config = sb_config
        self._schema = sb_config.schema
        # table_name -> set of primary-key columns for which an empty string
        # is a legitimate value (e.g. a blank Ship_To_Code meaning
        # "customer-level"). Populated per service by SyncService from the
        # optional pk_allow_empty list in web_services.json.
        self.pk_allow_empty: dict[str, set[str]] = {}
        # Tables whose whole-number columns stay whole, with the exact value
        # beside them (exact_decimals in web_services.json).
        self.exact_decimal_tables: set[str] = set()

        connect_args: dict[str, Any] = {}
        if sb_config.use_pooler or sb_config.is_transaction_pooler:
            # PgBouncer in transaction mode cannot hold server-side prepared
            # statements across transactions. psycopg 3 prepares a statement
            # automatically after a few executions, which would then fail.
            connect_args["prepare_threshold"] = None

        self._engine: Engine = create_engine(
            sb_config.sqlalchemy_url,
            pool_size=sb_config.pool_size,
            max_overflow=sb_config.max_overflow,
            pool_timeout=sb_config.pool_timeout,
            pool_recycle=sb_config.pool_recycle,
            pool_pre_ping=True,  # detects dropped connections before use
            connect_args=connect_args,
        )

        self._install_session_settings()
        self._known_columns: dict[str, set[str]] = {}
        self._json_columns: dict[str, set[str]] = {}
        self._ensure_schema_exists()
        self._ensure_sync_state_table()

    def _stores_raw_json(self, table_name: str) -> bool:
        """Whether `table_name` carries the _raw_json copy of the source record.

        Excluded tables skip it entirely: the column is not created, not
        referenced in the INSERT column list, and not populated. It duplicates
        data the typed columns already hold and dominates on-disk size once a
        table reaches millions of rows.
        """
        # "*" in SUPABASE_RAW_JSON_EXCLUDE_TABLES disables it everywhere
        # (2026-08-28: dropped on every bc_* table to reclaim disk).
        excl = self._config.raw_json_exclude_tables
        return "*" not in excl and table_name not in excl

    def database_size_bytes(self) -> int:
        with self._engine.connect() as conn:
            return int(conn.execute(text("SELECT pg_database_size(current_database())")).scalar())

    DISK_POLICY_PIPELINE = "bc_sync"

    def check_disk_headroom(self) -> str | None:
        """Returns a human-readable status line, or raises DiskGuardError when
        this pipeline must stop writing. Returns None when disabled.

        Prefers the shared policy in etl_disk_policy (see
        sql/05_etl_disk_policy.sql): this volume is shared with the GRN and
        marketplace pipelines, and the old rule - stop when TOTAL database size
        passes a threshold - halted whichever pipeline happened to run next
        rather than the one filling the disk. On 2026-09-02 that would have
        stopped this sync at 25% of its own usage because another pipeline held
        73%. Under the shared policy a pipeline stops when IT is over budget,
        or when the volume as a whole is full.

        Falls back to the env-var guard when the policy is absent - a fresh
        database has not run sql/ yet, since apply_sql.py runs AFTER the sync.
        """
        status = self._check_disk_policy()
        if status is not None:
            return status
        return self._check_disk_env()

    def _check_disk_policy(self) -> str | None:
        """Shared-policy guard. Returns None (not a status) when the policy
        objects do not exist yet, so the caller can fall back."""
        try:
            with self._engine.connect() as conn:
                row = conn.execute(
                    text("SELECT action, reason FROM public.etl_disk_check(:p)"),
                    {"p": self.DISK_POLICY_PIPELINE},
                ).fetchone()
        except (ProgrammingError, OperationalError):
            return None          # policy not installed - use the env-var guard
        if row is None:
            return None
        action, reason = row[0], row[1]
        if action == "stop":
            raise DiskGuardError(
                f"disk guard [{self.DISK_POLICY_PIPELINE}]: {reason} - refusing to write. "
                f"Raise the budget in etl_disk_policy, free space, or grow the volume, then re-run."
            )
        if action == "warn":
            logger.warning(f"disk guard [{self.DISK_POLICY_PIPELINE}]: {reason}")
        return f"disk guard [{self.DISK_POLICY_PIPELINE}]: {reason}"

    def _check_disk_env(self) -> str | None:
        """Original guard: total database size against SUPABASE_DISK_LIMIT_GB."""
        limit_gb = self._config.disk_limit_gb
        if not limit_gb:
            return None
        used = self.database_size_bytes()
        limit = limit_gb * 1024 ** 3
        pct = 100.0 * used / limit
        line = f"disk guard: db {used / 1024**3:.2f} GB of {limit_gb:g} GB ({pct:.0f}%), stop at {self._config.disk_stop_pct}%"
        if pct >= self._config.disk_stop_pct:
            raise DiskGuardError(line + " - refusing to write. Grow the disk or free space, then re-run.")
        return line

    # ---------- connectivity / setup ----------

    def _install_session_settings(self) -> None:
        """Pin every pooled connection to UTC (and optionally a statement
        timeout). Done per-connection rather than once, since the pool opens
        connections lazily and PgBouncer may hand back a fresh backend."""
        timeout_ms = self._config.statement_timeout_ms

        @event.listens_for(self._engine, "connect")
        def _set_session(dbapi_conn, _record):  # noqa: ANN001
            with dbapi_conn.cursor() as cur:
                cur.execute("SET TIME ZONE 'UTC'")
                if timeout_ms and timeout_ms > 0:
                    cur.execute(f"SET statement_timeout = {int(timeout_ms)}")

    def _ensure_schema_exists(self) -> None:
        if self._schema == "public":
            return
        with self._engine.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {quote_ident(self._schema)}"))
        logger.info(f"Ensured schema {self._schema} exists.")

    def _sync_state_table(self) -> str:
        return qualified_table(self._schema, SYNC_STATE_TABLE)

    def _ensure_sync_state_table(self) -> None:
        ddl = f"""
        CREATE TABLE IF NOT EXISTS {self._sync_state_table()} (
          service_name TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'never_run',
          last_sync_at TIMESTAMPTZ NULL,
          history_through DATE NULL,
          resume_url TEXT NULL,
          last_run_started_at TIMESTAMPTZ NULL,
          last_run_completed_at TIMESTAMPTZ NULL,
          records_processed BIGINT NOT NULL DEFAULT 0,
          records_failed BIGINT NOT NULL DEFAULT 0,
          last_error TEXT NULL,
          PRIMARY KEY (service_name)
        );
        """
        with self._engine.begin() as conn:
            conn.execute(text(ddl))

        # Migrate older state tables that predate the history_through column.
        existing = self._existing_columns(SYNC_STATE_TABLE)
        if "history_through" not in existing:
            logger.info("Adding history_through column to etl_sync_state (migration).")
            with self._engine.begin() as conn:
                conn.execute(
                    text(f"ALTER TABLE {self._sync_state_table()} ADD COLUMN IF NOT EXISTS history_through DATE NULL")
                )
            self._known_columns.pop(SYNC_STATE_TABLE, None)
            existing = self._existing_columns(SYNC_STATE_TABLE)
        if "open_refreshed_at" not in existing:
            logger.info("Adding open_refreshed_at column to etl_sync_state (migration).")
            with self._engine.begin() as conn:
                conn.execute(
                    text(f"ALTER TABLE {self._sync_state_table()} ADD COLUMN IF NOT EXISTS open_refreshed_at TIMESTAMPTZ NULL")
                )
            self._known_columns.pop(SYNC_STATE_TABLE, None)

        self._enable_rls(SYNC_STATE_TABLE)

    def _enable_rls(self, table_name: str) -> None:
        """Enable row level security on a table we own.

        On Supabase, anything in the `public` schema is reachable through
        PostgREST with the project's anon key. Enabling RLS with no policies
        attached denies all anon/authenticated access while leaving this
        sync (which connects as the database owner and therefore bypasses
        RLS) completely unaffected. Turn off with SUPABASE_ENABLE_RLS=false
        if you intend to expose these tables and manage policies yourself.
        """
        if not self._config.enable_rls:
            return
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    text(f"ALTER TABLE {qualified_table(self._schema, table_name)} ENABLE ROW LEVEL SECURITY")
                )
        except SQLAlchemyError as exc:
            # Not fatal: a non-owner role may lack permission to alter RLS.
            logger.warning(f"Could not enable RLS on {table_name}: {exc}")

    def test_connection(self) -> bool:
        try:
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except SQLAlchemyError as exc:
            logger.error(f"Supabase/Postgres connection test failed: {exc}")
            return False

    # ---------- introspection ----------

    def _existing_columns(self, table_name: str) -> set[str]:
        if table_name in self._known_columns:
            return self._known_columns[table_name]
        query = text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = :schema AND table_name = :tbl"
        )
        with self._engine.connect() as conn:
            rows = conn.execute(query, {"schema": self._schema, "tbl": table_name}).fetchall()
        cols = {r[0] for r in rows}
        self._known_columns[table_name] = cols
        return cols

    def _existing_column_types(self, table_name: str) -> dict[str, tuple[str, int | None]]:
        """Returns {column: (data_type, character_maximum_length)} for an
        existing table. Used to decide whether a legacy VARCHAR needs
        promoting to TEXT, and to find JSON/JSONB columns."""
        query = text(
            "SELECT column_name, data_type, character_maximum_length "
            "FROM information_schema.columns "
            "WHERE table_schema = :schema AND table_name = :tbl"
        )
        with self._engine.connect() as conn:
            rows = conn.execute(query, {"schema": self._schema, "tbl": table_name}).fetchall()
        return {r[0]: (str(r[1]).lower(), r[2]) for r in rows}

    def _jsonb_columns(self, table_name: str, refresh: bool = False) -> set[str]:
        """Columns that need an explicit ::jsonb cast when bound."""
        if refresh or table_name not in self._json_columns:
            types = self._existing_column_types(table_name)
            self._json_columns[table_name] = {
                col for col, (dtype, _) in types.items() if dtype in _JSON_TYPES
            }
        return self._json_columns[table_name]

    def actual_primary_key(self, table_name: str) -> str | None:
        """Returns the primary-key column(s) of an existing table as a
        comma-joined string, or None if the table doesn't exist / has no PK.
        Used to warn when the configured primary_key doesn't match the
        table's real key."""
        query = text(
            "SELECT kcu.column_name "
            "FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage kcu "
            "  ON tc.constraint_name = kcu.constraint_name "
            " AND tc.table_schema = kcu.table_schema "
            "WHERE tc.constraint_type = 'PRIMARY KEY' "
            "  AND tc.table_schema = :schema AND tc.table_name = :tbl "
            "ORDER BY kcu.ordinal_position"
        )
        with self._engine.connect() as conn:
            rows = conn.execute(query, {"schema": self._schema, "tbl": table_name}).fetchall()
        cols = [r[0] for r in rows]
        if not cols:
            return None
        return cols[0] if len(cols) == 1 else ",".join(cols)

    # ---------- dynamic schema management ----------

    def ensure_table(
        self, table_name: str, sample_rows: list[dict], primary_key: str, json_columns: set[str] | None = None
    ) -> dict[str, str]:
        """
        Ensures `table_name` exists with at least the columns present in
        sample_rows. Existing tables are only ever widened (new columns
        added, legacy VARCHARs promoted to TEXT) - never altered
        destructively.
        """
        if table_name in self.exact_decimal_tables:
            self._keep_exact_decimals(table_name, sample_rows)
        inferred = infer_schema(sample_rows, json_columns=json_columns)
        existing_cols = self._existing_columns(table_name)
        pk_cols = normalize_pk(primary_key)

        if not existing_cols:
            store_raw = self._stores_raw_json(table_name)
            ddl = build_create_table_sql(
                self._schema, table_name, inferred, primary_key, store_raw_json=store_raw
            )
            logger.info(f"Creating table {self._schema}.{table_name}...")
            with self._engine.begin() as conn:
                conn.execute(text(ddl))
            bookkeeping = {SYNCED_AT_COL} | ({RAW_JSON_COL} if store_raw else set())
            self._known_columns[table_name] = set(inferred.keys()) | set(pk_cols) | bookkeeping
            self._json_columns.pop(table_name, None)
            self._enable_rls(table_name)
            return inferred

        # 1) Additive: add columns we haven't seen before.
        new_cols = {c: t for c, t in inferred.items() if c not in existing_cols}
        if new_cols:
            logger.info(f"Schema drift on {table_name}: adding {list(new_cols.keys())}")
            with self._engine.begin() as conn:
                for col, col_type in new_cols.items():
                    conn.execute(
                        text(
                            f"ALTER TABLE {qualified_table(self._schema, table_name)} "
                            f"ADD COLUMN IF NOT EXISTS {quote_ident(col)} {col_type}"
                        )
                    )
            self._known_columns[table_name] = existing_cols | set(new_cols.keys())
            self._json_columns.pop(table_name, None)

        # 2) Promote: legacy VARCHAR(n) columns (typically inherited from a
        #    table migrated over from MySQL) become TEXT so no value can be
        #    rejected for length. Never narrows. PK and bookkeeping columns
        #    are left untouched.
        self._promote_varchars_to_text(table_name, inferred, pk_cols)
        return inferred

    def _keep_exact_decimals(self, table_name: str, rows: list[dict]) -> None:
        """Split decimals bound for a BIGINT column: whole number there, exact value in <column>_Exact.

        For a table whose columns cannot be widened because materialized
        views read them: one decimal quantity failed the whole load on
        2026-12-23. Changes `rows` in place, before the schema check and the
        upsert, so neither sees a fraction for a BIGINT column. Rounds half
        away from zero, as Postgres does on assignment.

        <column>_Exact is added the first time that column carries a decimal,
        and from then on is written for every row, so a corrected quantity
        never leaves an old decimal behind. NULL means the row has not been
        read since: read it as coalesce(<column>_Exact, <column>).
        """
        types = self._existing_column_types(table_name)
        whole = {c for c, (dtype, _) in types.items() if dtype in ("bigint", "integer", "smallint")}
        decimal_cols = {c for row in rows for c, v in row.items()
                        if c in whole and isinstance(v, float) and not v.is_integer()}
        exact = {c: normalize_column_name(f"{c}_Exact") for c in whole}
        new = sorted(c for c in decimal_cols if exact[c] not in types)
        if new:
            logger.info(f"{table_name}: first decimal in {new}; adding a column for the exact value of each.")
            with self._engine.begin() as conn:
                for c in new:
                    conn.execute(text(f"ALTER TABLE {qualified_table(self._schema, table_name)} "
                                      f"ADD COLUMN IF NOT EXISTS {quote_ident(exact[c])} NUMERIC"))
            self._known_columns.pop(table_name, None)
        paired = {c: x for c, x in exact.items() if x in types or c in decimal_cols}
        for row in rows:
            for c in whole & row.keys():
                v = row[c]
                if isinstance(v, float):
                    v = Decimal(str(v))
                    row[c] = int(v.quantize(Decimal(1), rounding=ROUND_HALF_UP))
                if c in paired:
                    row[paired[c]] = v

    def _promote_varchars_to_text(self, table_name: str, inferred: dict[str, str], pk_cols: list[str]) -> None:
        protected = set(pk_cols) | {SYNCED_AT_COL, RAW_JSON_COL}
        current_types = self._existing_column_types(table_name)
        promotions: list[str] = []

        # (col, target type). Besides VARCHAR->TEXT this also widens
        # BIGINT->NUMERIC: BC decimals (Quantity, amounts) arrive as JSON
        # ints whenever the sampled page happens to hold whole numbers, so
        # the column is created BIGINT and Postgres would then silently
        # ROUND every later fractional value on assignment. ensure_table
        # runs per page before the upsert, so widening here is lossless.
        for col, inferred_type in inferred.items():
            if col in protected or col not in current_types:
                continue
            cur_data_type, _cur_len = current_types[col]
            want = inferred_type.strip().upper()
            if cur_data_type in ("character varying", "character") and want == "TEXT":
                promotions.append((col, "TEXT"))
            elif cur_data_type in ("bigint", "integer", "smallint") and want.startswith("NUMERIC"):
                promotions.append((col, "NUMERIC"))

        if promotions:
            logger.info(f"Widening column(s) on {table_name}: "
                        + ", ".join(f"{c}->{t}" for c, t in promotions))
            with self._engine.begin() as conn:
                # Postgres refuses ALTER COLUMN ... TYPE on a column any view
                # selects, so a reporting view built on a bc_* table would
                # otherwise block ingestion outright - not just the widening.
                # The whole page fails, every row counts as failed, and nothing
                # in the log says "a view is in the way". Drop the dependents,
                # widen, put them back; all inside this one transaction, so a
                # failure anywhere leaves both the type and the views untouched.
                views = self._dependent_views(conn, table_name)
                matviews = [v["name"] for v in views if v["relkind"] != "v"]
                if matviews:
                    # Recreating a matview from its definition leaves it empty
                    # until somebody refreshes it, and whoever reads it would
                    # see zeroes rather than an error. Refuse instead.
                    raise RuntimeError(
                        f"cannot widen {table_name}: materialized view(s) "
                        f"{', '.join(matviews)} depend on it. Drop or detach "
                        f"them, then re-run the sync."
                    )
                if views:
                    logger.info(f"Dropping {len(views)} dependent view(s) to widen "
                                f"{table_name}: {', '.join(v['name'] for v in views)}")
                    for v in views:
                        conn.execute(text(f"DROP VIEW IF EXISTS {v['name']} CASCADE"))
                for col, target in promotions:
                    conn.execute(
                        text(
                            f"ALTER TABLE {qualified_table(self._schema, table_name)} "
                            f"ALTER COLUMN {quote_ident(col)} TYPE {target}"
                        )
                    )
                # Recreate innermost-first: _dependent_views returns them
                # outermost-first so dropping cascades cleanly.
                for v in reversed(views):
                    self._recreate_view(conn, v)
                if views:
                    logger.info(f"Recreated {len(views)} view(s) on {table_name}.")
            self._json_columns.pop(table_name, None)

    def _dependent_views(self, conn, table_name: str) -> list[dict]:
        """Everything needed to put a dependent view back, outermost first.

        Walks pg_depend -> pg_rewrite transitively so a view built on a view is
        included too. The definitions come from pg_get_viewdef, which is what
        Postgres itself would emit, so recreating is faithful.

        Definition alone is NOT enough. DROP + CREATE gives the new view fresh
        default privileges, so a view somebody granted to a reporting role -
        every warehouse.* view Birbal reads is one - would come back readable
        by nobody, and a security_invoker view would come back running as its
        owner. Carry owner, storage options, comment and grants across too.
        Column-level grants are not carried (nothing here uses them).
        """
        sql = text("""
            WITH RECURSIVE dependents AS (
                SELECT DISTINCT r.ev_class AS oid, 1 AS depth
                FROM pg_depend d
                JOIN pg_rewrite r ON r.oid = d.objid
                WHERE d.refobjid = CAST(:tbl AS regclass)
                  AND d.classid = CAST('pg_rewrite' AS regclass)
                  AND r.ev_class <> CAST(:tbl AS regclass)
                UNION
                SELECT DISTINCT r.ev_class, dp.depth + 1
                FROM dependents dp
                JOIN pg_depend d ON d.refobjid = dp.oid
                JOIN pg_rewrite r ON r.oid = d.objid
                WHERE d.classid = CAST('pg_rewrite' AS regclass)
                  AND r.ev_class <> dp.oid
            )
            SELECT c.oid::regclass::text                       AS name,
                   pg_get_viewdef(c.oid, true)                 AS definition,
                   c.relkind::text                             AS relkind,
                   pg_get_userbyid(c.relowner)                 AS owner,
                   COALESCE(array_to_string(c.reloptions, ', '), '') AS reloptions,
                   obj_description(c.oid, 'pg_class')          AS comment,
                   (SELECT array_agg(format('GRANT %s ON %s TO %s%s',
                                            a.privilege_type,
                                            c.oid::regclass::text,
                                            CASE WHEN a.grantee = 0 THEN 'PUBLIC'
                                                 ELSE quote_ident(pg_get_userbyid(a.grantee)) END,
                                            CASE WHEN a.is_grantable
                                                 THEN ' WITH GRANT OPTION' ELSE '' END))
                      FROM aclexplode(c.relacl) a
                     WHERE a.grantee <> c.relowner)            AS grants,
                   MAX(dp.depth)                               AS depth
            FROM dependents dp
            JOIN pg_class c ON c.oid = dp.oid
            WHERE c.relkind IN ('v', 'm')
            GROUP BY c.oid, c.relkind, c.relowner, c.reloptions, c.relacl
            ORDER BY depth DESC
        """)
        qualified = f"{self._schema}.{table_name}"
        return [dict(r._mapping) for r in conn.execute(sql, {"tbl": qualified}).fetchall()]

    @staticmethod
    def _recreate_view(conn, view: dict) -> None:
        """Rebuild one view captured by _dependent_views, privileges and all.

        The ACL is restored EXACTLY, which means revoking before granting.
        Supabase ships `ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON
        TABLES TO anon, authenticated`, so a view recreated in public is handed
        to the two roles every browser holds a key for. On a view that was
        deliberately kept off PostgREST - the sales register - that would be a
        silent grant of the whole thing until the next apply_sql.py run.
        """
        opts = f" WITH ({view['reloptions']})" if view["reloptions"] else ""
        _execute_verbatim(conn, f"CREATE VIEW {view['name']}{opts} AS {view['definition']}")
        conn.execute(text(f"ALTER VIEW {view['name']} OWNER TO {quote_ident(view['owner'])}"))
        if view["comment"] is not None:
            # COMMENT is a utility statement: Postgres takes no bind parameters in
            # it ('syntax error at or near "$1"', which failed purchaseDocumentLines
            # on 2026-12-17), so have Postgres quote the literal and inline it.
            literal = conn.execute(
                text("SELECT quote_literal(CAST(:c AS text))"), {"c": view["comment"]}
            ).scalar_one()
            _execute_verbatim(conn, f"COMMENT ON VIEW {view['name']} IS {literal}")
        fresh = conn.execute(
            text(
                "SELECT DISTINCT CASE WHEN a.grantee = 0 THEN 'PUBLIC' "
                "       ELSE quote_ident(pg_get_userbyid(a.grantee)) END "
                "FROM pg_class c, aclexplode(c.relacl) a "
                "WHERE c.oid = CAST(:n AS regclass) AND a.grantee <> c.relowner"
            ),
            {"n": view["name"]},
        ).scalars().all()
        for grantee in fresh:
            conn.execute(text(f"REVOKE ALL ON {view['name']} FROM {grantee}"))
        for stmt in view["grants"] or []:
            conn.execute(text(stmt))

    def max_by_series(self, table_name: str, column: str, separator: str = "-") -> dict[str, str]:
        """{series_prefix: highest value seen} for `column`, where the prefix
        is everything before the first `separator` (e.g. 26CNMUM-21208 ->
        26CNMUM). Drives the series_key strategy's per-series watermark.

        Relies on the numeric part being zero-padded to a constant width
        within a series, which is how BC no.-series work - otherwise a
        lexicographic max would not be the numeric max.
        Returns {} when the table does not exist yet.
        """
        col = normalize_column_name(column)
        if not self._existing_columns(table_name):
            return {}
        sql = text(
            f"SELECT split_part({quote_ident(col)}, :sep, 1) AS series, "
            f"MAX({quote_ident(col)}) AS high "
            f"FROM {qualified_table(self._schema, table_name)} "
            f"WHERE {quote_ident(col)} IS NOT NULL AND {quote_ident(col)} <> '' "
            f"GROUP BY 1"
        )
        with self._engine.connect() as conn:
            return {r[0]: r[1] for r in conn.execute(sql, {"sep": separator}).fetchall() if r[0]}

    def distinct_series(
        self,
        table_name: str,
        column: str,
        separator: str = "-",
        date_column: str | None = None,
        min_date: str | None = None,
    ) -> set[str]:
        """Series prefixes present in `table_name`.`column`. Used to spot a
        series that exists on the parent document table but has no lines
        stored yet - BC rejects a "not (...)" filter, so a brand-new series
        cannot be discovered from the API side.

        With `date_column`/`min_date`, only series that have at least one
        parent document on/after that date are returned. BC's no.-series are
        financial-year scoped (26MUM- = FY25/26, 27MUM- = FY26/27), so this
        is how a lines table is limited to one year: the whole point is to
        never request the older series at all, because the lines pages carry
        no date field to filter on.
        """
        if not (date_column and min_date):
            return set(self.max_by_series(table_name, column, separator).keys())

        col = normalize_column_name(column)
        dcol = normalize_column_name(date_column)
        existing = self._existing_columns(table_name)
        if not existing:
            return set()
        if dcol not in existing:
            raise ValueError(
                f"series_source date_column {date_column!r} (column {dcol!r}) "
                f"not found on {table_name}"
            )
        sql = text(
            f"SELECT DISTINCT split_part({quote_ident(col)}, :sep, 1) AS series "
            f"FROM {qualified_table(self._schema, table_name)} "
            f"WHERE {quote_ident(col)} IS NOT NULL AND {quote_ident(col)} <> '' "
            f"  AND {quote_ident(dcol)} >= CAST(:min_date AS DATE)"
        )
        with self._engine.connect() as conn:
            rows = conn.execute(sql, {"sep": separator, "min_date": min_date}).fetchall()
        return {r[0] for r in rows if r[0]}

    def keys_missing_rows(
        self,
        parent_table: str,
        parent_column: str,
        child_table: str,
        child_column: str,
        date_column: str | None = None,
        min_date: str | None = None,
        limit: int = 200,
    ) -> list[str]:
        """Parent keys with no row at all in the child table, highest first.

        series_key fetches "everything above the highest number stored", which
        is complete only while BC issues numbers in posting order. It does not
        always: 27CNAHD-00730, 27CNHYD-01201 and 27CNMUM-07699 were created in
        June 2026 and posted on 2026-09-04 with numbers BELOW their series'
        stored maximum, so the lines sync skipped them - and would have skipped
        them for good. 141 lines the sales register, and so Birbal, never had.

        The parent document table syncs by DATE, so it does see those
        documents. Anything sitting in it with no lines is a gap worth going
        back for.

        `date_column`/`min_date` must be the same scope the caller's main loop
        uses. Without them the answer is the whole backlog rather than the
        gaps: the invoice-lines service is limited to FY 2026-27, and 78,966
        pre-April parents would otherwise each look like a missing document.

        Returns at most `limit` keys so a misconfiguration cannot turn one run
        into tens of thousands of API calls.
        """
        pcol = normalize_column_name(parent_column)
        ccol = normalize_column_name(child_column)
        if not self._existing_columns(parent_table) or not self._existing_columns(child_table):
            return []

        where_date = ""
        params: dict[str, Any] = {"lim": limit}
        if date_column and min_date:
            dcol = normalize_column_name(date_column)
            where_date = f"  AND p.{quote_ident(dcol)} >= CAST(:min_date AS DATE)\n"
            params["min_date"] = min_date

        sql = text(
            f"SELECT p.{quote_ident(pcol)} AS k\n"
            f"FROM {qualified_table(self._schema, parent_table)} p\n"
            f"WHERE p.{quote_ident(pcol)} IS NOT NULL AND p.{quote_ident(pcol)} <> ''\n"
            f"{where_date}"
            f"  AND NOT EXISTS (SELECT 1 FROM {qualified_table(self._schema, child_table)} c\n"
            f"                   WHERE c.{quote_ident(ccol)} = p.{quote_ident(pcol)})\n"
            f"ORDER BY p.{quote_ident(pcol)} DESC\n"
            f"LIMIT :lim"
        )
        with self._engine.connect() as conn:
            return [r[0] for r in conn.execute(sql, params).fetchall()]

    def keys_where_true(self, table_name: str, flag_column: str, key_column: str) -> set[str]:
        """Every key whose boolean flag_column is true, as text.

        Used by the open-entry refresh: the entries this copy still holds open
        are the only ones that can be stale, so they are the set to check
        against what BC says is open today.
        """
        fcol = normalize_column_name(flag_column)
        kcol = normalize_column_name(key_column)
        if fcol not in self._existing_columns(table_name):
            return set()
        sql = text(
            f"SELECT {quote_ident(kcol)}::text FROM {qualified_table(self._schema, table_name)} "
            f"WHERE {quote_ident(fcol)} IS TRUE"
        )
        with self._engine.connect() as conn:
            return {r[0] for r in conn.execute(sql).fetchall()}

    def keys_without_parent(self, child_table: str, child_column: str, parent_table: str, parent_key: str,
                            min_key: str, limit: int) -> list[str]:
        """Documents present in child_table with no row in parent_table, newest number first.

        min_key bounds it to the numbers the parent table is meant to hold:
        the lines go back further than the headers, on purpose.
        """
        ccol, pcol = normalize_column_name(child_column), normalize_column_name(parent_key)
        if ccol not in self._existing_columns(child_table) or pcol not in self._existing_columns(parent_table):
            return []
        c, p = quote_ident(ccol), quote_ident(pcol)
        sql = text(
            f"SELECT d FROM (SELECT DISTINCT {c} AS d FROM {qualified_table(self._schema, child_table)} "
            f"WHERE {c} >= :min_key) x "
            f"WHERE NOT EXISTS (SELECT 1 FROM {qualified_table(self._schema, parent_table)} h WHERE h.{p} = x.d) "
            f"ORDER BY d DESC LIMIT :lim"
        )
        with self._engine.connect() as conn:
            return [r[0] for r in conn.execute(sql, {"min_key": min_key, "lim": limit}).fetchall()]

    def unfinished_keys(self, table: str, key: str, date_field: str, before: date,
                        done_table: str, done_column: str, limit: int) -> list[str]:
        """Documents dated before `before` that done_table does not mention, newest first."""
        kcol, dcol, xcol = (normalize_column_name(c) for c in (key, date_field, done_column))
        if not {kcol, dcol} <= self._existing_columns(table) or xcol not in self._existing_columns(done_table):
            return []
        k, d, x = quote_ident(kcol), quote_ident(dcol), quote_ident(xcol)
        # The finished set is built once: done_column has no index, so asking per document takes minutes.
        sql = text(
            f"WITH done AS MATERIALIZED (SELECT DISTINCT {x} AS k FROM {qualified_table(self._schema, done_table)} "
            f"WHERE {x} <> '') "
            f"SELECT t.{k} FROM {qualified_table(self._schema, table)} t LEFT JOIN done ON done.k = t.{k} "
            f"WHERE done.k IS NULL AND t.{d} < :before ORDER BY t.{d} DESC, t.{k} DESC LIMIT :lim"
        )
        with self._engine.connect() as conn:
            return [r[0] for r in conn.execute(sql, {"before": before, "lim": limit}).fetchall()]

    def mark_rows(self, table: str, key: str, keys: list[str], column: str, value: str) -> int:
        """Set `column` to `value` on these rows, touching only the ones that do not say so yet."""
        k, c = quote_ident(normalize_column_name(key)), quote_ident(normalize_column_name(column))
        sql = text(f"UPDATE {qualified_table(self._schema, table)} SET {c} = :value, {quote_ident(SYNCED_AT_COL)} = now() "
                   f"WHERE {k} = ANY(:keys) AND {c} IS DISTINCT FROM :value")
        with self._engine.begin() as conn:
            return conn.execute(sql, {"value": value, "keys": list(keys)}).rowcount or 0

    def delete_rows_not_in(self, table_name: str, primary_key, keys: set[tuple]) -> int:
        """Delete every row whose key is NOT in `keys` (each key a tuple of text values, in
        primary_key order). For full-refresh services whose source deletes rows: a draft
        purchase invoice disappears from BC's Purchase Header when it is posted, and an
        upsert-only copy would keep it for ever. Refuses when `keys` is empty or covers
        less than half of the rows held (a short pull must never empty the table).
        Returns the number of rows deleted."""
        pk = [primary_key] if isinstance(primary_key, str) else list(primary_key)
        cols = [normalize_column_name(c) for c in pk]
        tbl = qualified_table(self._schema, table_name)
        if not keys or not set(cols) <= self._existing_columns(table_name):
            return 0
        with self._engine.begin() as conn:
            held = conn.execute(text(f"SELECT count(*) FROM {tbl}")).scalar() or 0
            if len(keys) < 0.5 * held:
                logger.warning(f"[{table_name}] Prune skipped: the pull returned {len(keys)} keys "
                               f"against {held} rows held.")
                return 0
            conn.execute(text("CREATE TEMP TABLE _bc_keep ("
                              + ", ".join(f"k{i} text" for i in range(len(cols))) + ") ON COMMIT DROP"))
            conn.execute(text("INSERT INTO _bc_keep VALUES ("
                              + ", ".join(f":k{i}" for i in range(len(cols))) + ")"),
                         [{f"k{i}": v for i, v in enumerate(k)} for k in keys])
            cond = " AND ".join(f"t.{quote_ident(c)}::text = k.k{i}" for i, c in enumerate(cols))
            res = conn.execute(text(f"DELETE FROM {tbl} t WHERE NOT EXISTS "
                                    f"(SELECT 1 FROM _bc_keep k WHERE {cond})"))
            return res.rowcount or 0

    # ---------- upserts ----------

    def upsert_rows(
        self,
        table_name: str,
        rows: list[dict],
        primary_key: str,
        raw_records: list[dict] | None = None,
        batch_size: int = 500,
        quarantine_invalid: bool = True,
    ) -> tuple[int, int]:
        """
        Validates and upserts rows. Rows with a null/empty primary key cannot
        be upserted reliably and are dropped. Remaining rows go through
        INSERT ... ON CONFLICT (pk) DO UPDATE in batches. Returns
        (succeeded_count, failed_count).

        quarantine_invalid=True (default) writes those dropped rows to
        quarantine/ and counts them as failures, which is right when a
        missing key is a surprise. Set it False for a page where keyless
        rows are simply not wanted - e.g. credit-memo lines carrying no
        product - so they are dropped quietly instead of filling
        quarantine/ and forcing the run to partial_failure every time.
        Dropped rows are still derivable: len(rows) - succeeded - failed.
        """
        if not rows:
            return 0, 0

        pk_cols = normalize_pk(primary_key)
        raw_records = raw_records if raw_records is not None else [None] * len(rows)

        allow_empty = self.pk_allow_empty.get(table_name, set())

        def _missing_key(row: dict) -> bool:
            for c in pk_cols:
                v = row.get(c)
                if v is None:
                    return True
                if isinstance(v, str) and not v.strip() and c not in allow_empty:
                    return True
            return False

        valid_rows: list[dict] = []
        valid_raw: list[Any] = []
        invalid_rows: list[dict] = []
        for row, raw in zip(rows, raw_records):
            if _missing_key(row):
                invalid_rows.append(row)
            else:
                valid_rows.append(row)
                valid_raw.append(raw)

        failed = 0
        if invalid_rows and quarantine_invalid:
            self._save_quarantine(table_name, invalid_rows, f"null/empty primary key {pk_cols}")
            failed += len(invalid_rows)
            logger.warning(
                f"{len(invalid_rows)} row(s) for {table_name} had a null/empty "
                f"primary key and were quarantined."
            )
        elif invalid_rows:
            logger.info(
                f"{len(invalid_rows)} row(s) for {table_name} had no {pk_cols} value "
                f"and were dropped (expected for this service; not quarantined)."
            )

        if not valid_rows:
            return 0, failed

        store_raw = self._stores_raw_json(table_name)
        all_cols = sorted(
            {c for row in valid_rows for c in row.keys()}
            | set(pk_cols)
            | ({RAW_JSON_COL} if store_raw else set())
        )
        json_cols = self._jsonb_columns(table_name)
        succeeded = 0
        for start in range(0, len(valid_rows), batch_size):
            batch = valid_rows[start:start + batch_size]
            raw_batch = valid_raw[start:start + batch_size]
            try:
                self._upsert_batch(table_name, batch, raw_batch, all_cols, pk_cols, json_cols)
                succeeded += len(batch)
            except SQLAlchemyError as exc:
                logger.error(f"Batch upsert failed for {table_name} rows {start}-{start+len(batch)}: {exc}")
                self._save_failed_batch(table_name, batch, str(exc))
                failed += len(batch)

        return succeeded, failed

    def _upsert_batch(
        self,
        table_name: str,
        batch: list[dict],
        raw_batch: list[Any],
        all_cols: list[str],
        pk_cols: list[str],
        json_cols: set[str],
    ) -> None:
        pk_set = set(pk_cols)
        prepared = []
        for i, row in enumerate(batch):
            full_row = {col: row.get(col) for col in all_cols}
            if RAW_JSON_COL in all_cols and i < len(raw_batch) and raw_batch[i] is not None:
                full_row[RAW_JSON_COL] = json.dumps(raw_batch[i], default=str)
            # PK columns are TEXT; Postgres will not implicitly cast an int
            # parameter into a text column the way MySQL did, so coerce here.
            for c in pk_cols:
                v = full_row.get(c)
                if v is not None and not isinstance(v, str):
                    full_row[c] = str(v)
            # An empty string is not valid JSON - normalize to NULL so the
            # ::jsonb cast cannot blow up the batch.
            for c in json_cols:
                if c in full_row and isinstance(full_row[c], str) and not full_row[c].strip():
                    full_row[c] = None
            prepared.append(full_row)

        col_list = ", ".join(quote_ident(c) for c in all_cols)
        update_cols = [c for c in all_cols if c not in pk_set]
        update_clause = ", ".join(f"{quote_ident(c)} = EXCLUDED.{quote_ident(c)}" for c in update_cols)
        # Postgres has no ON UPDATE CURRENT_TIMESTAMP, so refresh the
        # bookkeeping timestamp explicitly on every update.
        update_clause = (
            f"{update_clause}, {quote_ident(SYNCED_AT_COL)} = now()"
            if update_clause
            else f"{quote_ident(SYNCED_AT_COL)} = now()"
        )
        conflict_target = ", ".join(quote_ident(c) for c in pk_cols)

        # Skip updates that would change nothing. A full_refresh service
        # re-sends its whole table every run (Customer_Item_Reference_Excel is
        # 140k rows every 2 hours, and the page exposes no timestamp to sync
        # incrementally on), and a date service re-sends its lookback window;
        # without this, each pass rewrites every row and leaves that many dead
        # tuples for autovacuum. Comparing the payload columns as a row
        # constructor makes an unchanged row a no-op at zero write cost.
        #
        # _synced_at is deliberately NOT in the comparison - it changes every
        # run by construction, so including it would defeat the whole thing.
        # The consequence is that _synced_at now means "when this row last
        # CHANGED", not "when we last looked at it".
        compare_cols = [c for c in update_cols if c != SYNCED_AT_COL]
        if compare_cols:
            tbl = qualified_table(self._schema, table_name)
            lhs = ", ".join(f"{tbl}.{quote_ident(c)}" for c in compare_cols)
            rhs = ", ".join(f"EXCLUDED.{quote_ident(c)}" for c in compare_cols)
            skip_unchanged = f" WHERE ({lhs}) IS DISTINCT FROM ({rhs})"
        else:
            skip_unchanged = ""

        # ONE multi-row INSERT per batch instead of executemany (one round
        # trip per row through the transaction pooler, which made wide line
        # tables crawl at ~50 rows/s). Positional %s placeholders go straight
        # to the psycopg driver via exec_driver_sql, so no bind-name parsing
        # of tens of thousands of parameters. Postgres caps a statement at
        # 65535 parameters, so slice the batch to stay under it.
        row_tpl = "(" + ", ".join(
            ("CAST(%s AS JSONB)" if c in json_cols else "%s") for c in all_cols
        ) + ")"
        max_rows = max(1, 60000 // max(1, len(all_cols)))
        with self._engine.begin() as conn:
            # Keep these statements out of pg_stat_statements. Each distinct
            # row count is a new entry with up to ~490 KB of text; by Dec 2026
            # they were most of a 350 MB history that Supabase's own exporter
            # re-reads constantly, spilling it to temp files every time.
            # LOCAL: this transaction only. Savepoint: if the role may not set
            # it, the upsert still goes ahead.
            try:
                with conn.begin_nested():
                    conn.exec_driver_sql("SET LOCAL pg_stat_statements.track = 'none'")
            except Exception as exc:
                logger.debug(f"pg_stat_statements.track not set: {exc}")
            for start in range(0, len(prepared), max_rows):
                chunk = prepared[start:start + max_rows]
                params = tuple(r[c] for r in chunk for c in all_cols)
                sql = (
                    f"INSERT INTO {qualified_table(self._schema, table_name)} ({col_list}) "
                    f"VALUES {', '.join([row_tpl] * len(chunk))} "
                    f"ON CONFLICT ({conflict_target}) DO UPDATE SET {update_clause}"
                    f"{skip_unchanged}"
                )
                conn.exec_driver_sql(sql, params)

    def _save_failed_batch(self, table_name: str, batch: list[dict], error: str) -> None:
        path = FAILED_RECORDS_DIR / f"{table_name}_{int(time.time()*1000)}.json"
        path.write_text(
            json.dumps({"error": error, "records": batch}, indent=2, default=str),
            encoding="utf-8",
        )
        logger.warning(f"Wrote {len(batch)} failed record(s) to {path}")

    def _save_quarantine(self, table_name: str, rows: list[dict], reason: str) -> None:
        path = QUARANTINE_DIR / f"{table_name}_{int(time.time()*1000)}.json"
        path.write_text(
            json.dumps({"reason": reason, "records": rows}, indent=2, default=str),
            encoding="utf-8",
        )
        logger.warning(f"Quarantined {len(rows)} row(s) for {table_name} ({reason}) -> {path}")

    # ---------- sync state ----------

    def get_sync_state(self, service_name: str) -> dict[str, Any] | None:
        query = text(f"SELECT * FROM {self._sync_state_table()} WHERE service_name = :name")
        with self._engine.connect() as conn:
            row = conn.execute(query, {"name": service_name}).mappings().fetchone()
        return dict(row) if row else None

    def mark_run_started(self, service_name: str) -> None:
        sql = text(
            f"INSERT INTO {self._sync_state_table()} (service_name, status, last_run_started_at) "
            f"VALUES (:name, 'in_progress', now()) "
            f"ON CONFLICT (service_name) DO UPDATE SET "
            f"status = 'in_progress', last_run_started_at = now()"
        )
        with self._engine.begin() as conn:
            conn.execute(sql, {"name": service_name})

    def save_resume_point(self, service_name: str, resume_url: str | None, processed_so_far: int) -> None:
        sql = text(
            f"UPDATE {self._sync_state_table()} SET resume_url = :url, records_processed = :count "
            f"WHERE service_name = :name"
        )
        with self._engine.begin() as conn:
            conn.execute(sql, {"url": resume_url, "count": processed_so_far, "name": service_name})

    def save_history_progress(self, service_name: str, through: date) -> None:
        """Record how far the chunked backfill has completed (a window upper
        bound), so an interrupted backfill resumes at the next window."""
        sql = text(
            f"UPDATE {self._sync_state_table()} SET history_through = :through WHERE service_name = :name"
        )
        with self._engine.begin() as conn:
            conn.execute(sql, {"through": through, "name": service_name})

    def set_incremental_watermark(self, service_name: str, watermark: datetime) -> None:
        """Set the incremental watermark (the value the next incremental run
        filters incremental_field against). The session time zone is UTC, so
        a naive UTC datetime is stored as the correct instant."""
        sql = text(
            f"UPDATE {self._sync_state_table()} SET last_sync_at = :ts WHERE service_name = :name"
        )
        with self._engine.begin() as conn:
            conn.execute(sql, {"ts": watermark, "name": service_name})

    def set_open_refreshed(self, service_name: str, ts: datetime) -> None:
        sql = text(
            f"UPDATE {self._sync_state_table()} SET open_refreshed_at = :ts WHERE service_name = :name"
        )
        with self._engine.begin() as conn:
            conn.execute(sql, {"ts": ts, "name": service_name})

    def mark_run_completed(
        self,
        service_name: str,
        status: str,
        records_processed: int,
        records_failed: int,
        error: str | None = None,
    ) -> None:
        # Clear the resume pointer only when pagination ran to completion.
        # success / partial_failure both mean every page was fetched
        # (partial_failure just means some upserts failed within those
        # pages). On "failed", a page fetch blew up mid-run, so we KEEP
        # resume_url so the next invocation resumes from that exact page.
        clear_resume_url = status in ("success", "partial_failure")
        sql = text(
            f"UPDATE {self._sync_state_table()} SET "
            f"status = :status, "
            f"last_run_completed_at = now(), "
            f"records_processed = :processed, "
            f"records_failed = :failed, "
            f"last_error = :error"
            + (", resume_url = NULL" if clear_resume_url else "")
            + " WHERE service_name = :name"
        )
        with self._engine.begin() as conn:
            conn.execute(
                sql,
                {
                    "status": status,
                    "processed": records_processed,
                    "failed": records_failed,
                    "error": error,
                    "name": service_name,
                },
            )

    def dispose(self) -> None:
        self._engine.dispose()
