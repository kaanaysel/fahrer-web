"""Synthetic tests only. Never commit payroll documents or real employee data."""
import calendar
from datetime import date
from io import BytesIO
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from flask import Flask, abort, request
from reportlab.pdfgen import canvas
from payroll_audit import AuditError, compare, decimal_de, parse_shiftbase, parse_datev, seconds
from payroll_audit_web import register


def pdf(lines_by_page):
    output=BytesIO()
    c=canvas.Canvas(output,pagesize=(1000,900))
    for lines in lines_by_page:
        c.setFont("Courier",10)
        for i,line in enumerate(lines):
            c.drawString(20,870-i*20,line)
        c.showPage()
    c.save()
    return output.getvalue()


def sample_shift(name="Test Person"):
    daily=["Arbeitszeitnachweis 01.02.2026 - 28.02.2026",f"01 {name} 01.01.1980 Die Taxizentrale",
           "Insgesamt gearbeitet","Stunden Schichten Pausen Abwesenheiten"]
    for day in range(1,29):
        wd=("Mo","Di","Mi","Do","Fr","Sa","So")[date(2026,2,day).weekday()]
        v={1:"7S 30M Tagesdienst 06:00 - 14:00 (7S 30M)",2:"- Krank. Ganzer Tag. (6S 30M)",
           3:"- Urlaub. Ganzer Tag. (5S 0M)",4:"- Urlaub. Ganzer Tag. (0S 0M)"}.get(day,"-")
        daily.append(f"{wd} {day:02d} {v}")
    daily.append("Summe: 7S 30M 11S 30M")
    return pdf([daily,["Arbeitsstunden","Gearbeitet: 7S 30M","Abwesenheiten","gebraucht: 11S 30M",f"Datum 01 {name} 01.01.1980"]])


def sample_payroll():
    return pdf([["Abrechnung der Brutto/Netto-Bezüge für Februar 2026",
        "Personal-Nr. Geburtsdatum","00001 010180","*Pers.-Nr. 00001*","Test Person","Testweg 1","12345 Teststadt",
        "Brutto-Bezüge","Lohnart Bezeichnung Einheit Menge Faktor Prozentsatz St SV GB Betrag",
        "1000 Stundenlohn                    Std   7,50   14,00       L L J       105,00",
        "1650 Lohnfortzahlung, Std.          Std   6,00   14,00       L L J        84,00",
        "1600 Urlaubslohn, Std               Std   5,00   14,00       L L J        70,00",
        "Gesamt-Brutto","Steuer/Sozialversicherung                                   259,00"]])


def classify(text):
    return "payslip" if "Abrechnung der Brutto/Netto-Bezüge" in text else "unknown"


def identity(page):
    return "Test Person","00001"


def source(values=None, name="Test Person"):
    return {"people":[{"name":name,"birth":"","page":1,"values":values or {"work":5400,"sick":1800,"vacation":0},
             "absences":[],"issues":[],"notes":[]}],"issues":[],"manifest":[]}


def payroll(values=None, name="Test Person", category="work"):
    return {"people":[{"name":name,"number":"00001","page":1,
             "values":values or {"work":5400,"sick":1800,"vacation":0},
             "items":[{"category":category,"rate_cents":1400,"amount_cents":2100}],
             "exception_days":[],"issues":[],"notes":[]}],"issues":[],"manifest":[]}


