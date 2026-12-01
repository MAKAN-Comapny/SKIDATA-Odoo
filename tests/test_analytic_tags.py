"""All analytic tags of an invoice line go in one key, so Odoo writes one analytic row per line."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "skidata-odoo-share"))

from unittest import mock

# The importer reads its connection settings when it loads. Dummy values, only while loading: nothing here connects.
DUMMY = {name: "1" for name in ("ODOO_URL", "ODOO_DB", "ODOO_USERNAME", "ODOO_API_KEY", "ODOO_JOURNAL_ID", "ODOO_SALES_ACCOUNT_ID", "ODOO_TAX_ID", "ODOO_WALKIN_PARTNER_ID")}
DUMMY["ODOO_URL"] = "http://odoo.invalid"
with mock.patch.dict("os.environ", DUMMY):
    import import_csv_batch
from Transformer import (
    LOCATION_ANALYTIC_IDS,
    REGION_ANALYTIC_IDS,
    SERVICE_ANALYTIC_IDS,
    SUB_SERVICE_ANALYTIC_IDS,
    _build_analytics_distribution,
)

NAMES = (next(iter(LOCATION_ANALYTIC_IDS)), next(iter(REGION_ANALYTIC_IDS)),
         next(iter(SERVICE_ANALYTIC_IDS)), next(iter(SUB_SERVICE_ANALYTIC_IDS)))
IDS = (LOCATION_ANALYTIC_IDS[NAMES[0]], REGION_ANALYTIC_IDS[NAMES[1]],
       SERVICE_ANALYTIC_IDS[NAMES[2]], SUB_SERVICE_ANALYTIC_IDS[NAMES[3]])


def test_four_tags_make_one_key():
    assert json.loads(_build_analytics_distribution(*NAMES)) == {",".join(map(str, IDS)): 100}


def test_unknown_or_empty_tag_is_left_out_of_the_key():
    result = json.loads(_build_analytics_distribution(NAMES[0], "", "no such service", NAMES[3]))
    assert result == {f"{IDS[0]},{IDS[3]}": 100}


def test_no_tags_gives_an_empty_object():
    assert json.loads(_build_analytics_distribution("", None, "", "")) == {}


def test_importer_sends_the_single_key_unchanged():
    row = {
        "Invoice Lines/Unit Price": 10, "Invoice/Bill Date": "2026-12-01", "Ticket Sequence": "T1",
        "In Time": "2026-12-01 10:00:00", "Out Time": "2026-12-01 11:00:00", "Invoice Lines/Label": "Short-term parking tkt",
        "Invoice Lines/Analytics Distribution": _build_analytics_distribution(*NAMES),
    }
    line = import_csv_batch.build_payload(row)["invoice_line_ids"][0][2]
    assert line["analytic_distribution"] == {",".join(map(str, IDS)): 100}
