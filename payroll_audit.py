"""Deterministic, local payroll audit. No network calls or employee-specific rules."""
from calendar import monthrange
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from difflib import SequenceMatcher
from io import BytesIO
import re
import unicodedata

from pypdf import PdfReader

VERSION = "1.0"
CATEGORIES = ("work", "sick", "vacation")
WAGE_TYPES = {
    "1000": ("work", "Stundenlohn"),
    "2200": ("work", "Aushilfslohn, Std."),
    "1600": ("vacation", "Urlaubslohn, Std"),
    "1650": ("sick", "Lohnfortzahlung, Std."),
    "2201": ("amount", "Aushilfslohn, Betr."),
    "2000": ("salary", "Gehalt"),
    "2002": ("salary", "Geschäftsführergehalt"),
    "2020": ("salary", "Festlohn, gewerblich"),
    "2021": ("other", "Zuschl.f.Sonnt.-Feiert.u.Nacht"),
    "2480": ("other", "Sachbezug, st/sv-frei"),
    "2730": ("other", "Sachzuwend., p.St,sv-frei"),
    "3040": ("other", "Gehaltsverzicht, mtl."),
    "4720": ("other", "Betr.AV,Geh.vz.lfd,§3Nr.63EStG"),
    "5560": ("other", "Steuerbefreiung Aktivrente lfd"),
}
ABSENCE = {"Krank": "sick", "Urlaub": "vacation", "Krankengeld KK": "benefit",
           "Kindkrank": "child_sick", "FREI": "free"}
TIME = r"\d+\s*S\s*\d+\s*M"
NUMBER = r"-?(?:\d{1,3}(?:\.\d{3})+|\d+),\d{2}-?"
DAY = re.compile(r"^(Mo|Di|Mi|Do|Fr|Sa|So)\s+(\d{1,2})\s+("+TIME+r"|-)(?:\s+|$)(.*)")
ABS = re.compile(r"(?P<label>[\wÄÖÜäöüß ]+?)\.\s*(?P<part>Ganzer Tag|Halber Tag)\.\s*\((?P<time>"+TIME+r")\)")
HEADER = re.compile(r"Arbeitszeitnachweis\s+(\d{2}\.\d{2}\.\d{4})\s*[-–]\s*(\d{2}\.\d{2}\.\d{4})")
WAGE_ROW = re.compile(r"^\s*(\d{4})\s+(.+)$")
MONTHS = ("Januar","Februar","März","April","Mai","Juni","Juli","August","September","Oktober","November","Dezember")


class AuditError(ValueError):
    pass


def key(name):
    return " ".join(unicodedata.normalize("NFC", name or "").casefold().replace("–", "-").split())


def seconds(value):
    if value.strip() == "-":
        return 0
    m = re.fullmatch(r"(\d+)\s*S\s*(\d+)\s*M", value.strip())
    if not m or int(m[2]) >= 60:
        raise AuditError("Ungültiges Stunden-/Minutenformat.")
    return (int(m[1])*60 + int(m[2]))*60


def decimal_de(value):
    if not re.fullmatch(NUMBER, value):
        raise AuditError("Ungültiges DATEV-Zahlenformat.")
    negative = value.startswith("-") or value.endswith("-")
    n = Decimal(value.strip("-").replace(".", "").replace(",", "."))
    return -n if negative else n