class AuditTests(unittest.TestCase):
    def test_exact_time_and_money(self):
        self.assertEqual(seconds("122S 18M"),int(decimal_de("122,30")*3600))
        self.assertEqual(seconds("192S 45M"),int(decimal_de("192,75")*3600))
        self.assertEqual(decimal_de("1.234,56-"),-decimal_de("1.234,56"))
        with self.assertRaises(AuditError): seconds("5S 60M")

    def test_match_and_separate_categories(self):
        self.assertEqual(compare(source(),payroll())[0]["status"],"MATCH")
        result=compare(source(),payroll({"work":7200,"sick":0,"vacation":0}))[0]
        self.assertEqual(result["status"],"DIFFERENCE")
        self.assertEqual([v["difference"] for v in result["values"]],[1800,-1800,0])
        self.assertEqual(result["values"][0]["cents"],700)

    def test_unknown_not_zero_and_fixed_salary(self):
        r=compare(source({"work":5400,"sick":None,"vacation":None}),payroll())[0]
        self.assertEqual(r["status"],"REVIEW_REQUIRED")
        self.assertIsNone(r["values"][1]["difference"])
        self.assertEqual(compare(source(),payroll(category="salary"))[0]["status"],"FIXED_SALARY")

    def test_fuzzy_requires_confirmation(self):
        s,p=source(name="Test Other Person"),payroll()
        r=compare(s,p)
        self.assertEqual(len(r),2)
        self.assertIsNone(r[0]["pay_page"])
        self.assertEqual(compare(s,p,{1:1})[0]["status"],"MATCH")

    def test_bad_extraction_is_not_green(self):
        p=payroll()
        p["people"][0]["issues"]=["unreadable"]
        r=compare(source(),p)[0]
        self.assertEqual(r["status"],"REVIEW_REQUIRED")
        self.assertIsNone(r["values"][0]["actual"])

    def test_real_pdf_text_layer_synthetic_data(self):
        s=parse_shiftbase(sample_shift(),2026,2)
        self.assertEqual(s["people"][0]["issues"],[])
        self.assertEqual(s["people"][0]["values"],{"work":27000,"sick":23400,"vacation":18000})
        self.assertEqual(len(s["people"][0]["absences"]),3)
        p=parse_datev(sample_payroll(),2026,2,identity,classify)
        self.assertEqual(p["people"][0]["issues"],[])
        self.assertEqual(p["people"][0]["values"],{"work":27000,"sick":21600,"vacation":18000})
        r=compare(s,p)[0]
        self.assertEqual(r["status"],"DIFFERENCE")
        self.assertEqual(r["values"][1]["cents"],-700)
        with self.assertRaises(AuditError):
            parse_shiftbase(sample_shift(),2026,3)

    def test_documented_sick_exception(self):
        s=source({"work":5400,"sick":28800,"vacation":0})
        s["people"][0]["absences"]=[{"day":5,"category":"sick","seconds":28800}]
        p=payroll({"work":5400,"sick":0,"vacation":0})
        p["people"][0]["exception_days"]=[5]
        r=compare(s,p)[0]
        self.assertEqual(r["status"],"EXPLAINED_DIFFERENCE")
        self.assertEqual(r["values"][1]["recorded"],28800)
        self.assertEqual(r["values"][1]["expected"],0)


