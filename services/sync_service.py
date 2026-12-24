"""
services/sync_service.py

Orchestrates the end-to-end sync for one or more Business Central web
services.

Two phases, chosen per service from its sync state:

1. BACKFILL (historical): used on --mode full, or automatically on the
   first ever run. The [sync_start_date, today] range is sliced into
   windows (monthly by default) along the service's `history_field`
   (a populated business date such as Posting_Date / Document_Date), and
   each window is paged to exhaustion. After each window completes,
   `history_through` advances, so an interrupted backfill resumes at the
   next window instead of re-pulling everything. When the final window
   finishes, an incremental watermark is established (set to "now"),
   handing the service over to incremental mode.

2. INCREMENTAL: once a watermark exists, pulls only records at/after
   (watermark - lookback) on the service's `incremental_field`. For tables
   that expose a row-creation timestamp (e.g. GL's SystemCreatedAt) this
   reliably catches newly-created back-dated entries; for date-only tables
   the lookback buffer re-scans a trailing window to catch late postings.

The watermark is always set from wall-clock "now" (clamped, never a value
read out of the data) so a corrupt future-dated row — e.g. a Posting_Date
of 2031 — can never poison it and freeze the sync.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta, timezone

from config import BCConfig, SupabaseConfig, load_web_services
from models.sync_state import SyncState
from services.auth_service import BCAuthService
from services.bc_api_service import BCApiService
from services.supabase_service import SupabaseService
from utils.date_chunker import build_incremental_filter, build_range_filter, iter_windows
from utils.logger import SyncStats
from utils.retry_helper import NonRetryableError
from utils.schema_helper import normalize_column_name, normalize_pk, prepare_row

logger = logging.getLogger("bc_sync")

# Defaults applied when a service entry doesn't specify them.
DEFAULT_HISTORY_FIELD = "Posting_Date"
DEFAULT_INCREMENTAL_FIELD = "Posting_Date"
DEFAULT_CHUNK = "monthly"
DEFAULT_SYNC_START = "2024-01-01"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


# How many watermark-skipped documents one run will go back for. Steady state
# is nought to a handful; the cap only matters if a service is misconfigured,
# where it turns "tens of thousands of API calls" into a visible log line.
GAP_SWEEP_LIMIT = 200


# Open-entry refresh (refresh_open_field): how often, how many keys per OR
# filter (keeps the URL near 2 KB), and how many closed-elsewhere keys one run
# re-reads.
DEFAULT_OPEN_REFRESH_HOURS = 12
OPEN_REFRESH_BATCH = 80
OPEN_REFRESH_KEY_LIMIT = 8000

# Missing parents (missing_parents): how many one run asks BC for, newest first.
MISSING_PARENT_LIMIT = 1000

# Unfinished documents (recheck_unfinished): how many one run re-reads, newest first.
RECHECK_LIMIT = 4000
# A re-read that comes back with less than this share of what it asked for marks nothing as deleted: a broken
# filter or a lost permission looks exactly like thousands of deletions. In Dec 2026 five in six came back.
DELETED_MIN_RETURNED = 0.5


def _odata_str(value: str) -> str:
    """Single-quoted OData string literal; an embedded quote is doubled."""
    return "'" + str(value).replace("'", "''") + "'"


def _odata_key(value: str) -> str:
    """A key stored as text, back as an OData literal: bare when it is an
    integer (Entry_No), quoted otherwise."""
    return value if re.fullmatch(r"-?\d+", value) else _odata_str(value)


def _parse_date(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


class SyncService:
    def __init__(self, bc_config: BCConfig, db_config: SupabaseConfig):
        self._bc_config = bc_config
        self._auth = BCAuthService(bc_config)
        # Which endpoint family each service lives on ("odata" | "v2.0").
        _services = load_web_services()
        self._api = BCApiService(
            bc_config, self._auth,
            service_apis={s["name"]: s.get("api", "odata") for s in _services},
            service_page_sizes={s["name"]: s["max_page_size"]
                                for s in _services if s.get("max_page_size")},
            service_static_filters={s["name"]: s["static_filter"]
                                    for s in _services if s.get("static_filter")},
        )
        self._db = SupabaseService(db_config)

    def run(self, mode: str = "incremental", service_filter: list[str] | None = None) -> list[SyncStats]:
        services = load_web_services()
        if service_filter:
            # Name every unknown one. Silently syncing the names that DID match
            # is the worst outcome for a scoped backfill: the run goes green
            # having skipped the service somebody meant to fix. Disabled
            # services are unknown here too - load_web_services drops them.
            known = {s["name"] for s in services}
            unknown = sorted(set(service_filter) - known)
            if unknown:
                raise ValueError(
                    f"Unknown or disabled service(s): {', '.join(unknown)}. "
                    f"Names come from the 'name' field of an enabled service "
                    f"in config/web_services.json."
                )
            services = [s for s in services if s["name"] in service_filter]

        if not self._db.test_connection():
            raise RuntimeError("Could not connect to Supabase/Postgres — aborting run.")

        # Disk guard: checked before the run and again before every service,
        # so a long backfill stops itself long before the volume fills.
        status = self._db.check_disk_headroom()
        if status:
            logger.info(status)

        all_stats = []
        for service in services:
            if all_stats:
                status = self._db.check_disk_headroom()
                if status:
                    logger.info(status)
            all_stats.append(self._sync_one_service(service, mode))
        return all_stats

    # ------------------------------------------------------------------ #

    def _sync_one_service(self, service: dict, mode: str) -> SyncStats:
        name = service["name"]
        table_name = service["table_name"]
        primary_key = service.get("primary_key", "SystemId")
        history_field = service.get("history_field", DEFAULT_HISTORY_FIELD)
        incremental_field = service.get("incremental_field", DEFAULT_INCREMENTAL_FIELD)
        incremental_is_datetime = bool(service.get("incremental_is_datetime", False))
        granularity = service.get("chunk", DEFAULT_CHUNK)
        lookback_days = int(service.get("lookback_days", self._bc_config.default_lookback_days))
        sync_start = _parse_date(service.get("sync_start_date", DEFAULT_SYNC_START))

        stats = SyncStats(service_name=name)
        state = SyncState.from_row(self._db.get_sync_state(name), name)

        self._guard_primary_key(table_name, primary_key, name)
        self._db.mark_run_started(name)

        # Choose phase: explicit --mode full forces backfill; otherwise
        # backfill until a watermark exists, then incremental.
        strategy = service.get("sync_strategy", "date")
        do_backfill = (mode == "full") or (not state.backfill_done)
        # Some pages legitimately emit rows with no primary key - e.g. credit
        # memo lines with no product on them. Those cannot be upserted and are
        # not wanted, so dropping them quietly is correct; quarantining them
        # would refill quarantine/ every run and pin the service at
        # partial_failure forever.
        quarantine_invalid = bool(service.get("quarantine_missing_pk", True))
        # Key columns where '' is a real value (blank Ship_To_Code = whole
        # customer) rather than a missing key.
        self._db.pk_allow_empty[table_name] = set(service.get("pk_allow_empty", []))
        if service.get("exact_decimals"):
            self._db.exact_decimal_tables.add(table_name)

        try:
            if strategy == "series_key":
                # No date field on the page at all, but the business key is a
                # BC no.-series (26CNMUM-00001 ...) that only ever grows.
                processed, failed = self._run_series_key(
                    service, state, stats, name, table_name, primary_key, mode,
                    quarantine_invalid=quarantine_invalid,
                )
            elif strategy == "full_refresh":
                # No usable timestamp/key on this table: re-pull everything
                # every run. mode is irrelevant here.
                processed, failed = self._run_full_refresh(
                    state, stats, name, table_name, primary_key,
                    quarantine_invalid=quarantine_invalid,
                    prune=bool(service.get("full_refresh_prune", False)),
                )
            elif do_backfill:
                processed, failed = self._run_backfill(
                    service, state, stats, name, table_name, primary_key,
                    history_field, granularity, sync_start,
                    quarantine_invalid=quarantine_invalid,
                )
            else:
                processed, failed = self._run_incremental(
                    service, state, stats, name, table_name, primary_key,
                    incremental_field, incremental_is_datetime, lookback_days,
                    quarantine_invalid=quarantine_invalid,
                )

            open_refreshed = False
            if strategy == "date" and self._open_refresh_due(service, state, mode):
                p, f = self._refresh_open_entries(
                    service, stats, name, table_name, primary_key,
                    quarantine_invalid=quarantine_invalid,
                )
                processed += p
                failed += f
                open_refreshed = True

            # A full backfill has just read every document, so there is nothing older to go back for.
            if service.get("recheck_unfinished") and not do_backfill:
                p, f = self._recheck_unfinished(service, stats, lookback_days)
                processed += p
                failed += f

            if service.get("missing_parents"):
                p, f = self._fetch_missing_parents(service, stats)
                processed += p
                failed += f

            status = "success" if failed == 0 else "partial_failure"
            self._db.mark_run_completed(name, status=status, records_processed=processed, records_failed=failed)
            # Establish/advance the incremental watermark only on a clean,
            # fully-fetched run. Always "now" (clamped wall clock), never a
            # value pulled from the data.
            if status == "success":
                self._db.set_incremental_watermark(name, _utc_now())
                if open_refreshed:
                    self._db.set_open_refreshed(name, _utc_now())
            stats.mark_finished(status=status)

        except NonRetryableError as exc:
            logger.error(f"[{name}] Non-retryable failure: {exc}")
            self._db.mark_run_completed(name, status="failed", records_processed=stats.inserted,
                                        records_failed=stats.failed, error=str(exc))
            stats.mark_finished(status="failed", error_message=str(exc))
        except Exception as exc:  # noqa: BLE001 - top-level run boundary
            logger.exception(f"[{name}] Unexpected failure during sync.")
            self._db.mark_run_completed(name, status="failed", records_processed=stats.inserted,
                                        records_failed=stats.failed, error=str(exc))
            stats.mark_finished(status="failed", error_message=str(exc))

        return stats

    # ------------------------------------------------------------------ #

    def _run_backfill(
        self, service, state, stats, name, table_name, primary_key,
        history_field, granularity, sync_start, quarantine_invalid: bool = True,
    ) -> tuple[int, int]:
        # Resume point: start at the furthest completed window, never before
        # the configured floor. Clearing the etl_sync_state row forces a
        # clean restart from sync_start_date.
        start = max(sync_start, state.history_through) if state.history_through else sync_start
        today = date.today()
        end_exclusive = today + timedelta(days=1)  # include today's postings

        if start >= end_exclusive:
            logger.info(f"[{name}] Backfill already current (through {state.history_through}). Nothing to do.")
            return 0, 0

        windows = list(iter_windows(start, end_exclusive, granularity))
        logger.info(
            f"[{name}] Backfill on {history_field} from {start} to {today} "
            f"({len(windows)} {granularity} window(s))."
            + (" Clear etl_sync_state to force a full restart." if state.history_through else "")
        )

        total_processed = 0
        total_failed = 0
        first_window = True

        for w_start, w_end in windows:
            odata_filter = build_range_filter(history_field, w_start, w_end, is_datetime=False)
            # The stored resume_url (if any) belongs to the first, in-flight
            # window — feed it only there.
            resume_url = state.resume_url if (first_window and state.has_incomplete_run) else None
            first_window = False
            logger.info(f"[{name}] Window {w_start} .. {w_end}")

            for records, next_url in self._api.fetch_pages(name, odata_filter=odata_filter, resume_url=resume_url):
                p, f = self._process_page(
                    name, table_name, primary_key, history_field, records, stats,
                    quarantine_invalid=quarantine_invalid,
                )
                total_processed += p
                total_failed += f
                self._db.save_resume_point(name, next_url, total_processed)

            # Window finished — advance the durable backfill marker.
            self._db.save_history_progress(name, w_end)

        return total_processed, total_failed

    def _run_incremental(
        self, service, state, stats, name, table_name, primary_key,
        incremental_field, incremental_is_datetime, lookback_days,
        quarantine_invalid: bool = True,
    ) -> tuple[int, int]:
        watermark = state.last_sync_at or _utc_now()
        floor = watermark - timedelta(days=lookback_days)
        if not incremental_is_datetime:
            floor = floor.date() if isinstance(floor, datetime) else floor
        include_undated = bool(service.get("incremental_include_undated", False))
        odata_filter = build_incremental_filter(
            incremental_field, floor, is_datetime=incremental_is_datetime,
            include_undated=include_undated,
        )
        resume_url = state.resume_url if state.has_incomplete_run else None
        logger.info(
            f"[{name}] Incremental on {incremental_field} ge {floor} "
            f"(watermark {watermark}, lookback {lookback_days}d"
            + (", incl. undated" if include_undated else "") + ")."
        )

        total_processed = 0
        total_failed = 0
        for records, next_url in self._api.fetch_pages(name, odata_filter=odata_filter, resume_url=resume_url):
            p, f = self._process_page(name, table_name, primary_key, incremental_field, records, stats,
                                      quarantine_invalid=quarantine_invalid)
            total_processed += p
            total_failed += f
            self._db.save_resume_point(name, next_url, total_processed)

        # A longer look-back for part of the page only. Value entries for a
        # purchase invoice carry the invoice's Posting_Date, and invoices are
        # often posted weeks after that date at a month-end close (Birbal's
        # interim report tie-out, 2026-12-11: 27PIBLR-01239, dated 12 Nov,
        # posted around 30 Nov, never reached bc_value_entries under the 7-day
        # look-back, so its GRN stayed 'received not invoiced' here). Widening
        # the whole service would re-read a month of SALES value entries on
        # every run; each item here re-reads only the rows its filter selects
        # (AND-ed with the incremental floor and the service's static filter).
        for extra in service.get("incremental_extra_lookbacks", []) or []:
            extra_floor = watermark - timedelta(days=int(extra["lookback_days"]))
            if not incremental_is_datetime:
                extra_floor = extra_floor.date() if isinstance(extra_floor, datetime) else extra_floor
            base = build_incremental_filter(incremental_field, extra_floor, is_datetime=incremental_is_datetime)
            extra_filter = f"({base}) and ({extra['filter']})"
            logger.info(
                f"[{name}] Incremental extra look-back on {incremental_field} ge {extra_floor} "
                f"({extra['lookback_days']}d) for {extra['filter']}."
            )
            for records, next_url in self._api.fetch_pages(name, odata_filter=extra_filter):
                p, f = self._process_page(name, table_name, primary_key, None, records, stats,
                                          quarantine_invalid=quarantine_invalid)
                total_processed += p
                total_failed += f
                self._db.save_resume_point(name, next_url, total_processed)

        # Mutable ledgers (e.g. customer ledger entries) change long after
        # they were posted - an invoice from last year gets Closed_at_Date /
        # Open / Remaining_Amount updated when a payment is applied. BC
        # refuses "A ge x or B ge x" across distinct fields (501), so each
        # extra field is a separate pass over the same floor. Upserts are
        # idempotent, so overlap between passes is harmless.
        for extra_field in service.get("incremental_extra_fields", []) or []:
            extra_filter = build_incremental_filter(extra_field, floor, is_datetime=incremental_is_datetime)
            logger.info(f"[{name}] Incremental extra pass on {extra_field} ge {floor}.")
            for records, next_url in self._api.fetch_pages(name, odata_filter=extra_filter):
                p, f = self._process_page(name, table_name, primary_key, None, records, stats,
                                          quarantine_invalid=quarantine_invalid)
                total_processed += p
                total_failed += f
                self._db.save_resume_point(name, next_url, total_processed)

        return total_processed, total_failed

    def _open_refresh_due(self, service, state, mode) -> bool:
        if not service.get("refresh_open_field"):
            return False
        if mode == "full" or state.open_refreshed_at is None:
            return True
        last = state.open_refreshed_at
        if last.tzinfo is not None:
            last = last.astimezone(timezone.utc).replace(tzinfo=None)
        every = timedelta(hours=float(service.get("refresh_open_every_hours", DEFAULT_OPEN_REFRESH_HOURS)))
        return _utc_now() - last >= every

    def _refresh_open_entries(
        self, service, stats, name, table_name, primary_key, quarantine_invalid: bool = True,
    ) -> tuple[int, int]:
        """Re-read every entry BC holds open, then every entry held open here that BC no longer does.

        A ledger entry changes after posting without any date moving: a part
        payment lowers an old invoice's Remaining_Amount and leaves it open,
        and Closed_at_Date only moves when the entry closes. The page has no
        modified timestamp, so the posting-date lookback and the
        Closed_at_Date pass cannot see those changes. On 2026-10-06 the open
        set here matched BC's to within 0.5% of entries, but the remaining
        amounts on them ran Rs 2.5 cr above BC's, which is what made
        Birbal's ledger_lag. Only open entries can carry a stale balance, so
        re-reading them is enough to make the copy exact.

        The upsert skips unchanged rows, so the pass writes only what moved.
        """
        field = service["refresh_open_field"]
        held_open = self._db.keys_where_true(table_name, field, primary_key)
        seen: set[str] = set()
        total_p = total_f = 0
        logger.info(f"[{name}] Open refresh: re-reading every entry with {field} eq true "
                    f"({len(held_open)} held open here).")
        for records, _next_url in self._api.fetch_pages(name, odata_filter=f"{field} eq true"):
            p, f = self._process_page(name, table_name, primary_key, None, records, stats,
                                      quarantine_invalid=quarantine_invalid)
            total_p += p
            total_f += f
            seen.update(str(r.get(primary_key)) for r in records)

        if not seen and held_open:
            # BC returning nothing while thousands are open here means the
            # filter broke, not that every customer paid up; re-reading each
            # key would be thousands of requests to learn nothing.
            logger.warning(f"[{name}] Open refresh: BC returned no open entries; "
                           f"skipping the per-entry re-read of {len(held_open)}.")
            return total_p, total_f

        # Held open here, not open in BC: closed since, by an application the
        # date passes missed (an old receipt applied to an old invoice closes
        # it with an old Closed_at_Date). Fetch each by key; an OR list on one
        # field is accepted where an OR across fields is not.
        closed = sorted(held_open - seen)
        if len(closed) > OPEN_REFRESH_KEY_LIMIT:
            logger.warning(f"[{name}] Open refresh: {len(closed)} entries closed in BC; "
                           f"re-reading the first {OPEN_REFRESH_KEY_LIMIT}, the rest next time.")
            closed = closed[:OPEN_REFRESH_KEY_LIMIT]
        if closed:
            logger.info(f"[{name}] Open refresh: {len(closed)} entries held open here are not open "
                        f"in BC; re-reading each.")
        returned: set[str] = set()
        for i in range(0, len(closed), OPEN_REFRESH_BATCH):
            batch = closed[i:i + OPEN_REFRESH_BATCH]
            odata_filter = " or ".join(f"{primary_key} eq {_odata_key(k)}" for k in batch)
            for records, _next_url in self._api.fetch_pages(name, odata_filter=odata_filter):
                p, f = self._process_page(name, table_name, primary_key, None, records, stats,
                                          quarantine_invalid=quarantine_invalid)
                total_p += p
                total_f += f
                returned.update(str(r.get(primary_key)) for r in records)
        gone = [k for k in closed if k not in returned]
        if gone:
            # Left in place: nothing else in this sync deletes, and a ledger
            # entry is never deleted in BC, so this wants a person to look.
            logger.warning(f"[{name}] Open refresh: {len(gone)} entries held open here were not "
                           f"returned by BC at all: {', '.join(gone[:10])}{' ...' if len(gone) > 10 else ''}")
        return total_p, total_f

    def _missing_parents(self, service) -> tuple[dict, list[str]]:
        """The parent service of a lines service, and the documents that have lines here but no header."""
        spec = service["missing_parents"]
        parent = next((s for s in load_web_services() if s["name"] == spec["service"]), None)
        if parent is None:
            raise ValueError(f"missing_parents names an unknown or disabled service: {spec['service']}")
        keys = self._db.keys_without_parent(
            service["table_name"], spec["column"], parent["table_name"], parent["primary_key"],
            min_key=spec["min_key"], limit=MISSING_PARENT_LIMIT,
        )
        return parent, keys

    def _fetch_missing_parents(self, service, stats) -> tuple[int, int]:
        """Fetch the header of every document whose lines arrived without one.

        A return order can be entered today with a Document_Date months back.
        Its lines come through (they are undated), but the header service only
        re-reads the last 40 days of Document_Date and the page has no
        modified timestamp, so the header never arrives and
        its PRN reads "SRO creation pending" in Birbal (found 2026-12-23).
        Runs after the lines, so it sees what this very run brought in.

        A header BC no longer has (the order was posted or deleted) is asked
        for again each run: a few requests of 80 keys. A failure here is
        logged and never fails the lines, which are already stored; the next
        run asks again.
        """
        name = service["name"]
        total_p = total_f = 0
        try:
            parent, keys = self._missing_parents(service)
            if not keys:
                return 0, 0
            self._db.pk_allow_empty[parent["table_name"]] = set(parent.get("pk_allow_empty", []))
            returned = 0
            for p, f, n in self._read_by_key(parent, keys, stats):
                total_p, total_f, returned = total_p + p, total_f + f, returned + len(n)
            logger.info(f"[{name}] Missing parents: {len(keys)} documents had lines but no {parent['name']} record; "
                        f"BC returned {returned}, the other {len(keys) - returned} are no longer open there.")
        except Exception:  # noqa: BLE001 - see the docstring
            logger.exception(f"[{name}] Missing parents: could not be fetched; the next run asks again.")
        return total_p, total_f

    def _read_by_key(self, service, keys, stats):
        """Re-read these documents from BC by number and store them, OPEN_REFRESH_BATCH to a request.
        Yields (stored, failed, keys BC returned) per page, so what is already stored counts if a later page fails."""
        key = service["primary_key"]
        for i in range(0, len(keys), OPEN_REFRESH_BATCH):
            odata_filter = " or ".join(f"{key} eq {_odata_key(k)}" for k in keys[i:i + OPEN_REFRESH_BATCH])
            for records, _next_url in self._api.fetch_pages(service["name"], odata_filter=odata_filter):
                p, f = self._process_page(service["name"], service["table_name"], key, None, records, stats,
                                          quarantine_invalid=bool(service.get("quarantine_missing_pk", True)))
                yield p, f, [str(r.get(key)) for r in records]

    def _recheck_unfinished(self, service, stats, lookback_days: int) -> tuple[int, int]:
        """Re-read by number every document that nothing has finished yet, and mark the ones BC no longer has.

        A return order's Status moves (Open, Pending Approval, Released) while
        its Document_Date stays put and the page has no modified timestamp, so
        once it is older than lookback_days its status here froze until the
        credit memo arrived. A longer lookback re-reads tens of thousands of
        finished orders and still misses the oldest; asking by number for the
        ones without a credit memo covers any age in a few requests, and an
        order leaves the list when its memo arrives.

        With `deleted_mark`, orders inside the lookback are asked for too, and
        an order BC does not return gets that Status here. An upsert-only copy
        never notices a deletion: on 2026-12-24, 258 orders deleted in BC
        still read Open, and the MIS counted some of them as returns. The row
        stays, and is asked for again each run, so an order BC returns again
        gets its real Status back through the normal upsert.

        A failure is logged and never fails the dated pass, which is already
        stored; the next run asks again.
        """
        name, spec = service["name"], service["recheck_unfinished"]
        mark = spec.get("deleted_mark")
        total_p = total_f = 0
        returned: set[str] = set()
        try:
            keys = self._db.unfinished_keys(
                service["table_name"], service["primary_key"], service["incremental_field"],
                before=date.today() + timedelta(days=1 if mark else -lookback_days),
                done_table=spec["done_table"], done_column=spec["done_column"], limit=RECHECK_LIMIT,
            )
            if len(keys) >= RECHECK_LIMIT:
                logger.warning(f"[{name}] Unfinished re-read: only the newest {RECHECK_LIMIT} are re-read.")
            for p, f, n in self._read_by_key(service, keys, stats):
                total_p, total_f = total_p + p, total_f + f
                returned.update(n)
            gone = [k for k in keys if k not in returned]
            logger.info(f"[{name}] Unfinished re-read: {len(keys)} documents with no {spec['done_table']} row"
                        f"{'' if mark else f', older than {lookback_days} days'}; "
                        f"BC returned {len(keys) - len(gone)}, the other {len(gone)} are gone there.")
            if mark and gone:
                if len(keys) - len(gone) < DELETED_MIN_RETURNED * len(keys):
                    logger.warning(f"[{name}] Unfinished re-read: too few came back to trust; none marked as deleted.")
                else:
                    n = self._db.mark_rows(service["table_name"], service["primary_key"], gone,
                                           mark["column"], mark["value"])
                    logger.info(f"[{name}] Unfinished re-read: {n} newly marked '{mark['value']}'.")
        except Exception:  # noqa: BLE001 - see the docstring
            logger.exception(f"[{name}] Unfinished re-read failed; the next run asks again.")
        return total_p, total_f

    def _run_series_key(
        self, service, state, stats, name, table_name, primary_key, mode,
        quarantine_invalid: bool = True,
    ) -> tuple[int, int]:
        """For pages with no date field whose key is a BC no.-series.

        Posted documents are immutable and their numbers only ever increase
        within a series, so "everything above the highest number already
        stored" is a complete and correct incremental window.

        One request per series, because BC rejects an OR of AND-groups with
        501 BadRequest_MethodNotImplemented - the whole thing cannot be
        expressed as a single filter. It also rejects "not (...)", so a
        brand-new series cannot be discovered from the API; series_source
        names a parent table (synced by date) to learn them from instead.

        The watermark is re-derived from the stored data on every run, so an
        interrupted run resumes correctly with no bookkeeping - provided
        pages arrive in ascending key order, which is why $orderby is sent.
        """
        field = service.get("series_key_field", "Document_No")
        sep = service.get("series_separator", "-")
        src = service.get("series_source") or {}

        highs = self._db.max_by_series(table_name, field, sep)
        first_run = not highs

        # First ever run, or an explicit --mode full: take the lot, unfiltered
        # - unless a series_source is configured, in which case the parent
        # table (synced by date, so already limited to sync_start_date)
        # defines which series are in scope and older years are skipped.
        if (mode == "full" or not highs) and not (src.get("table") and src.get("column")):
            why = "--mode full" if mode == "full" else "no rows stored yet"
            logger.info(f"[{name}] Series-key: full pull ({why}).")
            total_p = total_f = 0
            for records, next_url in self._api.fetch_pages(name, order_by=field):
                p, f = self._process_page(name, table_name, primary_key, None, records, stats,
                                          quarantine_invalid=quarantine_invalid)
                total_p += p
                total_f += f
                self._db.save_resume_point(name, next_url, total_p)
            return total_p, total_f

        series = set(highs)
        if mode == "full":
            highs = {}   # re-pull every in-scope series from its start
        if src.get("table") and src.get("column"):
            date_column = src.get("date_column")
            min_date = src.get("min_date")
            discovered = self._db.distinct_series(
                src["table"], src["column"], sep,
                date_column=date_column, min_date=min_date,
            )
            new = discovered - series
            if new:
                logger.info(f"[{name}] Series-key: {len(new)} new series from "
                            f"{src['table']}: {sorted(new)}")
            if date_column and min_date:
                # The parent table, filtered to min_date, IS the scope. Union
                # would drag back the pre-min_date series the moment one of
                # their rows appeared, and these pages have no date field to
                # re-filter on, so intersect instead.
                dropped = series - discovered
                if dropped:
                    logger.info(f"[{name}] Series-key: {len(dropped)} series out of scope "
                                f"(no {src['table']}.{date_column} >= {min_date}): {sorted(dropped)}")
                series = discovered
            else:
                series |= discovered

        logger.info(f"[{name}] Series-key on {field}: {len(series)} series, "
                    f"one request each, above each series' stored maximum.")
        total_p = total_f = 0
        for s in sorted(series):
            high = highs.get(s)
            prefix = _odata_str(s)
            odata_filter = f"startswith({field},{prefix})"
            if high:
                # ge, not gt: re-read the highest stored document. A run that
                # stops mid-page (disk guard, job timeout, a failed page) can
                # leave that document with only its first lines, and with gt
                # its tail was never fetched again (27BLR-07638 lost a Rs
                # 3,733 line, 27CNMUM-10469 Rs 2,250; found 2026-11-27 from
                # the GSTR-1). One document per series per run; upsert.
                odata_filter += f" and {field} ge {_odata_str(high)}"
            for records, next_url in self._api.fetch_pages(
                name, odata_filter=odata_filter, order_by=field
            ):
                p, f = self._process_page(name, table_name, primary_key, None, records, stats,
                                          quarantine_invalid=quarantine_invalid)
                total_p += p
                total_f += f
                self._db.save_resume_point(name, next_url, total_p)

        # A document numbered BELOW its series' stored maximum is invisible to
        # the watermark for ever - see keys_missing_rows. The parent table
        # syncs by date and does have it, so ask that instead and fetch each
        # gap by name. Skipped on a full pull (which just fetched everything)
        # and on the first run (an empty table makes every parent a gap).
        if src.get("table") and src.get("column") and mode != "full" and not first_run:
            missing = self._db.keys_missing_rows(
                src["table"], src["column"], table_name, field,
                date_column=src.get("date_column"), min_date=src.get("min_date"),
                limit=service.get("series_gap_sweep_limit", GAP_SWEEP_LIMIT),
            )
            if missing:
                logger.info(
                    f"[{name}] Series-key: {len(missing)} document(s) in {src['table']} "
                    f"have no rows here - the watermark cannot reach them, so "
                    f"fetching each by name: {', '.join(missing[:10])}"
                    f"{' ...' if len(missing) > 10 else ''}"
                )
                for doc in missing:
                    for records, next_url in self._api.fetch_pages(
                        name, odata_filter=f"{field} eq {_odata_str(doc)}", order_by=field
                    ):
                        p, f = self._process_page(name, table_name, primary_key, None, records,
                                                  stats, quarantine_invalid=quarantine_invalid)
                        total_p += p
                        total_f += f
        return total_p, total_f

    def _run_full_refresh(self, state, stats, name, table_name, primary_key,
                          quarantine_invalid: bool = True, prune: bool = False) -> tuple[int, int]:
        """For tables with no usable timestamp and no monotonic key: re-pull
        the ENTIRE table every run (no $filter) and upsert. Correct for both
        append-only and mutable reference tables; cost scales with table
        size, so it suits small/medium tables. Still resumable mid-pull via
        the stored nextLink.

        prune (config "full_refresh_prune": true): after a pull that started at
        the first page and wrote every row, delete the rows BC no longer
        returns (drafts that were posted, deleted documents). A resumed or
        partly failed pull never prunes: its key set is incomplete."""
        resume_url = state.resume_url if state.has_incomplete_run else None
        logger.info(f"[{name}] Full-refresh (no incremental key) — pulling entire table and upserting.")
        pk = [primary_key] if isinstance(primary_key, str) else list(primary_key)
        seen: set[tuple] = set()
        total_processed = 0
        total_failed = 0
        for records, next_url in self._api.fetch_pages(name, odata_filter=None, resume_url=resume_url):
            if prune:
                seen.update(tuple("" if r.get(c) is None else str(r.get(c)) for c in pk) for r in records)
            p, f = self._process_page(name, table_name, primary_key, None, records, stats,
                                      quarantine_invalid=quarantine_invalid)
            total_processed += p
            total_failed += f
            self._db.save_resume_point(name, next_url, total_processed)
        if prune and resume_url is None and total_failed == 0:
            gone = self._db.delete_rows_not_in(table_name, primary_key, seen)
            if gone:
                logger.info(f"[{name}] Pruned {gone} row(s) BC no longer returns.")
        return total_processed, total_failed

    # ------------------------------------------------------------------ #

    def _process_page(self, name, table_name, primary_key, date_field, records, stats,
                      quarantine_invalid: bool = True) -> tuple[int, int]:
        stats.pages_fetched += 1
        stats.fetched += len(records)
        if not records:
            return 0, 0

        rows: list[dict] = []
        json_cols: set[str] = set()
        for r in records:
            row, cols = prepare_row(r)
            rows.append(row)
            json_cols |= cols

        self._db.ensure_table(table_name, rows, primary_key, json_columns=json_cols)

        # Flag (but do not drop) rows whose date_field is implausibly in the
        # future — almost always data-entry errors in BC. Skipped when the
        # strategy has no date field (full_refresh).
        if date_field:
            self._flag_future_dated(table_name, date_field, rows)

        succeeded, failed = self._db.upsert_rows(
            table_name=table_name, rows=rows, primary_key=primary_key, raw_records=records,
            quarantine_invalid=quarantine_invalid,
        )
        stats.inserted += succeeded
        stats.failed += failed
        # Rows neither written nor failed were dropped for a missing key on a
        # service that expects that. Tracked separately so the run still ends
        # "success" but the count stays visible in the log/run summary.
        stats.skipped += max(0, len(rows) - succeeded - failed)
        return succeeded, failed

    def _flag_future_dated(self, table_name: str, date_field: str, rows: list[dict]) -> None:
        col = normalize_column_name(date_field)
        today = date.today()
        future = []
        for row in rows:
            v = row.get(col)
            d = v.date() if isinstance(v, datetime) else v
            if isinstance(d, date) and d > today:
                future.append(row)
        if future:
            self._db._save_quarantine(  # noqa: SLF001 - intentional internal reuse
                table_name, future, f"{col} is in the future (kept in table, flagged for review)"
            )

    def _guard_primary_key(self, table_name: str, configured_pk: str, name: str) -> None:
        actual = self._db.actual_primary_key(table_name)
        if actual is None:
            return  # table doesn't exist yet — will be created with the right PK
        expected_cols = set(normalize_pk(configured_pk))
        actual_cols = {c.strip() for c in actual.split(",")}
        if expected_cols != actual_cols:
            logger.warning(
                f"[{name}] PRIMARY KEY mismatch on `{table_name}`: table key is "
                f"`{actual}` but config expects `{','.join(normalize_pk(configured_pk))}`. "
                f"Upserts dedupe on the TABLE's key, so this can cause duplicates or "
                f"insert failures. Migrate the table (drop/re-add PRIMARY KEY) — editing "
                f"web_services.json alone won't fix it."
            )

    # ------------------------------------------------------------------ #

    def ensure_tables_for_first_run(self, sample_size: int = 50) -> None:
        """Pre-creates tables for all configured services by pulling a small
        sample page each, useful before the first real run."""
        for service in load_web_services():
            name = service["name"]
            try:
                for records, _ in self._api.fetch_pages(name):
                    if records:
                        rows, json_cols = [], set()
                        for r in records[:sample_size]:
                            row, cols = prepare_row(r)
                            rows.append(row)
                            json_cols |= cols
                        self._db.ensure_table(
                            service["table_name"], rows, service.get("primary_key", "SystemId"),
                            json_columns=json_cols,
                        )
                    break  # only need the first page for schema discovery
            except Exception:
                logger.exception(f"Failed to pre-create table for {name}")

    def close(self) -> None:
        self._db.dispose()
