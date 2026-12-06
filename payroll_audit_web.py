"""Admin-only payroll audit integration for the existing Plus/Minus Flask app."""
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import re
import secrets

from flask import abort, flash, make_response, redirect, render_template_string, request, send_file, url_for
from payroll_audit import AuditError, CATEGORIES, MONTHS, VERSION, compare, key, parse_datev, parse_shiftbase

STATUS = {
    "MATCH": "Stunden stimmen überein",
    "DIFFERENCE": "Abweichung",
    "EXPLAINED_DIFFERENCE": "Dokumentierte Ausnahme",
    "REVIEW_REQUIRED": "Manuell prüfen",
    "FIXED_SALARY": "Festgehalt",
    "MISSING_PAYROLL": "Lohnabrechnung fehlt",
    "MISSING_TIMESHEET": "Arbeitszeitnachweis fehlt",
    "NO_ACTIVITY": "Keine erfasste Aktivität",
}
LABEL = {"work":"Arbeit","sick":"Krank","vacation":"Urlaub"}
RED = {"DIFFERENCE","MISSING_PAYROLL"}
GREEN = {"MATCH","EXPLAINED_DIFFERENCE"}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def schema(conn):
    # Portable SQL: same database/connection adapter as the existing application.
    conn.execute("""CREATE TABLE IF NOT EXISTS payroll_audit_runs (
        id TEXT PRIMARY KEY, year INTEGER NOT NULL, month INTEGER NOT NULL,
        mode TEXT NOT NULL, created_at TEXT NOT NULL, parser_version TEXT NOT NULL,
        source_hash TEXT NOT NULL, payroll_hash TEXT NOT NULL,
        source_json TEXT NOT NULL, payroll_json TEXT NOT NULL,
        mappings_json TEXT NOT NULL, results_json TEXT NOT NULL,
        original_results_json TEXT NOT NULL, review_json TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS payroll_audit_mappings (
        source_key TEXT PRIMARY KEY, payroll_number TEXT NOT NULL,
        payroll_name_key TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS payroll_audit_events (
        id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES payroll_audit_runs(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL, action TEXT NOT NULL, revision INTEGER NOT NULL,
        snapshot_json TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS payroll_audit_runs_period ON payroll_audit_runs(year,month)")


def dump(value):
    return json.dumps(value,ensure_ascii=False,separators=(",",":"))


def source_key(person):
    if person.get("driver_id") is not None:
        return "driver:"+str(person["driver_id"])+":"+sha256(key(person["name"]).encode()).hexdigest()
    # Do not assume a sort prefix is a personnel number. Bind remembered
    # mapping to an exact source name and available birth-date evidence.
    identity=person.get("birth") or person.get("source_identity")
    if not identity:
        return None
    return "pdf:"+sha256((key(person["name"])+"|"+identity).encode()).hexdigest()


def remembered_mappings(conn, source, payroll):
    saved={r["source_key"]:dict(r) for r in conn.execute("SELECT * FROM payroll_audit_mappings").fetchall()}
    result={}
    for s in source["people"]:
        a=saved.get(source_key(s))
        if not a:
            continue
        found=[p for p in payroll["people"] if p["number"]==a["payroll_number"] and key(p["name"])==a["payroll_name_key"]]
        if len(found)==1:
            result[s["page"]]=found[0]["page"]
    counts=Counter(result.values())
    return {k:v for k,v in result.items() if counts[v]==1}


def format_hours(value):
    if value is None:
        return "—"
    result=Decimal(value)/Decimal(3600)
    # Display exact seconds separately for any nonterminating decimal result.
    return ("%.2f"%result).replace(".",",")


def format_money(value):
    return "—" if value is None else ("%.2f €"%(Decimal(value)/100)).replace(".",",")


def upload(name, required=True):
    item=request.files.get(name)
    if not item or not item.filename:
        if required:
            raise AuditError("Bitte beide benötigten Dokumente auswählen.")
        return None
    if not item.filename.lower().endswith(".pdf"):
        raise AuditError("Bitte eine digitale PDF-Datei auswählen.")
    data=item.stream.read(25*1024*1024+1)
    if len(data)>25*1024*1024 or not data.startswith(b"%PDF-"):
        raise AuditError("Ungültige PDF-Datei oder Datei größer als 25 MB.")
    return data


def cloud_source(conn, year, month, verified_pdf=None):
    rows=conn.execute("""SELECT d.id,d.name,d.is_active,d.is_disposition,
       m.id AS month_id,m.worked_hours,m.payroll_hours,m.sick_days,m.vacation_days
       FROM drivers d LEFT JOIN monthly_data m
       ON d.id=m.driver_id AND m.year=? AND m.month=?
       WHERE (d.is_active=1 OR m.id IS NOT NULL) AND COALESCE(d.is_disposition,0)=0
       ORDER BY d.id""",(year,month)).fetchall()
    people=[]
    names=Counter(key(r["name"]) for r in rows)
    pdf_people=verified_pdf["people"] if verified_pdf else []
    for row in rows:
        def from_hours(value):
            if value is None:
                return None
            value=Decimal(str(value))*3600
            return int(value.quantize(Decimal("1")))
        worked=from_hours(row["worked_hours"])
        approved=from_hours(row["payroll_hours"])
        p={"name":row["name"],"birth":"","driver_id":int(row["id"]),"page":int(row["id"]),
           "summary_page":None,"cloud":True,"daily":{},"absences":[],"issues":[],
           "notes":[],"worked":worked,"values":{"work":approved,"sick":None,"vacation":None},
           "cloud_sick_days":row["sick_days"] or "","cloud_vacation_days":row["vacation_days"] or ""}
        if row["month_id"] is None:
            p["notes"].append("Kein Cloud-Monatsdatensatz vorhanden.")
        elif worked!=approved:
            p["notes"].append("Cloud: geleistete und zur Abrechnung eingetragene Stunden unterscheiden sich; geprüft werden eingetragene Stunden.")
        matching=[s for s in pdf_people if key(s["name"])==key(p["name"]) and not s["issues"]]
        if len(matching)==1 and names[key(p["name"])]==1 and not verified_pdf["issues"]:
            s=matching[0]
            p["values"].update({c:s["values"][c] for c in ("sick","vacation")})
            p["absences"]=s["absences"]
            p["absence_pdf_page"]=s["page"]
            p["birth"]=s["birth"]
            p["notes"].extend(s["notes"])
        else:
            p["notes"].append("Krankheits-/Urlaubsstunden fehlen als verifizierte Tageswerte. Keine pauschale Umrechnung aus Tagen.")
        people.append(p)
    issues=list(verified_pdf["issues"]) if verified_pdf else []
    return {"people":people,"issues":issues,"manifest":verified_pdf["manifest"] if verified_pdf else []}


def register(app, admin_required, base_page, db_conn, csrf_token, csrf_check, no_cache, identity, document_type, known_mappings=None):
    """Register routes after the existing Flask application has been initialized."""
    def page(body, code=200):
        return no_cache(make_response(base_page("Lohnabrechnungsprüfung",body,"payroll_audit"),code))

    def load(run_id):
        if not re.fullmatch(r"[a-f0-9]{32}",run_id):
            abort(404)
        with db_conn() as conn:
            schema(conn)
            row=conn.execute("SELECT * FROM payroll_audit_runs WHERE id=?",(run_id,)).fetchone()
        if not row:
            abort(404)
        return dict(row)

    def decode(run):
        return tuple(json.loads(run[k]) for k in ("source_json","payroll_json","mappings_json","results_json","review_json"))

    def render_run(run, error=None):
        source,payroll,mappings,results,reviews=decode(run)
        counts=Counter(r["status"] for r in results)
        money=[v["cents"] for r in results for v in r["values"] if v["cents"] is not None]
        body=render_template_string(RESULTS,run=run,timesheets=source,payroll=payroll,results=results,
            reviews=reviews,counts=counts,labels=LABEL,status=STATUS,red=RED,green=GREEN,
            h=format_hours,m=format_money,token=csrf_token(),error=error,
            plus=sum(x for x in money if x>0),minus=sum(x for x in money if x<0),
            sources={str(s["page"]):s for s in source["people"]},
            pays={str(p["page"]):p for p in payroll["people"]},
            str=str)
        return page(body,422 if error else 200)

    @app.route("/admin/lohnabrechnungspruefung",methods=["GET","POST"])
    @admin_required
    def admin_payroll_audit():
        if request.method=="POST":
            csrf_check(request.form)
            try:
                year=int(request.form.get("year",""))
                month=int(request.form.get("month",""))
                mode=request.form.get("mode")
                if not 2000<=year<=2100 or not 1<=month<=12 or mode not in ("pdf","cloud"):
                    raise AuditError("Ungültiger Abrechnungszeitraum oder Prüfmodus.")
                pay=upload("payroll_pdf")
                shift=upload("shiftbase_pdf",required=mode=="pdf")
                parsed=parse_shiftbase(shift,year,month) if shift else None
                payroll=parse_datev(pay,year,month,identity,document_type)
                with db_conn() as conn:
                    schema(conn)
                    source=parsed if mode=="pdf" else cloud_source(conn,year,month,parsed)
                    # Central/portal identities take precedence. Historical audit-only
                    # mappings remain a fallback for previously confirmed identities.
                    mappings=known_mappings(conn,source,payroll,year,month) if known_mappings else {}
                    for k,v in remembered_mappings(conn,source,payroll).items():
                        if k not in mappings and v not in mappings.values():
                            mappings[k]=v
                    results=compare(source,payroll,mappings)
                    run_id=secrets.token_hex(16)
                    conn.execute("""INSERT INTO payroll_audit_runs
                        (id,year,month,mode,created_at,parser_version,source_hash,payroll_hash,source_json,
                         payroll_json,mappings_json,results_json,original_results_json,review_json,revision)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (run_id,year,month,mode,now(),VERSION,sha256(shift).hexdigest() if shift else "",
                         sha256(pay).hexdigest(),dump(source),dump(payroll),dump(mappings),
                         dump(results),dump(results),"{}",0))
                    conn.commit()
                return redirect(url_for("admin_payroll_audit_result",run_id=run_id))
            except (AuditError,ValueError) as exc:
                # Do not print raw document text or library errors to the web/logs.
                flash(str(exc) if isinstance(exc,AuditError) else "PDF-Daten oder Zeitraum ungültig.","err")
            except Exception:
                flash("Prüfung konnte nicht sicher abgeschlossen werden. Bitte Original-PDFs und Serverkonfiguration prüfen.","err")
        with db_conn() as conn:
            schema(conn)
            runs=[dict(r) for r in conn.execute("""SELECT id,year,month,mode,created_at,parser_version,revision
                FROM payroll_audit_runs ORDER BY created_at DESC LIMIT 100""").fetchall()]
        today=datetime.now()
        return page(render_template_string(HOME,runs=runs,token=csrf_token(),year=today.year,month=today.month,months=MONTHS))

    @app.get("/admin/lohnabrechnungspruefung/<run_id>")
    @admin_required
    def admin_payroll_audit_result(run_id):
        return render_run(load(run_id))

    @app.post("/admin/lohnabrechnungspruefung/<run_id>/review")
    @admin_required
    def admin_payroll_audit_review(run_id):
        csrf_check(request.form)
        run=load(run_id)
        source,payroll,mappings,results,reviews=decode(run)
        try:
            revision=int(request.form.get("revision","-1"))
            if revision!=run["revision"]:
                raise AuditError("Dieser Prüfstand wurde inzwischen geändert. Bitte Seite neu laden.")
            action=request.form.get("action")
            source_id=int(request.form.get("source","0"))
            person=next((s for s in source["people"] if s["page"]==source_id),None)
            if action=="map":
                if person is None or request.form.get("confirm")!="yes":
                    raise AuditError("Bitte die Mitarbeiteridentität ausdrücklich bestätigen.")
                target=int(request.form.get("target","0"))
                p=next((p for p in payroll["people"] if p["page"]==target),None)
                if p is None or not p["number"] or p["issues"]:
                    raise AuditError("Nicht eindeutig lesbare DATEV-Abrechnung kann nicht zugeordnet werden.")
                if any(int(v)==target and int(k)!=source_id for k,v in mappings.items()):
                    raise AuditError("DATEV-Abrechnung ist bereits manuell zugeordnet.")
                if any(r["pay_page"]==target and r["shift_page"] not in (None,source_id) for r in results):
                    raise AuditError("DATEV-Abrechnung ist bereits einem anderen Mitarbeiter zugeordnet.")
                mappings[str(source_id)]=target
                new_results=compare(source,payroll,mappings)
                # A manual correction belongs to this run only. Permanent identities
                # are managed centrally, not in the audit history.
                remember=False
            elif action=="unmap":
                mappings.pop(str(source_id),None)
                new_results=compare(source,payroll,mappings)
                remember=False
            elif action=="comment":
                pay_id=int(request.form.get("pay_page","0"))
                row_key=str(source_id)+":"+str(pay_id)
                if not any((r["shift_page"] or 0)==source_id and (r["pay_page"] or 0)==pay_id for r in results):
                    raise AuditError("Prüfposition nicht gefunden.")
                comment=request.form.get("comment","").strip()
                if len(comment)>1000:
                    raise AuditError("Kommentar darf maximal 1000 Zeichen enthalten.")
                reviews[row_key]={"comment":comment,"checked":request.form.get("checked")=="yes","at":now()}
                new_results=results
                remember=False
            else:
                raise AuditError("Ungültige Aktion.")
            with db_conn() as conn:
                schema(conn)
                updated=conn.execute("""UPDATE payroll_audit_runs SET mappings_json=?,results_json=?,
                    review_json=?,revision=revision+1 WHERE id=? AND revision=?""",
                    (dump(mappings),dump(new_results),dump(reviews),run_id,revision))
                if updated.rowcount!=1:
                    raise AuditError("Dieser Prüfstand wurde inzwischen geändert.")
                conn.execute("""INSERT INTO payroll_audit_events(id,run_id,created_at,action,revision,snapshot_json)
                    VALUES (?,?,?,?,?,?)""",(secrets.token_hex(16),run_id,now(),action,revision,
                    dump({"mappings":json.loads(run["mappings_json"]),"results":results,"reviews":json.loads(run["review_json"])})))
                if remember:
                    conn.execute("""INSERT INTO payroll_audit_mappings(source_key,payroll_number,payroll_name_key,updated_at)
                        VALUES (?,?,?,?) ON CONFLICT(source_key) DO UPDATE SET
                        payroll_number=excluded.payroll_number,payroll_name_key=excluded.payroll_name_key,updated_at=excluded.updated_at""",
                        (source_key(person),p["number"],key(p["name"]),now()))
                conn.commit()
            return redirect(url_for("admin_payroll_audit_result",run_id=run_id))
        except (ValueError,AuditError) as exc:
            return render_run(load(run_id),str(exc) if isinstance(exc,AuditError) else "Ungültige Eingabe.")

    @app.get("/admin/lohnabrechnungspruefung/<run_id>/export.xlsx")
    @admin_required
    def admin_payroll_audit_export(run_id):
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
        from openpyxl.utils import get_column_letter
        run=load(run_id)
        source,payroll,mappings,results,reviews=decode(run)
        wb=Workbook()
        ws=wb.active
        ws.title="Prüfbericht"
        headers=["Mitarbeiter","DATEV Personalnummer","Status","Kategorie","Erfasste Stunden","Soll-Stunden","Ist-Stunden","Differenz Std.","Bruttoabweichung EUR","Shiftbase-Seite / Cloud-ID","DATEV-Seite","Hinweise","Manueller Kommentar"]
        ws.append(headers)
        only=request.args.get("only")=="differences"
        def safe(value):
            if isinstance(value,str) and value.startswith(("=","+","-","@","\t","\r")):
                return "'"+value
            return value
        def number(value,divisor):
            return None if value is None else float(Decimal(value)/divisor)
        for r in results:
            if only and r["status"] in GREEN|{"NO_ACTIVITY"}:
                continue
            review=reviews.get(str(r["shift_page"] or 0)+":"+str(r["pay_page"] or 0),{})
            for v in r["values"] or [{"category":"work","recorded":None,"expected":None,"actual":None,"difference":None,"cents":None}]:
                ws.append([safe(r["name"]),r["number"],STATUS[r["status"]],LABEL[v["category"]],
                    number(v["recorded"],3600),number(v["expected"],3600),number(v["actual"],3600),
                    number(v["difference"],3600),number(v["cents"],100),r["shift_page"],r["pay_page"],
                    safe("; ".join(r["notes"])),safe(review.get("comment",""))])
        for c in ws[1]:
            c.font=Font(color="FFFFFF",bold=True)
            c.fill=PatternFill("solid",fgColor="123E7C")
        for i,width in enumerate([28,20,28,14,18,16,16,16,22,24,16,75,45],1):
            ws.column_dimensions[get_column_letter(i)].width=width
        for row in ws.iter_rows(min_row=2,min_col=5,max_col=9):
            for c in row:
                c.number_format="0.00"
        ws.freeze_panes="E2"
        ws.auto_filter.ref=ws.dimensions
        meta=wb.create_sheet("Prüfinformationen")
        for row in (("Monat",f"{run['year']}-{run['month']:02d}"),("Parser",run["parser_version"]),
                    ("Revision",run["revision"]),("Prüfmodus",run["mode"]),("Hinweis","Abweichungen sind rechnerische Vergleichswerte, keine Rechtsprüfung.")):
            meta.append(row)
        for issue in source["issues"]+payroll["issues"]:
            meta.append(("Hinweis",safe(issue)))
        stream=BytesIO()
        wb.save(stream)
        stream.seek(0)
        return no_cache(send_file(stream,as_attachment=True,
            download_name="Lohnabrechnungspruefung-%d-%02d.xlsx"%(run["year"],run["month"]),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))


