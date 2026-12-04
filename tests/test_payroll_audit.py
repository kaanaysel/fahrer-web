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


def sample_shift():
    daily=["Arbeitszeitnachweis 01.02.2026 - 28.02.2026","01 Test Person 01.01.1980 Die Taxizentrale",
           "Insgesamt gearbeitet","Stunden Schichten Pausen Abwesenheiten"]
    for day in range(1,29):
        wd=("Mo","Di","Mi","Do","Fr","Sa","So")[date(2026,2,day).weekday()]
        v={1:"7S 30M Tagesdienst 06:00 - 14:00 (7S 30M)",2:"- Krank. Ganzer Tag. (6S 30M)",
           3:"- Urlaub. Ganzer Tag. (5S 0M)",4:"- Urlaub. Ganzer Tag. (0S 0M)"}.get(day,"-")
        daily.append(f"{wd} {day:02d} {v}")
    daily.append("Summe: 7S 30M 11S 30M")
    return pdf([daily,["Arbeitsstunden","Gearbeitet: 7S 30M","Abwesenheiten","gebraucht: 11S 30M","Datum 01 Test Person 01.01.1980"]])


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
        self.assertEqual(self.client.get(r.location).status_code,403)
        exported=self.client.get(r.location+"/export.xlsx",headers=self.header)
        self.assertEqual(exported.status_code,200)
        self.assertTrue(exported.data.startswith(b"PK"))


if __name__=="__main__":
    unittest.main()
