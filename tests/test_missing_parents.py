"""Return orders read from BC by number: headers that never arrived, and old ones whose status still moves."""
import logging
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import load_web_services  # noqa: E402
from services.sync_service import SyncService  # noqa: E402
from utils.logger import SyncStats  # noqa: E402

logging.disable(logging.CRITICAL)
HEADERS = next(s for s in load_web_services() if s["name"] == "Sales_Return_Order_Excel")
LINES = next(s for s in load_web_services() if s["name"] == "Sales_Return_Order_ExcelSalesLines")


class FakeDb:
    def __init__(self, keys):
        self.keys, self.asked, self.stored, self.pk_allow_empty = keys, None, [], {}
        self.marked = []

    def mark_rows(self, *args):
        self.marked.append(args)
        return len(args[2])

    def keys_without_parent(self, *args, **kwargs):
        self.asked = (args, kwargs)
        return self.keys

    def unfinished_keys(self, *args, **kwargs):
        self.asked = (args, kwargs)
        return self.keys

    def ensure_table(self, *args, **kwargs):
        pass

    def upsert_rows(self, table_name, rows, primary_key, raw_records, quarantine_invalid):
        self.stored.append((table_name, primary_key, [r["No"] for r in raw_records]))
        return len(rows), 0


class FakeApi:
    def __init__(self, in_bc, error=None):
        self.in_bc, self.error, self.calls = in_bc, error, []

    def fetch_pages(self, name, odata_filter=None, resume_url=None):
        self.calls.append((name, odata_filter))
        if self.error:
            raise self.error
        yield [{"No": k, "PRN_Document_No": "1"} for k in self.in_bc if f"No eq '{k}'" in odata_filter], None


def service(db, api):
    s = object.__new__(SyncService)
    s._db, s._api = db, api
    return s


class MissingParents(unittest.TestCase):
    def test_stores_the_headers_bc_still_has(self):
        db, api = FakeDb(["27SROXXX-00001", "27SROXXX-00002"]), FakeApi(["27SROXXX-00001"])
        self.assertEqual(service(db, api)._fetch_missing_parents(LINES, SyncStats(service_name="x")), (1, 0))
        self.assertEqual(db.stored, [("bc_sales_return_order", "No", ["27SROXXX-00001"])])
        self.assertEqual(db.asked[0], ("bc_sales_return_order_lines", "Document_No", "bc_sales_return_order", "No"))
        self.assertEqual(db.asked[1]["min_key"], "27SRO")
        self.assertEqual(api.calls[0][0], "Sales_Return_Order_Excel")

    def test_nothing_missing_asks_bc_nothing(self):
        api = FakeApi([])
        self.assertEqual(service(FakeDb([]), api)._fetch_missing_parents(LINES, SyncStats(service_name="x")), (0, 0))
        self.assertEqual(api.calls, [])

    def test_keys_are_asked_for_in_batches_of_80(self):
        keys = [f"27SROYYY-{i:05d}" for i in range(401)]
        db, api = FakeDb(keys), FakeApi(keys)
        self.assertEqual(service(db, api)._fetch_missing_parents(LINES, SyncStats(service_name="x")), (401, 0))
        self.assertEqual(len(api.calls), 6)
        self.assertEqual(sorted(k for _, _, ks in db.stored for k in ks), keys)

    def test_a_bc_error_never_fails_the_lines(self):
        api = FakeApi([], error=RuntimeError("BC is down"))
        self.assertEqual(service(FakeDb(["27SROXXX-00001"]), api)._fetch_missing_parents(LINES, SyncStats(service_name="x")), (0, 0))