HOME="""<div class="card"><h2>Neue Lohnabrechnungsprüfung</h2>
<p>Lokale Prüfung ohne KI, OCR oder externe API. Es werden ausschließlich die angegebenen Daten verglichen. Lohnabrechnungsversand und Arbeitszeiten bleiben unverändert.</p><p><a class="btn" href="/admin/mitarbeiterzuordnung">Zentrale Mitarbeiterzuordnung</a></p>
<form method="post" enctype="multipart/form-data">
<input type="hidden" name="csrf_token" value="{{token}}">
<div class="grid grid-2"><label>Jahr <input name="year" type="number" min="2000" max="2100" value="{{year}}" required></label>
<label>Monat <select name="month">{% for name in months %}<option value="{{loop.index}}" {% if loop.index==month %}selected{% endif %}>{{name}}</option>{% endfor %}</select></label></div>
<p><label>Prüfmodus <select name="mode"><option value="pdf">Zwei Original-PDFs vergleichen</option><option value="cloud">Mit Cloud-Monatsdaten vergleichen</option></select></label></p>
<p><label>Shiftbase-Arbeitszeitnachweise (PDF) <input type="file" name="shiftbase_pdf" accept=".pdf,application/pdf"></label></p>
<p class="muted">Im Cloud-Modus optional: Der PDF-Nachweis kann exakte Krankheits-/Urlaubsstunden liefern. Ohne ihn sind diese Stunden nicht sicher prüfbar. Die zur Abrechnung eingetragenen Cloud-Stunden werden getrennt von geleisteten Stunden dargestellt.</p>
<p><label>DATEV-Lohnabrechnungen (PDF) <input type="file" name="payroll_pdf" accept=".pdf,application/pdf" required></label></p>
<p class="muted">Je Datei maximal 25 MB / 500 Seiten. Original-PDFs werden nicht gespeichert; nur für die Prüfung benötigte extrahierte Daten und Dateihashes bleiben in der geschützten Historie.</p>
<button class="btn primary" type="submit">Lohnabrechnungen prüfen</button>
</form></div>
<div class="card"><h2>Bisherige Prüfungen</h2><div class="table-wrap"><table><thead><tr><th>Monat</th><th>Modus</th><th>Erstellt</th><th>Revision</th><th></th></tr></thead><tbody>
{% for r in runs %}<tr><td>{{"%02d"|format(r.month)}}/{{r.year}}</td><td>{{r.mode}}</td><td>{{r.created_at}}</td><td>{{r.revision}}</td><td><a class="btn" href="{{url_for('admin_payroll_audit_result',run_id=r.id)}}">Öffnen</a></td></tr>{% else %}<tr><td colspan="5">Noch keine Prüfungen.</td></tr>{% endfor %}</tbody></table></div></div>"""


