"""Opt-in MariaDB regression using disposable tables, never business records.

Set PAYMENT_DEDUP_TEST_SITE to a local site's directory to run.
"""
import json
import os
import uuid
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

import pymysql
from payment_orchestrator import logic
from payment_orchestrator.tests.test_encounter_payment_dedup import intent


@skipUnless(os.environ.get("PAYMENT_DEDUP_TEST_SITE"), "requires an explicit local test database")
class MariaDBPaymentSnapshotTests(TestCase):
    def test_old_snapshot_reuses_committed_payment(self):
        site = Path(os.environ["PAYMENT_DEDUP_TEST_SITE"])
        config = json.loads((site.parent / "common_site_config.json").read_text())
        config.update(json.loads((site / "site_config.json").read_text()))
        options = dict(host=config.get("db_host", "127.0.0.1"),
                       port=int(config.get("db_port", 3306)),
                       user=config.get("db_user", config["db_name"]),
                       password=config["db_password"], database=config["db_name"],
                       cursorclass=pymysql.cursors.DictCursor)
        admin, first, second = [pymysql.connect(**options) for _ in range(3)]
        prefix = "test_po_" + uuid.uuid4().hex[:16]
        parent, child = prefix + "_parent", prefix + "_child"
        try:
            with admin.cursor() as q:
                q.execute(f"CREATE TABLE {parent} (name VARCHAR(140) PRIMARY KEY) ENGINE=InnoDB")
                q.execute(f"""CREATE TABLE {child} (
                    name VARCHAR(140) PRIMARY KEY, parent VARCHAR(140),
                    idx INT, mmp_payment_intent VARCHAR(140),
                    mmp_provider_payment_id VARCHAR(140),
                    mmp_reference_no VARCHAR(140)) ENGINE=InnoDB""")
                q.execute(f"INSERT INTO {parent} VALUES ('ENC-1')")
            admin.commit()
            for conn in (first, second):
                with conn.cursor() as q:
                    q.execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            # Callback B has already established its snapshot before A inserts.
            with second.cursor() as q:
                q.execute(f"SELECT * FROM {child}")
                self.assertEqual(q.fetchall(), ())

            def adapter(conn):
                def get_doc(doctype, name=None, for_update=False):
                    if isinstance(doctype, dict):
                        values = doctype
                        def insert(ignore_permissions=False, set_name=None):
                            with conn.cursor() as q:
                                q.execute(f"INSERT INTO {child} VALUES (%s,%s,%s,%s,%s,%s)",
                                          (set_name, values["parent"], values["idx"],
                                           values["mmp_payment_intent"],
                                           values["mmp_provider_payment_id"],
                                           values["mmp_reference_no"]))
                            doc.name = set_name
                        doc = SimpleNamespace(insert=insert)
                        return doc
                    suffix = " FOR UPDATE" if for_update else ""
                    with conn.cursor() as q:
                        q.execute(f"SELECT name FROM {parent} WHERE name=%s" + suffix, (name,))
                        q.fetchone()
                        q.execute(f"SELECT * FROM {child} WHERE parent=%s" + suffix, (name,))
                        rows = [SimpleNamespace(**row) for row in q.fetchall()]
                    return SimpleNamespace(name=name, enc_multi_payments=rows)
                return SimpleNamespace(
                    get_doc=get_doc,
                    get_meta=lambda dt: SimpleNamespace(get_field=lambda field: True),
                    db=SimpleNamespace(exists=lambda *a: True, set_value=lambda *a, **kw: None),
                    utils=SimpleNamespace(now=lambda: "2026-12-01 00:00:00"),
                )

            with ExitStack() as stack:
                for name, value in (
                    ("_provider_reference_no", "pay_1"),
                    ("_provider_confirmation_url", None),
                    ("_resolve_mode_of_payment", "Razorpay"),
                    ("get_settings", None), ("nowdate", "2026-12-01")
                ):
                    stack.enter_context(patch.object(logic, name, return_value=value))
                stack.enter_context(patch.object(
                    logic, "_filter_values_for_doctype", side_effect=lambda dt, values: values))
                with patch.object(logic, "frappe", adapter(first)):
                    first_name = logic.sync_encounter_multi_payment_from_intent(intent())
                first.commit()
                # Prove B's ordinary read is still stale even after A committed.
                with second.cursor() as q:
                    q.execute(f"SELECT * FROM {child}")
                    self.assertEqual(q.fetchall(), ())
                with patch.object(logic, "frappe", adapter(second)):
                    second_name = logic.sync_encounter_multi_payment_from_intent(intent())
                second.commit()
            self.assertEqual(first_name, second_name)
            with admin.cursor() as q:
                q.execute(f"SELECT COUNT(*) AS total FROM {child}")
                self.assertEqual(q.fetchone()["total"], 1)
        finally:
            first.rollback()
            second.rollback()
            first.close()
            second.close()
            with admin.cursor() as q:
                q.execute(f"DROP TABLE IF EXISTS {child}")
                q.execute(f"DROP TABLE IF EXISTS {parent}")
            admin.close()
