"""TEMPORARY: what missing_parents would fetch. Read-only, totals only (this repo's logs are public)."""
import collections
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import event, text  # noqa: E402

from config import load_bc_config, load_supabase_config, load_web_services  # noqa: E402
from services.supabase_service import SupabaseService  # noqa: E402
from services.sync_service import OPEN_REFRESH_BATCH, SyncService, _odata_key  # noqa: E402

logging.disable(logging.CRITICAL)
# No setup DDL, and every transaction read-only: the database itself refuses a write.
SupabaseService._ensure_schema_exists = lambda self: None
SupabaseService._ensure_sync_state_table = lambda self: None

service = next(s for s in load_web_services() if s.get("missing_parents"))
sync = SyncService(load_bc_config(), load_supabase_config())
event.listen(sync._db._engine, "begin", lambda conn: conn.exec_driver_sql("SET TRANSACTION READ ONLY"))
try:
    with sync._db._engine.connect() as conn:
        print("read only:", conn.execute(text("SHOW transaction_read_only")).scalar())
    parent, keys = sync._missing_parents(service)
    found = {}
    for i in range(0, len(keys), OPEN_REFRESH_BATCH):
        flt = " or ".join(f"No eq {_odata_key(k)}" for k in keys[i:i + OPEN_REFRESH_BATCH])
        for records, _ in sync._api.fetch_pages(parent["name"], odata_filter=flt):
            found.update({r["No"]: r for r in records})
    prns = sorted({str(r["PRN_Document_No"]).strip() for r in found.values() if r.get("PRN_Document_No")})
    with sync._db._engine.connect() as conn:
        pending = conn.execute(text(
            "SELECT count(DISTINCT prn_no) FROM warehouse.v_prn_tracker "
            "WHERE tracker_status = 'SRO creation pending' AND prn_no = ANY(:p)"), {"p": prns}).scalar()
finally:
    sync.close()
print("missing here:", len(keys), "| still in BC:", len(found), "| with a PRN number:", len(prns))
print("status:", dict(collections.Counter(r.get("Status") for r in found.values())))
print("document month:", dict(sorted(collections.Counter(str(r.get("Document_Date"))[:7] for r in found.values()).items())))
print("PRNs now shown as pending that these would settle:", pending)