class RecheckUnfinished(unittest.TestCase):
    def run_it(self, db, api):
        return service(db, api)._recheck_unfinished(HEADERS, SyncStats(service_name="x"), 40)

    def test_rereads_the_old_orders_without_a_memo(self):
        db, api = FakeDb(["27SROXXX-00001", "26SROXXX-00002"]), FakeApi(["27SROXXX-00001"])
        with mock.patch.dict(HEADERS["recheck_unfinished"]):
            del HEADERS["recheck_unfinished"]["deleted_mark"]
            self.assertEqual(self.run_it(db, api), (1, 0))
        self.assertEqual(db.marked, [])
        self.assertEqual(db.stored, [("bc_sales_return_order", "No", ["27SROXXX-00001"])])
        self.assertEqual(db.asked[0], ("bc_sales_return_order", "No", "Document_Date"))
        self.assertEqual(db.asked[1]["before"], date.today() - timedelta(days=40))
        self.assertEqual((db.asked[1]["done_table"], db.asked[1]["done_column"]),
                         ("bc_posted_sales_credit_memo_lines", "Order_No"))

    def test_marks_the_orders_bc_no_longer_has(self):
        keys = [f"27SROXXX-{i:05d}" for i in range(200)]
        db = FakeDb(keys)
        self.assertEqual(self.run_it(db, FakeApi(keys[:150])), (150, 0))
        self.assertEqual(db.asked[1]["before"], date.today() + timedelta(days=1))
        self.assertEqual(db.marked, [("bc_sales_return_order", "No", keys[150:], "Status", "Deleted in ERP")])

    def test_marks_nothing_when_all_came_back(self):
        db = FakeDb(["27SROXXX-00001"])
        self.run_it(db, FakeApi(["27SROXXX-00001"]))
        self.assertEqual(db.marked, [])

    def test_marks_nothing_when_most_are_missing_or_a_batch_fails(self):
        keys = [f"27SROXXX-{i:05d}" for i in range(200)]
        for api in (FakeApi([]), FakeApi(keys[:99])):
            db = FakeDb(keys)
            self.run_it(db, api)
            self.assertEqual(db.marked, [])

        class FailsLate(FakeApi):
            def fetch_pages(self, *args, **kwargs):
                if len(self.calls) == 2:
                    raise RuntimeError("BC is down")
                yield from super().fetch_pages(*args, **kwargs)

        db = FakeDb(keys)
        self.assertEqual(self.run_it(db, FailsLate(keys)), (160, 0))
        self.assertEqual(db.marked, [])

    def test_nothing_unfinished_asks_bc_nothing(self):
        api = FakeApi([])
        self.assertEqual(self.run_it(FakeDb([]), api), (0, 0))
        self.assertEqual(api.calls, [])

    def test_a_bc_error_never_fails_the_dated_pass(self):
        self.assertEqual(self.run_it(FakeDb(["27SROXXX-00001"]), FakeApi([], error=RuntimeError("BC is down"))), (0, 0))

    def test_the_sync_runs_it_on_incremental_runs_only(self):
        state = {"service_name": HEADERS["name"], "last_sync_at": datetime(2026, 12, 1), "history_through": date(2026, 12, 1)}
        for mode, expected in (("incremental", 1), ("full", 0)):
            db = mock.MagicMock()
            db.get_sync_state.return_value = state
            s = service(db, mock.MagicMock())
            s._bc_config = mock.MagicMock(default_lookback_days=2)
            with mock.patch.object(s, "_guard_primary_key"), \
                    mock.patch.object(s, "_run_incremental", return_value=(5, 0)), \
                    mock.patch.object(s, "_run_backfill", return_value=(5, 0)), \
                    mock.patch.object(s, "_recheck_unfinished", return_value=(3, 0)) as recheck:
                stats = s._sync_one_service(HEADERS, mode)
            self.assertEqual((stats.status, recheck.call_count), ("success", expected), mode)
            self.assertEqual(db.mark_run_completed.call_args.kwargs["records_processed"], 5 + 3 * expected)
            if expected:
                self.assertEqual(recheck.call_args.args[2], 40)


if __name__ == "__main__":
    unittest.main()