def cents(value):
    return int((Decimal(value)*100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def pdf_pages(data):
    if not data.startswith(b"%PDF-") or len(data) > 25*1024*1024:
        raise AuditError("Nur digitale PDF-Dateien bis 25 MB je Datei sind zulässig.")
    try:
        reader = PdfReader(BytesIO(data), strict=False)
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 500:
            raise AuditError("Verschlüsselte PDF oder unzulässige Seitenzahl.")
        for page in reader.pages:
            if len(page.get_contents().get_data()) > 8*1024*1024:
                raise AuditError("PDF-Seite zu groß.")
        return reader.pages
    except AuditError:
        raise
    except Exception as exc:
        raise AuditError("PDF nicht zuverlässig lesbar.") from exc


def shift_name(line):
    line = re.sub(r"\s+Die Taxizentrale\s*$", "", line).strip()
    m = re.search(r"\s+(\d{2}\.\d{2}\.\d{4}|\d{6,})$", line)
    identity = m[1] if m else ""
    if m:
        line = line[:m.start()]
    line = re.sub(r"^(?:\d{1,2}|A)\s+(?=\S+\s+\S+)", "", line)
    birth = ""
    if "." in identity:
        birth = datetime.strptime(identity,"%d.%m.%Y").date().isoformat()
    return line.strip(), birth


def parse_shiftbase(data, year, month):
    pages = pdf_pages(data)
    expected_start = date(year,month,1)
    expected_end = date(year,month,monthrange(year,month)[1])
    people, issues, manifest = [], [], []
    current = None
    for no,page in enumerate(pages,1):
        text = page.extract_text() or ""
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        head = HEADER.search(text)
        if head:
            if datetime.strptime(head[1],"%d.%m.%Y").date()!=expected_start or datetime.strptime(head[2],"%d.%m.%Y").date()!=expected_end:
                raise AuditError("Shiftbase-Zeitraum stimmt nicht mit der Auswahl überein.")
            name,birth = shift_name(lines[1]) if len(lines)>1 else ("","")
            opaque = re.search(r"\s+(\d{6,})\s*(?:Die Taxizentrale)?\s*$", lines[1]) if len(lines)>1 else None
            current = {"name":name,"birth":birth,"page":no,"summary_page":None,
                       "daily":{}, "absences":[], "issues":[], "notes":[], "totals":None,
                       "source_identity":opaque[1] if opaque else ""}
            people.append(current)
            manifest.append({"page":no,"type":"timesheet"})
            if not name or len(name.split())<2:
                current["issues"].append("Mitarbeitername nicht eindeutig.")
            for line in lines:
                m = DAY.match(line)
                if m:
                    day = int(m[2])
                    if not 1<=day<=expected_end.day or day in current["daily"]:
                        current["issues"].append("Ungültiger oder doppelter Kalendertag.")
                        continue
                    if ("Mo","Di","Mi","Do","Fr","Sa","So")[date(year,month,day).weekday()] != m[1]:
                        current["issues"].append("Wochentag widerspricht Datum.")
                    current["daily"][day] = seconds(m[3])
                    rest = m[4]
                    # Extract every labeled absence, never count shift/ break durations.
                    abs_matches=list(ABS.finditer(rest))
                    if len(abs_matches)!=len(re.findall(r"(?:Ganzer Tag|Halber Tag)\.",rest)):
                        current["issues"].append("Abwesenheit nicht vollständig erkannt.")
                    for a in abs_matches:
                        label = a["label"].strip()
                        # A preceding shift fragment is not an absence label.
                        label = next((v for v in sorted(ABSENCE,key=len,reverse=True) if label==v or label.endswith(" "+v)), label)
                        category = ABSENCE.get(label,"unknown")
                        entry = {"day":day,"category":category,"label":label,
                                 "part":a["part"],"seconds":seconds(a["time"]),"page":no}
                        current["absences"].append(entry)
                        if category=="unknown":
                            current["issues"].append("Unbekannte Abwesenheitsart.")
                        if current["daily"][day] and category in ("sick","vacation"):
                            current["notes"].append("Arbeit und Abwesenheit am %02d. überlappen."%day)
                elif line.startswith("Summe:"):
                    sm = re.fullmatch(r"Summe:\s*("+TIME+r"|-)\s+("+TIME+r"|-)",line)
                    if sm:
                        current["totals"] = [seconds(sm[1]), seconds(sm[2])]
            if set(current["daily"]) != set(range(1,expected_end.day+1)):
                current["issues"].append("Tagesliste nicht vollständig.")
            daily = sum(current["daily"].values())
            ab = sum(a["seconds"] for a in current["absences"])
            if current["totals"] != [daily,ab]:
                current["issues"].append("Tageswerte stimmen nicht mit der Summenzeile überein.")
            current["values"] = {"work":daily, **{c:sum(a["seconds"] for a in current["absences"] if a["category"]==c) for c in ("sick","vacation")}}
        elif lines and lines[0]=="Arbeitsstunden" and current and not current["summary_page"]:
            manifest.append({"page":no,"type":"summary"})
            current["summary_page"]=no
            footer = re.search(r"^Datum\s+(.+)$",text,re.M)
            worked = re.search(r"^Gearbeitet:\s*("+TIME+r"|-)",text,re.M)
            used = re.search(r"^gebraucht:\s*("+TIME+r"|-)",text,re.M)
            if not footer or shift_name(footer[1])!=(current["name"],current["birth"]) or (current["source_identity"] and not footer[1].strip().endswith(" "+current["source_identity"])):
                current["issues"].append("Zusammenfassung nicht eindeutig zugehörig.")
            if not worked or not used or [seconds(worked[1]),seconds(used[1])]!=current["totals"]:
                current["issues"].append("Zusammenfassung stimmt nicht mit Summenzeile überein.")
        else:
            issues.append("Shiftbase: nicht erkannte Seite %d."%no)
            manifest.append({"page":no,"type":"unknown"})
    for p in people:
        if not p["summary_page"]:
            p["issues"].append("Zusammenfassungsseite fehlt.")
    if not people:
        raise AuditError("Keine Shiftbase-Arbeitszeitnachweise erkannt.")
    return {"people":people,"issues":issues,"manifest":manifest}


def parse_datev(data, year, month, identity, document_type):
    pages = pdf_pages(data)
    people,issues,manifest = [],[],[]
    for no,page in enumerate(pages,1):
        plain = page.extract_text() or ""
        typ = document_type(plain)
        manifest.append({"page":no,"type":typ})
        if typ != "payslip":
            if typ not in ("sv_notice","excluded","other_known"):
                issues.append("DATEV: Zusatzdokument auf Seite %d nicht eindeutig klassifiziert."%no)
            continue
        layout = page.extract_text(extraction_mode="layout") or ""
        if not re.search(r"\bfür\s+"+MONTHS[month-1]+r"\s+"+str(year)+r"\b", layout, re.I):
            raise AuditError("DATEV-Abrechnungsmonat auf Seite %d weicht ab."%no)
        name,number=identity(page)
        p={"name":name,"number":number,"page":no,"items":[],"issues":[],"notes":[],"birth":"",
           "values":{c:0 for c in CATEGORIES},"exception_days":[]}
        people.append(p)
        if not name or not number:
            p["issues"].append("DATEV-Empfänger nicht eindeutig erkannt.")
        dob=re.search(r"^\s*"+re.escape(number)+r"\s+(\d{6})\b",layout,re.M) if number else None
        if dob:
            p["birth_short"]=dob[1]
        if "Brutto-Bezüge" not in layout or "Steuer/Sozialversicherung" not in layout:
            p["issues"].append("Brutto-Bezüge-Tabelle nicht erkannt.")
            continue
        table=layout.split("Brutto-Bezüge",1)[1].split("Steuer/Sozialversicherung",1)[0]
        if not all(word in table for word in ("Lohnart","Menge","Faktor","Betrag")):
            p["issues"].append("Tabellenkopf nicht vollständig.")
        for line in table.splitlines():
            m=WAGE_ROW.match(line)
            if not m:
                if line.strip() and not ("Lohnart" in line or "Gesamt-Brutto" in line):
                    p["issues"].append("Nicht erkannte Zeile im Bruttobereich.")
                continue
            code,body=m.groups()
            item={"code":code,"description":"","category":"unknown","seconds":None,"rate_cents":None,"amount_cents":None,"page":no}
            p["items"].append(item)
            category,description=WAGE_TYPES.get(code,("unknown",""))
            item.update(category=category,description=description or "Unbekannte Lohnart")
            if category=="unknown":
                p["issues"].append("Unbekannte Lohnart "+code)
                continue
            if not body.startswith(description):
                p["issues"].append("Lohnartbezeichnung weicht ab: "+code)
                continue
            tail=body[len(description):].strip()
            flags=r"([LSFEPAMNVW])\s+([LSFEPAMNVW])\s+([JN])\s+("+NUMBER+r")"
            if category in CATEGORIES:
                w=re.fullmatch(r"Std\s+("+NUMBER+r")\s+("+NUMBER+r")\s+"+flags,tail)
                if not w:
                    p["issues"].append("Menge/Faktor nicht eindeutig: "+code)
                    continue
                q,rate=decimal_de(w[1]),decimal_de(w[2])
                amount=decimal_de(w[6])
                item.update(seconds=int(q*3600),rate_cents=cents(rate),amount_cents=cents(amount),gross=w[5]=="J")
                if q<0 or rate<=0 or w[3]=="N" or w[4]=="N":
                    p["issues"].append("Korrektur/Nachberechnung manuell prüfen.")
                if cents(q*rate)!=cents(amount):
                    p["issues"].append("Menge mal Faktor weicht vom Betrag ab: "+code)
                p["values"][category]+=item["seconds"]
            else:
                w=re.fullmatch(flags,tail)
                if not w:
                    p["issues"].append("Betragslohnart nicht eindeutig: "+code)
                    continue
                item.update(amount_cents=cents(decimal_de(w[4])),gross=w[3]=="J")
                if w[1]=="N" or w[2]=="N":
                    p["issues"].append("Nachberechnung manuell prüfen.")
        if not p["items"]:
            p["issues"].append("Keine Lohnarten erkannt.")
        # Cross-check the printed gross subtotal against wage items marked GB=J.
        gross_match=re.search(r"Steuer/Sozialversicherung[^\n]*?("+NUMBER+r")\s*$",layout,re.M)
        if not gross_match or any(i["amount_cents"] is None for i in p["items"]):
            p["issues"].append("Bruttosumme nicht unabhängig validierbar.")
        elif sum(i["amount_cents"] for i in p["items"] if i.get("gross"))!=cents(decimal_de(gross_match[1])):
            p["issues"].append("Erkannte Lohnarten stimmen nicht mit Gesamt-Brutto überein.")
        for m in re.finditer(r"Unterbrechung\s+(\d{1,2})\.-(\d{1,2})\.(\d{2})\.(\d{4})[^\n]*\n\s*Krankheit ohne Entgeltfortzahlung",layout):
            if int(m[3])==month and int(m[4])==year and 1<=int(m[1])<=int(m[2])<=monthrange(year,month)[1]:
                p["exception_days"].extend(range(int(m[1]),int(m[2])+1))
        if "Unterbrechung" in layout and not p["exception_days"]:
            p["notes"].append("Unterbrechung vorhanden; Zeitraum/Grund separat prüfen.")
    if not people:
        raise AuditError("Keine monatlichen DATEV-Abrechnungen erkannt.")
    return {"people":people,"issues":issues,"manifest":manifest}


def candidates(person,payrolls):
    """Suggestions only; never use a fuzzy match as identity."""
    a=key(person["name"])
    return sorted(
        [{"page":p["page"],"name":p["name"],"number":p["number"],
          "score":round(100*SequenceMatcher(None,a,key(p["name"])).ratio())}
         for p in payrolls if p["name"]],
        key=lambda p:(-p["score"],p["page"]))[:8]


def compare(shift,datev,manual=None):
    """Manual is a confirmed, run-specific mapping of source page to DATEV page."""
    manual={int(k):int(v) for k,v in (manual or {}).items()}
    ss,pp=shift["people"],datev["people"]
    ps={p["page"]:p for p in pp}
    sc=Counter(key(s["name"]) for s in ss)
    pc=Counter(key(p["name"]) for p in pp)
    nums=Counter(p["number"] for p in pp)
    proposed={}
    for s in ss:
        if s["page"] in manual:
            if manual[s["page"]] not in ps:
                raise AuditError("Ungültige manuelle Zuordnung.")
            proposed[s["page"]]=manual[s["page"]]
            continue
        a=key(s["name"])
        matches=[p for p in pp if key(p["name"])==a and a and sc[a]==pc[a]==1]
        if len(matches)==1 and matches[0]["page"] not in manual.values():
            p=matches[0]
            if not (s.get("birth") and p.get("birth_short") and date.fromisoformat(s["birth"]).strftime("%d%m%y")!=p["birth_short"]):
                proposed[s["page"]]=p["page"]
    if len(set(manual.values()))!=len(manual):
        raise AuditError("Eine DATEV-Abrechnung darf nur einmal zugeordnet werden.")
    used=set()
    counts=Counter(proposed.values())
    results=[]
    for s in ss:
        p=ps.get(proposed.get(s["page"]))
        if p and (counts[p["page"]]!=1 or not p["number"] or nums[p["number"]]!=1):
            p=None
        r={"name":s["name"],"shift_page":s["page"],"pay_page":None,"number":"","values":[],"worked":s.get("worked",s["values"]["work"]),"cloud":bool(s.get("cloud")),
           "notes":list(s["notes"])+list(s["issues"]),"status":"REVIEW_REQUIRED","candidates":[]}
        results.append(r)
        if not p:
            if any(a["category"] not in ("sick","vacation") for a in s["absences"]):
                r["notes"].append("Sonstige Abwesenheit; Vergütungsanspruch separat prüfen.")
            r["candidates"]=candidates(s,[p for p in pp if p["page"] not in used])
            if not s["issues"] and not shift["issues"] and not datev["issues"] and not any(c["score"]>=75 for c in r["candidates"]):
                r["status"]="MISSING_PAYROLL" if any(v is not None and v>0 for v in s["values"].values()) else "REVIEW_REQUIRED" if any(v is None for v in s["values"].values()) else "NO_ACTIVITY"
            for c in CATEGORIES:
                r["values"].append({"category":c,"recorded":s["values"][c],"expected":s["values"][c],"actual":None,"difference":None,"cents":None})
            continue
        used.add(p["page"])
        r.update(pay_page=p["page"],number=p["number"],pay_name=p["name"])
        if s.get("birth") and p.get("birth_short") and date.fromisoformat(s["birth"]).strftime("%d%m%y")!=p["birth_short"]:
            r["notes"].append("Geburtsdatum widerspricht Zuordnung; Identität erneut prüfen.")
            r["status"]="REVIEW_REQUIRED"
            continue
        r["notes"].extend(p["issues"]+p["notes"])
        salary=any(i["category"] in ("salary","amount") for i in p["items"])
        bad=bool(s["issues"] or p["issues"] or shift["issues"] or datev["issues"])
        excluded=sum(a["seconds"] for a in s["absences"] if a["category"]=="sick" and a["day"] in p["exception_days"])
        if excluded:
            r["notes"].append("Dokumentierte Krankheit ohne Entgeltfortzahlung: %s Stunden."%(Decimal(excluded)/3600))
        for c in CATEGORIES:
            recorded=s["values"][c]
            expected=None if recorded is None else recorded-(excluded if c=="sick" else 0)
            actual=None if bad or salary else p["values"][c]
            diff=None if actual is None or expected is None else actual-expected
            rates={i["rate_cents"] for i in p["items"] if i["category"]==c and i["rate_cents"] is not None}
            money=None if diff is None else (0 if diff==0 else cents(Decimal(diff)*next(iter(rates))/360000) if len(rates)==1 else None)
            r["values"].append({"category":c,"recorded":recorded,"expected":expected,"actual":actual,"difference":diff,"cents":money,
                                "days":len({a["day"] for a in s["absences"] if a["category"]==c}) if c!="work" and not s.get("cloud") else None})
        if bad:
            r["status"]="REVIEW_REQUIRED"
        elif salary:
            r["status"]="FIXED_SALARY" if any(i["category"]=="salary" for i in p["items"]) else "REVIEW_REQUIRED"
            r["notes"].append("Pauschale Vergütung – kein direkter Stundenvergleich.")
        elif any(v["difference"] for v in r["values"]):
            r["status"]="DIFFERENCE"
        elif any(v["difference"] is None for v in r["values"]):
            r["status"]="REVIEW_REQUIRED"
        elif excluded:
            r["status"]="EXPLAINED_DIFFERENCE"
        elif p["notes"] or s["notes"]:
            r["status"]="REVIEW_REQUIRED"
        else:
            r["status"]="MATCH"
    for p in pp:
        if p["page"] not in used:
            results.append({"name":p["name"],"shift_page":None,"pay_page":p["page"],"number":p["number"],
                "status":"MISSING_TIMESHEET" if not p["issues"] else "REVIEW_REQUIRED",
                "notes":p["issues"]+p["notes"],"candidates":[],
                "values":[{"category":c,"recorded":None,"expected":None,"actual":p["values"][c] if not p["issues"] and not any(i["category"] in ("salary","amount") for i in p["items"]) else None,"difference":None,"cents":None} for c in CATEGORIES]})
    return results
