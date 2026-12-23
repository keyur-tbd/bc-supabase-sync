"""Decimals for a whole-number column that cannot be widened (SupabaseService._keep_exact_decimals)."""
import logging
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import load_web_services  # noqa: E402
from services.supabase_service import SupabaseService  # noqa: E402

logging.disable(logging.CRITICAL)
T = "bc_sales_return_order_lines"


def make(types):
    db = object.__new__(SupabaseService)
    db._schema, db._engine = "public", mock.MagicMock()
    db._known_columns, db._json_columns = {T: set(types)}, {}
    db.exact_decimal_tables = {T}
    db._existing_column_types = lambda table: {c: (t, None) for c, t in types.items()}
    db._existing_columns = lambda table: set(types)
    db.sql = lambda: [str(c.args[0]) for c in db._engine.begin.return_value.__enter__.return_value.execute.call_args_list]
    return db


class ExactDecimals(unittest.TestCase):
    BASE = {"Document_No": "text", "Line_No": "bigint", "Quantity": "bigint", "Unit_Price": "numeric"}

    def test_mixed_page_with_the_column_already_there(self):
        db = make({**self.BASE, "Quantity_Exact": "numeric"})
        rows = [{"Line_No": 1, "Quantity": 2.5, "Unit_Price": 9.75}, {"Line_No": 2, "Quantity": 3, "Unit_Price": 1},
                {"Line_No": 3, "Quantity": None, "Unit_Price": None}, {"Line_No": 4, "Quantity": 7.0, "Unit_Price": 2.0}]
        db.ensure_table(T, rows, ["Document_No", "Line_No"])
        self.assertEqual([r["Quantity"] for r in rows], [3, 3, None, 7])
        self.assertEqual([r["Quantity_Exact"] for r in rows], [Decimal("2.5"), 3, None, Decimal("7.0")])
        self.assertEqual([r["Unit_Price"] for r in rows], [9.75, 1, None, 2.0])
        self.assertNotIn("Line_No_Exact", rows[0])
        self.assertEqual(db.sql(), [])

    def test_first_decimal_adds_the_column_and_never_changes_the_old_one(self):
        db = make(self.BASE)
        rows = [{"Line_No": 1, "Quantity": 0.39}, {"Line_No": 2, "Quantity": -2.5}]
        db.ensure_table(T, rows, ["Document_No", "Line_No"])
        self.assertEqual([r["Quantity"] for r in rows], [0, -3])
        self.assertTrue(any('ADD COLUMN IF NOT EXISTS "Quantity_Exact" NUMERIC' in s for s in db.sql()))
        self.assertFalse(any("ALTER COLUMN" in s or "DROP" in s for s in db.sql()))

    def test_whole_page_changes_nothing(self):
        db = make(self.BASE)
        rows = [{"Line_No": 1, "Quantity": 4}]
        db.ensure_table(T, rows, ["Document_No", "Line_No"])
        self.assertEqual((rows, db.sql()), ([{"Line_No": 1, "Quantity": 4}], []))

    def test_other_tables_still_widen(self):
        db = make(self.BASE)
        db.exact_decimal_tables = set()
        db._dependent_views = lambda conn, table: []
        rows = [{"Line_No": 1, "Quantity": 2.5}]
        db.ensure_table(T, rows, ["Document_No", "Line_No"])
        self.assertEqual(rows[0]["Quantity"], 2.5)
        self.assertTrue(any("ALTER COLUMN" in s and "NUMERIC" in s for s in db.sql()))

    def test_switched_on_for_the_return_order_lines_only(self):
        self.assertEqual([s["table_name"] for s in load_web_services() if s.get("exact_decimals")], [T])


if __name__ == "__main__":
    unittest.main()