class WebTests(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory()
        self.path=Path(self.directory.name)/"test.sqlite"
        def db():
            conn=sqlite3.connect(self.path)
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            return conn
        app=Flask(__name__)
        app.secret_key="synthetic-test-only"
        app.testing=True
        from functools import wraps
        def admin(fn):
            @wraps(fn)
            def wrapped(*args,**kwargs):
                if request.headers.get("X-Test-Admin")!="yes":
                    abort(403)
                return fn(*args,**kwargs)
            return wrapped
        def csrf(form):
            if form.get("csrf_token")!="test":
                abort(403)
        register(app,admin,lambda title,body,active:body,db,lambda:"test",csrf,lambda r:r,identity,classify)
        self.client=app.test_client()
        self.header={"X-Test-Admin":"yes"}

    def tearDown(self):
        self.directory.cleanup()

    def test_authorization_and_pdf_upload_history_export(self):
        home="/admin/lohnabrechnungspruefung"
        self.assertEqual(self.client.get(home).status_code,403)
        self.assertEqual(self.client.get(home,headers=self.header).status_code,200)
        self.assertEqual(self.client.post(home,headers=self.header,data={}).status_code,403)
        r=self.client.post(home,headers=self.header,data={"csrf_token":"test","year":"2026","month":"2","mode":"pdf",
            "shiftbase_pdf":(BytesIO(sample_shift()),"shift.pdf"),"payroll_pdf":(BytesIO(sample_payroll()),"datev.pdf")})
        self.assertEqual(r.status_code,302)
        result=self.client.get(r.location,headers=self.header)
        self.assertEqual(result.status_code,200)
        self.assertIn("Test Person",result.get_data(as_text=True))
        self.assertIn("Abweichung",result.get_data(as_text=True))
        self.assertIn("Plus/Minus Cloud",result.get_data(as_text=True))
        self.assertIn("DATEV",result.get_data(as_text=True))
        self.assertNotIn("Prüfdetails",result.get_data(as_text=True))
        self.assertEqual(self.client.get(r.location).status_code,403)
        exported=self.client.get(r.location+"/export.xlsx",headers=self.header)
        self.assertEqual(exported.status_code,200)
        self.assertTrue(exported.data.startswith(b"PK"))



    def test_manual_mapping_is_explicit_and_run_specific(self):
        home="/admin/lohnabrechnungspruefung"
        def start():
            return self.client.post(home,headers=self.header,data={"csrf_token":"test","year":"2026","month":"2",
                "mode":"pdf","shiftbase_pdf":(BytesIO(sample_shift("Test Other Person")),"shift.pdf"),
                "payroll_pdf":(BytesIO(sample_payroll()),"datev.pdf")})
        r=start()
        self.assertEqual(r.status_code,302)
        denied=self.client.post(r.location+"/review",headers=self.header,data={"csrf_token":"test","revision":"0",
            "action":"map","source":"1","target":"1"})
        self.assertEqual(denied.status_code,422)
        assigned=self.client.post(r.location+"/review",headers=self.header,data={"csrf_token":"test","revision":"0",
            "action":"map","source":"1","target":"1","confirm":"yes","remember":"yes"})
        self.assertEqual(assigned.status_code,302)
        assigned_html=self.client.get(assigned.location,headers=self.header).get_data(as_text=True)
        self.assertIn("DATEV: Test Person",assigned_html)
        repeated=start()
        self.assertEqual(repeated.status_code,302)
        html=self.client.get(repeated.location,headers=self.header).get_data(as_text=True)
        self.assertIn("Test Other Person",html)
        self.assertNotIn("DATEV: Test Person",html)
        self.assertIn("Mitarbeiterzuordnung",html)


class ExistingAppTests(unittest.TestCase):
    def test_existing_app_navigation_upload_and_cloud_data_unchanged(self):
        import importlib
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"PORTAL_DATA_DIR":directory, "DATABASE_URL":os.environ.get("PAYROLL_AUDIT_TEST_DATABASE_URL",""),
                    "PORTAL_SECRET_KEY":"synthetic-test-secret","ADMIN_PASSWORD":"synthetic-test-password"}):
                module=importlib.import_module("cloud_plus_minus_webapp")
                app=module.app
                app.testing=True
                client=app.test_client()
                home="/admin/lohnabrechnungspruefung"
                self.assertEqual(client.get(home).status_code,302)
                with client.session_transaction() as session:
                    session["admin_ok"]=True
                    session["shiftbase_csrf"]="synthetic-csrf"
                first=client.get(home)
                self.assertEqual(first.status_code,200)
                self.assertIn("Lohnabrechnungsprüfung",first.get_data(as_text=True))
                self.assertIn("no-store",first.headers.get("Cache-Control",""))
                with module.db_conn() as conn:
                    now=module.now_iso()
                    cursor=conn.execute("""INSERT INTO drivers(name,username,password_hash,created_at,updated_at)
                        VALUES (?,?,?,?,?)""",("Test Person","synthetic-audit","unused",now,now))
                    did=cursor.lastrowid
                    conn.execute("""INSERT INTO monthly_data(driver_id,year,month,worked_hours,payroll_hours,updated_at)
                        VALUES (?,?,?,?,?,?)""",(did,2026,2,8,7.5,now))
                    conn.commit()
                with patch.object(module, "_shiftbase_config", return_value={"mock_dir":True}):
                    mapping=client.get("/admin/mitarbeiterzuordnung")
                    self.assertEqual(mapping.status_code,200)
                    self.assertIn("Test Person",mapping.get_data(as_text=True))
                    self.assertIn("DATEV",mapping.get_data(as_text=True))
                    self.assertIn("Alle Zuordnungen speichern",mapping.get_data(as_text=True))
                    self.assertNotIn("Identität bestätigt",mapping.get_data(as_text=True))
                mapping_url="/admin/mitarbeiterzuordnung"
                users=[{"id":"123456789","name":"Test Person"}]
                with patch.object(module, "_shiftbase_config", return_value={"mock_dir":False}), \
                     patch.object(module, "_shiftbase_get_all", return_value=users):
                    mapping=client.get(mapping_url)
                    self.assertEqual(mapping.status_code,200)
                    self.assertIn('value="123456789" selected',mapping.get_data(as_text=True))
                    # An invalid PDF in the same submission must not save Shiftbase either.
                    failed=client.post(mapping_url,data={"csrf_token":"synthetic-csrf",
                        f"sb_{did}":"123456789",f"pdf_{did}":"1"})
                    self.assertEqual(failed.status_code,302)
                    with module.db_conn() as conn:
                        self.assertNotIn(did,module._sb_mapping(conn))
                    saved=client.post(mapping_url,data={"csrf_token":"synthetic-csrf",f"sb_{did}":"123456789"})
                    self.assertEqual(saved.status_code,302)
                    with module.db_conn() as conn:
                        self.assertEqual(module._sb_mapping(conn).get(did),"123456789")
                # A manually selected short/long first name must also work
                # through the real central mapping form and the monthly report.
                with module.db_conn() as conn:
                    now=module.now_iso()
                    short_id=conn.execute("""INSERT INTO drivers(name,username,password_hash,created_at,updated_at)
                        VALUES (?,?,?,?,?)""",("Alex Example","synthetic-short","unused",now,now)).lastrowid
                    conn.commit()
                variant_users=users+[{"id":"987654321","name":"Alexander Example"}]
                with patch.object(module, "_shiftbase_config", return_value={"mock_dir":False}), \
                     patch.object(module, "_shiftbase_get_all", return_value=variant_users):
                    page=client.get(mapping_url)
                    self.assertEqual(page.status_code,200)
                    self.assertNotIn('value="987654321" selected',page.get_data(as_text=True))
                    saved=client.post(mapping_url,data={"csrf_token":"synthetic-csrf",f"sb_{short_id}":"987654321"})
                    self.assertEqual(saved.status_code,302)
                    with module.db_conn() as conn:
                        self.assertEqual(module._sb_mapping(conn).get(short_id),"987654321")
                        report=module._sb_report(conn,2026,2,variant_users,[],[])
                        result=next(row for row in report["results"] if row["driver_id"]==short_id)
                        self.assertEqual(result["shiftbase_name"],"Alexander Example")
                        self.assertFalse(any("Arbeitszeiten gesperrt" in note for note in result["notes"]))
                        conn.execute("DELETE FROM shiftbase_driver_map WHERE driver_id=?",(short_id,))
                        conn.execute("DELETE FROM drivers WHERE id=?",(short_id,))
                        conn.commit()
                # A historical spelling must never block a corrected current identity.
                batch_id="a"*32
                with module.db_conn() as conn:
                    module._sbpay_schema(conn)
                    module._portal_payroll_schema(conn)
                    now=module.now_iso()
                    conn.execute("INSERT INTO shiftbase_payroll_batches(id,year,month,page_count,source_sha256,created_at) VALUES(?,?,?,?,?,?)",
                                 (batch_id,2026,2,1,"synthetic-current",now))
                    conn.execute("""INSERT INTO shiftbase_payroll_pages(batch_id,page_no,employee_name,personal_no,source_pages,file_pages,relative_path,page_sha256)
                                    VALUES(?,?,?,?,?,?,?,?)""",
                                 (batch_id,1,"Test Person","00001","[1]",1,"synthetic","synthetic-hash"))
                    conn.execute("""INSERT INTO portal_payroll_assignments(batch_id,page_no,driver_id,cloud_name_key,pdf_name_key,personal_no,page_sha256,confirmed_at)
                                    VALUES(?,?,?,?,?,?,?,?)""",
                                 ("b"*32,1,did,"test person","test old person","00001","old-hash",now))
                    conn.commit()
                with patch.object(module, "_shiftbase_config", return_value={"mock_dir":True}), \
                     patch.object(module, "_portal_payroll_verified_content", return_value=b"synthetic"):
                    saved=client.post(mapping_url,data={"csrf_token":"synthetic-csrf","batch_id":batch_id,f"pdf_{did}":"1"})
                    self.assertEqual(saved.status_code,302)
                    with module.db_conn() as conn:
                        self.assertEqual(module._employee_pdf_identities(conn)[did]["pdf_name_key"],"test person")
                        self.assertEqual(conn.execute("SELECT pdf_name_key FROM portal_payroll_assignments WHERE batch_id=?",("b"*32,)).fetchone()["pdf_name_key"],"test old person")
                        batch,rows=module._sbpay_batch_data(conn,batch_id)
                        self.assertEqual(module._portal_payroll_match(conn,batch,rows)[0]["status"],"ready")
                        # A conflicting stale page assignment must not take precedence.
                        conn.execute("""INSERT INTO portal_payroll_assignments(batch_id,page_no,driver_id,cloud_name_key,pdf_name_key,personal_no,page_sha256,confirmed_at)
                                        VALUES(?,?,?,?,?,?,?,?)""",
                                     (batch_id,1,did,"test person","test old person","00001","old-hash",module.now_iso()))
                        self.assertEqual(module._portal_payroll_match(conn,batch,rows)[0]["status"],"ready")
                        self.assertEqual(module._payroll_audit_existing_mappings(conn,source(),payroll(),2026,2),{1:1})
                        conn.commit()
                for mode in ("pdf","cloud"):
                    result=client.post(home,data={"csrf_token":"synthetic-csrf","year":"2026","month":"2","mode":mode,
                        "shiftbase_pdf":(BytesIO(sample_shift()),"shift.pdf"),
                        "payroll_pdf":(BytesIO(sample_payroll()),"datev.pdf")})
                    self.assertEqual(result.status_code,302,result.get_data(as_text=True)[:500])
                    page=client.get(result.location)
                    self.assertEqual(page.status_code,200)
                    self.assertIn("Test Person",page.get_data(as_text=True))
                    self.assertIn("Abweichung",page.get_data(as_text=True))
                    self.assertEqual(client.get(result.location+"/export.xlsx").status_code,200)
                # A review comment is a separate revision, never an edited payroll value.
                reviewed=client.post(result.location+"/review",data={"csrf_token":"synthetic-csrf","revision":"0",
                    "action":"comment","source":str(did),"pay_page":"1","comment":"Synthetic review",
                    "checked":"yes"})
                self.assertEqual(reviewed.status_code,302)
                reviewed_page=client.get(reviewed.location).get_data(as_text=True)
                self.assertIn("Synthetic review",reviewed_page)
                self.assertIn("Abweichung",reviewed_page)
                # With no verifiable absence source the cloud audit must not assume zero.
                result=client.post(home,data={"csrf_token":"synthetic-csrf","year":"2026","month":"2","mode":"cloud",
                        "payroll_pdf":(BytesIO(sample_payroll()),"datev.pdf")})
                self.assertEqual(result.status_code,302)
                self.assertIn("Keine pauschale Umrechnung",client.get(result.location).get_data(as_text=True))
                with module.db_conn() as conn:
                    row=conn.execute("SELECT worked_hours,payroll_hours FROM monthly_data WHERE driver_id=?",(did,)).fetchone()
                    self.assertEqual((row["worked_hours"],row["payroll_hours"]),(8,7.5))
                    self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM portal_payroll_documents").fetchone()["n"],0)


