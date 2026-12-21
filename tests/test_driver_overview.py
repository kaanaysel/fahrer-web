import base64
import hashlib
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from werkzeug.security import generate_password_hash

import cloud_plus_minus_webapp as portal


class DriverOverviewTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, {"DATABASE_URL": ""}))
        for key in ("DATA_ROOT", "FILES_DIR", "ATTACHMENTS_DIR", "EXPORT_DIR", "BACKUP_DIR"):
            stack.enter_context(patch.object(portal, key, root if key == "DATA_ROOT" else root / key))
        stack.enter_context(patch.object(portal, "DB_FILE", root / "test.sqlite"))
        self.client = portal.app.test_client()
        ts = "2026-12-01"
        with portal.db_conn() as db:
            for name in ("Testfahrer", "Zweiter Fahrer"):
                db.execute(
                    "INSERT INTO drivers(name,username,password_hash,password_plain,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                    (name, name, generate_password_hash("local-test-only", method="pbkdf2:sha256:1000"), "local-test-only", ts, ts),
                )
            for yr, mo, did, hours, payroll, previous, latest, diff in (
                (2026, 11, 1, 142.5, 135, 10, 17.5, 7.5),
                (2026, 10, 1, 983, 981, 10, 12, 2),
                (2025, 12, 1, 120, 115, 3, 8, 5),
                (2026, 11, 2, 777, 770, 3, 10, 7),
            ):
                db.execute(
                    """INSERT INTO monthly_data(
                        driver_id,year,month,worked_hours,payroll_hours,previous_balance,new_balance,difference_hours,updated_at,admin_info
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (did, yr, mo, hours, payroll, previous, latest, diff, ts, "Nur Admin, nicht anzeigen"),
                )
            for yr, mo in ((2026, 11), (2025, 12)):
                portal.set_month_release(db, yr, mo, True)
            portal._portal_payroll_schema(db)
            raw = b"%PDF-1.4\nSynthetic fixture"
            for did, mo in ((1, 8), (2, 9)):
                db.execute(
                    "INSERT INTO portal_payroll_documents VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (did, 2026, mo, "test", did, str(did), "Test", hashlib.sha256(raw).hexdigest(),
                     base64.b64encode(raw).decode(), ts),
                )
            db.commit()

    def login(self, name="Testfahrer"):
        reply = self.client.post("/login", data={"username": name, "password": "local-test-only"}, follow_redirects=True)
        self.assertEqual(reply.status_code, 200)
        return reply

    def test_home_lists_only_own_visible_periods(self):
        reply = self.login()
        html = reply.get_data(as_text=True)
        for word in ("Monatsübersicht 2026", "Geleistete Stunden", "Stunden laut Abrechnung", "Differenz",
                     "Alter Stand", "Neuer Stand", "142,50", "135,00", "+7,50", "+10,00", "+17,50",
                     "Die Stundenübersicht ist noch nicht verfügbar.", "/jahr/2026/8/lohnabrechnung.pdf"):
            self.assertIn(word, html)
        self.assertNotIn("983,00", html)
        self.assertNotIn("777,00", html)
        self.assertNotIn("Nur Admin, nicht anzeigen", html)
        self.assertNotIn("/jahr/2026/9/lohnabrechnung.pdf", html)
        self.assertIn("no-store", reply.headers.get("Cache-Control", ""))

    def test_year_picker_and_old_bookmarks(self):
        self.login()
        self.assertIn("Monatsübersicht 2025", self.client.get("/jahre?jahr=2025").get_data(as_text=True))
        self.assertEqual(self.client.get("/jahr/2025").location, "/jahre?jahr=2025")
        self.assertEqual(self.client.get("/jahr/2026/11").location, "/jahre?jahr=2026#monat-11")
        self.assertEqual(self.client.get("/jahr/2026/10").status_code, 404)
        self.assertEqual(self.client.get("/jahr/2026/9").status_code, 404)

    def test_group_hours_stay_shared_but_payroll_remains_individual(self):
        with portal.db_conn() as db:
            group_id = db.execute(
                "INSERT INTO driver_groups(name,created_at,updated_at) VALUES(?,?,?)",
                ("Testgruppe", "2026-12-01", "2026-12-01"),
            ).lastrowid
            for did in (1, 2):
                db.execute("INSERT INTO driver_group_members(group_id,driver_id) VALUES(?,?)", (group_id, did))
            db.commit()
        html = self.login().get_data(as_text=True)
        self.assertIn("919,50", html)
        self.assertIn("/jahr/2026/8/lohnabrechnung.pdf", html)
        self.assertNotIn("/jahr/2026/9/lohnabrechnung.pdf", html)
        self.assertEqual(self.client.get("/jahr/2026/9/lohnabrechnung.pdf").status_code, 404)

    def test_pdfs_require_auth_and_matching_period(self):
        self.assertEqual(self.client.get("/jahre").status_code, 302)
        self.assertEqual(self.client.get("/jahr/2026/8/lohnabrechnung.pdf").status_code, 302)
        self.login()
        self.assertEqual(self.client.get("/jahr/2026/9/lohnabrechnung.pdf").status_code, 404)
        self.assertEqual(self.client.get("/jahr/2026/10/stundenuebersicht.pdf").status_code, 404)
        self.assertEqual(self.client.get("/jahr/2026/8/stundenuebersicht.pdf").status_code, 404)
        for path in ("/jahr/2026/8/lohnabrechnung.pdf", "/jahr/2026/11/stundenuebersicht.pdf"):
            result = self.client.get(path, follow_redirects=True)
            self.assertEqual(result.status_code, 200)
            self.assertTrue(result.get_data().startswith(b"%PDF-"))
            result.close()


if __name__ == "__main__":
    unittest.main()
