"""The header of a return order whose lines arrived without one (SyncService._fetch_missing_parents)."""
import logging
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import load_web_services  # noqa: E402
from services.sync_service import SyncService  # noqa: E402
from utils.logger import SyncStats  # noqa: E402

logging.disable(logging.CRITICAL)
LINES = next(s for s in load_web_services() if s["name"] == "Sales_Return_Order_ExcelSalesLines")


class FakeDb:
    def __init__(self, keys):
        self.keys, self.asked, self.stored, self.pk_allow_empty = keys, None, [], {}

    def keys_without_parent(self, *args, **kwargs):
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


if __name__ == "__main__":
    unittest.main()