class ShiftbaseMappingDiagnosticsTests(unittest.TestCase):
    def test_exact_identity_and_precise_failure_reasons(self):
        import importlib
        from unittest.mock import patch
        module=importlib.import_module("cloud_plus_minus_webapp")
        conn=sqlite3.connect(":memory:")
        conn.row_factory=sqlite3.Row
        try:
            conn.execute("CREATE TABLE drivers(id INTEGER,name TEXT,is_active INTEGER,is_disposition INTEGER)")
            conn.execute("INSERT INTO drivers VALUES(1,'Test Person',1,0)")
            def user(uid,name):
                return {"User":{"id":uid,"name":name}}
            def verify(users):
                module._sb_verify_mapping_updates(conn,{1:"101"},{1:"101"},live_users=users)
            with patch.object(module,"_shiftbase_config",return_value={"mock_dir":""}):
                verify([user(101,"09 Test Person")])
                self.assertEqual(module._sb_user_display({"firstName":" Test ","lastName":"Person"}),"Test Person")
                verify([{"User":{"id":101,"firstName":"Test","lastName":"Person"}}])
                with self.assertRaisesRegex(ValueError,"Namen stimmen nicht überein"):
                    verify([user(101,"Other Person")])
                with self.assertRaisesRegex(ValueError,"Shiftbase-ID kommt.*mehrfach"):
                    verify([user(101,"Test Person"),user(101,"Test Person")])
                with self.assertRaisesRegex(ValueError,"Name kommt in Shiftbase mehrfach"):
                    verify([user(101,"Test Person"),user(102,"Test Person")])
                with self.assertRaisesRegex(ValueError,"aktuelle.*Benutzerliste"):
                    verify([user(102,"Test Person")])
                with self.assertRaisesRegex(ValueError,"&lt;"):
                    verify([user(101,"<Other> Person")])
                conn.execute("INSERT INTO drivers VALUES(2,'Test Person',1,0)")
                with self.assertRaisesRegex(ValueError,"Cloud-Name kommt mehrfach"):
                    verify([user(101,"Test Person")])
        finally:
            conn.close()


    def test_selected_alex_alexander_variant_and_duplicate_protection(self):
        import importlib
        from unittest.mock import patch
        module=importlib.import_module("cloud_plus_minus_webapp")
        conn=sqlite3.connect(":memory:")
        conn.row_factory=sqlite3.Row
        try:
            conn.execute("CREATE TABLE drivers(id INTEGER,name TEXT,is_active INTEGER,is_disposition INTEGER)")
            conn.execute("INSERT INTO drivers VALUES(1,'Alex Example',1,0)")
            def user(uid,name):
                return {"User":{"id":uid,"name":name}}
            def verify(users, uid="101"):
                module._sb_verify_mapping_updates(conn,{1:uid},{1:uid},live_users=users)
            local=[{"id":1,"name":"Alex Example"}]
            users=[user(101,"Alexander Example")]
            with patch.object(module,"_shiftbase_config",return_value={"mock_dir":""}):
                verify(users)
                self.assertEqual(module._sb_payroll_verified_drivers(local,local,{1:"101"},users),{1:"101"})
                self.assertEqual(module._sb_payroll_verified_drivers(local,local,{},users),{})
                with self.assertRaisesRegex(ValueError,"Namen stimmen nicht überein"):
                    verify([user(101,"Alexander Other")])
                with self.assertRaisesRegex(ValueError,"Namen stimmen nicht überein"):
                    verify([user(101,"Alexandra Example")])
                with self.assertRaisesRegex(ValueError,"Namensvariante ist nicht eindeutig"):
                    verify(users+[user(102,"Alex Example")])
                with self.assertRaisesRegex(ValueError,"Shiftbase-ID kommt.*mehrfach"):
                    verify(users+users)
                self.assertEqual(module._sb_payroll_verified_drivers(local,local,{1:"101"},users+[user(102,"Alex Example")]),{})
                with self.assertRaisesRegex(ValueError,"Shiftbase-ID mehrfach vergeben"):
                    module._sb_verify_mapping_updates(conn,{1:"101"},{1:"101",2:"101"},live_users=users)
                conn.execute("INSERT INTO drivers VALUES(2,'Alexander Example',1,0)")
                with self.assertRaisesRegex(ValueError,"Namensvariante ist nicht eindeutig"):
                    verify(users)
                # The confidential PDF delivery still requires its separate exact live identity.
                with patch.object(module,"_sbpay_cached_users",return_value=users):
                    with self.assertRaises(module.ShiftbaseIntegrationError):
                        module._sbpay_assert_shiftbase_recipient("101","Alex Example")
        finally:
            conn.close()


if __name__=="__main__":
    unittest.main()