RESULTS="""<style>
.audit-actions{display:flex;flex-wrap:wrap;gap:8px}.audit-actions .btn{width:auto;flex:0 1 auto}
.audit-controls{display:flex;gap:16px;align-items:end;flex-wrap:wrap;margin:16px 0}
.audit-controls input[type=checkbox]{width:auto;margin:0}.audit-controls label:last-child{display:flex;align-items:center;gap:8px;padding:10px 0}
#audit-table{min-width:880px}#audit-table th,#audit-table td{vertical-align:top}
#audit-table tbody+tbody tr:first-child td{border-top:2px solid #cbd5e1}
#audit-table tbody[hidden]{display:none}#audit-table .audit-shift{background:#eef6ff}#audit-table .audit-cloud{background:#f1f5f9}#audit-table .audit-datev{background:#f0fdf4}
#audit-table .audit-notes{font-size:.85em;line-height:1.4;max-width:290px}#audit-table .audit-notes p{margin:0 0 6px}
#audit-table .audit-action{padding:10px 12px}#audit-table .audit-action form{display:inline-block;vertical-align:top;margin:4px 16px 8px 0;max-width:420px}
#audit-table .audit-action input[type=checkbox]{width:auto}#audit-table .audit-action textarea{min-height:44px}
</style><div class="card"><h2>Lohnabrechnungsprüfung {{ "%02d"|format(run.month) }}/{{run.year}}</h2>
<p><strong>Vergleich: {{'Shiftbase-PDF mit DATEV-Lohnabrechnung' if run.mode=='pdf' else 'Plus/Minus Cloud mit DATEV-Lohnabrechnung'}}</strong></p>
<p class="muted">Parser {{run.parser_version}} · Revision {{run.revision}} · {{run.created_at}}. Keine Lohnfreigabe. — bedeutet nicht verfügbar / nicht sicher prüfbar, nicht 0.</p>
{% if error %}<p class="neg">{{error}}</p>{% endif %}
<div class="grid grid-4"><div class="kpi">{{'Shiftbase-Mitarbeiter' if run.mode=='pdf' else 'Cloud-Mitarbeiter'}}<b>{{timesheets.people|length}}</b></div><div class="kpi">DATEV-Abrechnungen<b>{{payroll.people|length}}</b></div><div class="kpi">Übereinstimmungen<b>{{counts.MATCH+counts.EXPLAINED_DIFFERENCE}}</b></div><div class="kpi">Abweichungen / fehlende Abrechnung<b>{{counts.DIFFERENCE+counts.MISSING_PAYROLL}}</b></div></div>
<p>Weitere Ergebnisse: Manuell prüfen <strong>{{counts.REVIEW_REQUIRED}}</strong> · Festgehalt <strong>{{counts.FIXED_SALARY}}</strong> · Arbeitszeitnachweis fehlt <strong>{{counts.MISSING_TIMESHEET}}</strong> · Keine Aktivität <strong>{{counts.NO_ACTIVITY}}</strong></p>
<p>Rechnerisch zu viel abgerechnet: <strong>{{m(plus)}}</strong> · zu wenig abgerechnet: <strong>{{m(minus)}}</strong>. Nur eindeutig bezifferbare Abweichungen sind enthalten.</p>
<div class="audit-actions"><a class="btn" href="/admin/mitarbeiterzuordnung">Mitarbeiterzuordnung</a> <a class="btn" href="{{url_for('admin_payroll_audit')}}">Neue Prüfung / Historie</a> <a class="btn" href="{{url_for('admin_payroll_audit_export',run_id=run.id)}}">Excel vollständig</a> <a class="btn" href="{{url_for('admin_payroll_audit_export',run_id=run.id,only='differences')}}">Excel für Lohnbüro</a></div>
{% for issue in timesheets.issues+payroll.issues %}<p class="neg">{{issue}}</p>{% endfor %}
<details><summary>Verarbeitete PDF-Seiten</summary><p>Shiftbase: {{timesheets.manifest|length}} PDF-Seiten; DATEV: {{payroll.manifest|length}} PDF-Seiten.</p>
{% for doc in [timesheets,payroll] %}<p>{% for group in doc.manifest|groupby('type') %}{{group.grouper}}: {{group.list|length}} &nbsp; {% endfor %}</p>{% endfor %}</details></div>
<div class="card"><h2>Mitarbeiterübersicht</h2>
<p class="muted">Jede Datenquelle hat eine eigene Spalte. Im PDF-Modus wird Shiftbase mit DATEV verglichen. Im Cloud-Modus werden die Cloud-Abrechnungsstunden und, falls vorhanden, die verifizierten Shiftbase-Abwesenheitsstunden mit DATEV verglichen. Differenz = DATEV minus Vergleichswert; dokumentierte Ausnahmen werden berücksichtigt. Abwesenheitstage stammen aus der Arbeitszeitquelle, nicht aus DATEV.</p>
<div class="audit-controls"><label>Suche <input id="audit-search" placeholder="Mitarbeiter / Personalnummer"></label>
<label><input type="checkbox" id="audit-only"> Nur Auffälligkeiten</label></div>
<div class="table-wrap"><table id="audit-table"><thead><tr><th>Mitarbeiter / Status</th><th>Kategorie</th><th class="audit-shift">Shiftbase<br><small>PDF-Nachweis</small></th><th class="audit-cloud">Plus/Minus Cloud<br><small>Unsere Software</small></th><th class="audit-datev">DATEV<br><small>Lohnabrechnung</small></th><th>Vergleichswert<br><small>nach Ausnahmen</small></th><th>Differenz<br><small>DATEV − Vergleich</small></th><th>Hinweise</th></tr></thead>
{% for r in results %}{% set s=sources.get(str(r.shift_page)) %}{% set p=pays.get(str(r.pay_page)) %}{% set review=reviews.get(str(r.shift_page or 0)+':'+str(r.pay_page or 0),{}) %}
<tbody data-good="{{'yes' if r.status in green or r.status=='NO_ACTIVITY' else 'no'}}" data-person="{{r.name}} {{r.pay_name or ''}} {{r.number}}">
{% for c in ['work','sick','vacation'] %}{% set v=(r['values']|selectattr('category','equalto',c)|list|first) %}
<tr>{% if loop.first %}<td rowspan="3"><strong>{{r.name or 'Unbekannter Empfänger'}}</strong><br><span class="{{'neg' if r.status in red else 'pos' if r.status in green else 'muted'}}">{{status[r.status]}}</span><br>{% if r.number %}Pers.-Nr. {{r.number}}{% endif %}{% if r.pay_name and r.pay_name!=r.name %}<br>DATEV: {{r.pay_name}}{% endif %}{% if review.checked %}<br>Manuell geprüft{% endif %}</td>{% endif %}
<td><strong>{{labels[c]}}</strong></td>
<td class="audit-shift">{% if v and s and (not s.cloud or (c!='work' and s.absence_pdf_page)) %}{{h(v.recorded)}} h{% if c!='work' %}<br><small>{{s.absences|selectattr('category','equalto',c)|map(attribute='day')|unique|list|length}} Tage</small>{% endif %}{% else %}—{% endif %}</td>
<td class="audit-cloud">{% if s and s.cloud %}{% if c=='work' %}{{h(s['values']['work'])}} h Abrechnung<br><small>{{h(s.worked)}} h gearbeitet</small>{% elif c=='sick' %}{{s.cloud_sick_days or '—'}}{% else %}{{s.cloud_vacation_days or '—'}}{% endif %}{% else %}—{% endif %}</td>
<td class="audit-datev">{% if v and v.actual is not none %}{{h(v.actual)}} h{% else %}—{% endif %}</td>
<td>{% if v and v.expected is not none %}{{h(v.expected)}} h{% else %}—{% endif %}</td>
<td>{% if v and v.difference is not none %}<strong class="{{'neg' if v.difference else 'pos'}}">{{'+' if v.difference>0 else ''}}{{h(v.difference)}} h</strong>{% if v.cents is not none and v.cents!=0 %}<br>{{m(v.cents)}}{% endif %}{% else %}—{% endif %}</td>
{% if loop.first %}<td rowspan="3" class="audit-notes">{% for n in r.notes %}<p>{{n}}</p>{% endfor %}{% if review.comment %}<p><b>Kommentar:</b> {{review.comment}}</p>{% endif %}{% if not r.notes and not review.comment %}—{% endif %}</td>{% endif %}</tr>{% endfor %}
{% if r.status not in green or review.comment or review.checked %}<tr><td colspan="8" class="audit-action">{% if s and (not p or r.status=='REVIEW_REQUIRED') %}<form method="post" action="{{url_for('admin_payroll_audit_review',run_id=run.id)}}"><input type="hidden" name="csrf_token" value="{{token}}"><input type="hidden" name="revision" value="{{run.revision}}"><input type="hidden" name="action" value="map"><input type="hidden" name="source" value="{{s.page}}">
<p>Identität vor der Zuordnung prüfen.</p><select name="target" required><option value="">DATEV-Empfänger wählen</option>{% for c in r.candidates %}<option value="{{c.page}}">{{c.name}} · {{c.number}} (Vorschlag {{c.score}}%)</option>{% endfor %}<optgroup label="Alle DATEV-Abrechnungen">{% for x in payroll.people %}<option value="{{x.page}}">{{x.name}} · {{x.number}}</option>{% endfor %}</optgroup></select>
<p><label><input type="checkbox" name="confirm" value="yes" required> Identität anhand der Originalunterlagen bestätigt</label></p>
<p class="muted">Nur diese Prüfung korrigieren. Dauerhafte Zuordnungen unter <a href="/admin/mitarbeiterzuordnung">Mitarbeiterzuordnung</a> speichern.</p><button class="btn" type="submit">Für diese Prüfung zuordnen</button></form>{% endif %}
<details><summary>Kommentar / manuell geprüft</summary><form method="post" action="{{url_for('admin_payroll_audit_review',run_id=run.id)}}"><input type="hidden" name="csrf_token" value="{{token}}"><input type="hidden" name="revision" value="{{run.revision}}"><input type="hidden" name="action" value="comment"><input type="hidden" name="source" value="{{r.shift_page or 0}}"><input type="hidden" name="pay_page" value="{{r.pay_page or 0}}">
<p><label>Kommentar <textarea name="comment" maxlength="1000">{{review.comment or ''}}</textarea></label></p><p><label><input type="checkbox" name="checked" value="yes" {% if review.checked %}checked{% endif %}> Manuell geprüft (ändert keine Abweichung)</label></p><button class="btn" type="submit">Speichern</button></form></details>
</td></tr>{% endif %}</tbody>{% endfor %}</table></div></div>
<script>(function(){const search=document.getElementById('audit-search'),only=document.getElementById('audit-only');function filter(){const q=search.value.toLocaleLowerCase('de');document.querySelectorAll('#audit-table tbody').forEach(r=>{r.hidden=(only.checked&&r.dataset.good==='yes')||!r.dataset.person.toLocaleLowerCase('de').includes(q);});}search.addEventListener('input',filter);only.addEventListener('change',filter);})();</script>"""
