"""Import the e-Fatura export ("Obter dados para Excel") and compare it with a client's invoices.

The export is the list of invoices the AT has for a NIF as buyer (Portal das Finanças → e-Fatura →
Faturação → Adquirente). Its exact column names have varied over time, so columns are detected by
keywords. Known quirks handled here: ';' separator, Windows (cp1252) or UTF-8 encoding, Portuguese
numbers ("1.016,26"), DD-MM-YYYY dates, supplier NIF and name sometimes merged in one column,
document number and ATCUD sometimes merged, credit notes without a minus sign, ~300 rows per file
(so several files can be imported and are de-duplicated).
"""
import csv
import datetime
import io
import json
import os
import re
import unicodedata

from src.services import history
from src.services.i18n import tr

ATCUD = re.compile(r"^[A-Z0-9]{8,}-\d+$", re.I)

# The accountant's status codes for each e-Fatura document (as in his "Conferência EF" workbooks:
# typed in the "INSERIR CÓD." column, colour per code). Colours are his conditional formatting.
CODES = [
    {"code": 1, "label": "DOC. OK", "color": "00B050", "text": "FFFFFF"},
    {"code": 2, "label": "EM ANÁLISE", "color": "7030A0", "text": "FFFFFF"},
    {"code": 3, "label": "SEM DOC. Contabilizado. Aguarda 1ª / 2ª via", "color": "99FF66", "text": "000000"},
    {"code": 4, "label": "SEM DOC. Não Contabilizado", "color": "7F7F7F", "text": "FFFFFF"},
    {"code": 5, "label": "NÃO ELEGÍVEL", "color": "404040", "text": "FFFFFF"},
    {"code": 6, "label": "PESQUISAR E IMPRIMIR", "color": "00B0F0", "text": "FFFFFF"},
    {"code": 7, "label": "IMPRIMIR EF", "color": "0070C0", "text": "FFFFFF"},
    {"code": 8, "label": "Standby", "color": "", "text": "000000"},
]
CODE_LABEL = {c["code"]: c["label"] for c in CODES}


def _plain(s):
    """Lowercase, no accents, single spaces — for matching column names."""
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s.lower()).strip()


# (field, test on the plain header). Order matters: first match wins for each column.
COLUMN_RULES = [
    ("supplier_nif", lambda h: "nif" in h and ("emit" in h or "fornec" in h or "comerc" in h)),
    ("supplier_name", lambda h: ("nome" in h or "designa" in h) and ("emit" in h or "fornec" in h or "comerc" in h)),
    ("supplier", lambda h: h in ("emitente", "fornecedor", "comerciante") or h.startswith("emitente")),
    # A column like "Nº Fatura / ATCUD" holds both: treat it as the number (split later)
    ("number", lambda h: "atcud" in h and ("fatura" in h or "/" in h or "doc" in h)),
    ("atcud", lambda h: "atcud" in h or "controlo" in h),
    ("number", lambda h: ("fatura" in h or "documento" in h or h.startswith("n")) and
     ("n." in h or "no" in h.split() or "num" in h or "nº" in h or "n" == h.split()[0] or "/" in h)),
    ("date", lambda h: "data" in h and ("emiss" in h or h == "data")),
    ("type", lambda h: h.startswith("tipo")),
    ("sector", lambda h: "setor" in h or "sector" in h or "atividade" in h),
    ("status", lambda h: "situa" in h or "estado" in h),
    ("base", lambda h: "base" in h or "tributav" in h or "incid" in h),
    ("vat", lambda h: h.startswith("iva") or "valor iva" in h or h == "imposto"),
    ("total", lambda h: "total" in h),
]


def _decode(raw):
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _number(s):
    if isinstance(s, bool):
        return None
    if isinstance(s, (int, float)):  # straight from Excel
        return float(s)
    s = str(s or "").strip().replace("€", "").replace(" ", "").replace(" ", "")
    if not s:
        return None
    neg = s.startswith("-") or (s.startswith("(") and s.endswith(")"))
    s = s.strip("-()")
    if "," in s:  # Portuguese: 1.016,26
        s = s.replace(".", "").replace(",", ".")
    try:
        v = float(s)
    except ValueError:
        return None
    return -v if neg else v


def _date(s):
    if isinstance(s, (datetime.datetime, datetime.date)):  # straight from Excel
        return (s.date() if isinstance(s, datetime.datetime) else s).isoformat()
    s = str(s or "").strip()[:10]
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%Y/%m/%d", "%d.%m.%Y"):
        try:
            return datetime.datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def is_cancelled(r):
    """'Documento Anulado pelo Emitente': the supplier cancelled it, so no receipt is expected."""
    return "anulad" in _plain(r.get("status"))


def norm_number(s):
    """Document number for comparing: no spaces, uppercase, '_' (from filenames) back to '/'."""
    return re.sub(r"\s+", "", str(s or "")).upper().replace("_", "/")


def _map_columns(header):
    mapping, used = {}, set()
    for field, test in COLUMN_RULES:
        for i, h in enumerate(header):
            ph = _plain(h)
            if i not in used and ph and test(ph):
                mapping[field] = i
                used.add(i)
                break
    return mapping


def parse(path):
    """Rows of one export file → list of dicts (supplier_nif, supplier_name, number, atcud, date,
    type, sector, status, base, vat, total). Raises ValueError if it doesn't look like an export."""
    with open(path, "rb") as f:
        text = _decode(f.read())
    sample = text[:4096]
    delimiter = ";" if sample.count(";") >= sample.count(",") else ","
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    # The header is the first row with several recognisable column names (exports may start with a title)
    head_i = next((i for i, r in enumerate(rows[:15]) if len(_map_columns(r)) >= 4), None)
    if head_i is None:
        raise ValueError(tr("This doesn't look like an e-Fatura export (no recognisable columns)."))
    cols = _map_columns(rows[head_i])
    if "total" not in cols or not ({"supplier_nif", "supplier"} & set(cols)):
        raise ValueError(tr("The e-Fatura export is missing the supplier or total columns."))
    return rows_from_table(rows[head_i + 1:], cols)


def _cell(v):
    """A cell as text for names/numbers (Excel gives ints/floats/None)."""
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def build_row(get):
    """One e-Fatura document from a getter of raw cell values by field. None if it has no total."""
    text = lambda k: _cell(get(k))  # noqa: E731
    nif, name = text("supplier_nif"), text("supplier_name")
    if not nif and text("supplier"):  # "500000001 - Livraria Exemplo Lda"
        m = re.match(r"^\s*(?:PT)?(\d{9})\s*[-–:]?\s*(.*)$", text("supplier"))
        nif, name = (m.group(1), m.group(2).strip()) if m else ("", text("supplier"))
    nif = re.sub(r"\D", "", nif)[-9:]
    number, atcud = text("number"), text("atcud")
    if " / " in number and not atcud:  # "FT A/29 / JFAB1234-29"
        left, right = number.rsplit(" / ", 1)
        if ATCUD.match(right.strip()):
            number, atcud = left.strip(), right.strip()
    doc_type = text("type")
    total = _number(get("total"))
    if total is None:
        return None
    credit = "credito" in _plain(doc_type) or _plain(doc_type).startswith("nc")
    return {
        "supplier_nif": nif, "supplier_name": name, "number": number, "atcud": atcud,
        "date": _date(get("date")), "type": doc_type, "credit_note": credit,
        "sector": text("sector"), "status": text("status"),
        "base": _number(get("base")), "vat": _number(get("vat")), "total": abs(total),
    }


def rows_from_table(rows, cols):
    """Data rows (lists of cells) + column mapping → e-Fatura documents (blank/total-less rows skipped)."""
    out = []
    for r in rows:
        if not any(_cell(c) for c in r):
            continue
        get = lambda k: r[cols[k]] if k in cols and cols[k] < len(r) else None  # noqa: E731
        row = build_row(get)
        if row:
            out.append(row)
    return out


# ------------------------------------------------------------------ storage (per client folder)
def _db():
    db = history._db()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS efatura (
            project TEXT, supplier_nif TEXT, number TEXT, date TEXT, row_json TEXT, imported_at TEXT,
            PRIMARY KEY (project, supplier_nif, number, date)
        );
    """)
    return db


def exports_dir(project):
    """Where copies of a client's imported export files are kept (sent along with feedback)."""
    import hashlib
    from src.services.settings import _dir
    key = hashlib.sha1(os.path.abspath(project).encode("utf-8")).hexdigest()[:12]
    return os.path.join(_dir(), "efatura_exports", key)


def _keep_copy(project, path):
    import shutil
    folder = exports_dir(project)
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    try:
        shutil.copy2(path, os.path.join(folder, f"{stamp} {os.path.basename(path)}"))
    except OSError as e:
        print(f"Couldn't keep a copy of {path}: {e}")


def kept_exports(project):
    folder = exports_dir(project)
    return sorted(os.path.join(folder, f) for f in os.listdir(folder)) if os.path.isdir(folder) else []


def import_files(project, paths):
    """Adds the rows of one or more export files to the client's e-Fatura list. Returns (added, total)."""
    project = os.path.abspath(project)
    rows = [r for p in paths for r in parse(p)]  # parse all first: nothing is kept if a file is invalid
    for p in paths:
        _keep_copy(project, p)
    store_rows(project, rows)
    return len(rows), stored_count(project)


def _key(r):
    return r["supplier_nif"], norm_number(r["number"]) or f"{r['date']}|{r['total']:.2f}", r["date"]


def store_rows(project, rows):
    """Adds documents to a client's e-Fatura list (same supplier + number + date = same document).
    Returns how many were new."""
    project = os.path.abspath(project)
    now = datetime.datetime.now().isoformat(timespec="seconds")
    with history._lock:
        db = _db()
        known = {tuple(k) for k in db.execute("SELECT supplier_nif, number, date FROM efatura WHERE project=?",
                                               (project,)).fetchall()}
        new = 0
        for r in rows:
            nif, num, date = _key(r)
            payload = json.dumps(r, ensure_ascii=False)
            if (nif, num, date) in known:  # update in place: keeps its position in the list
                db.execute("UPDATE efatura SET row_json=?, imported_at=? WHERE project=? AND supplier_nif=? "
                           "AND number=? AND date=?", (payload, now, project, nif, num, date))
            else:
                db.execute("INSERT INTO efatura VALUES (?,?,?,?,?,?)", (project, nif, num, date, payload, now))
                known.add((nif, num, date))
                new += 1
        db.commit()
    return new


def stored_count(project):
    with history._lock:
        return _db().execute("SELECT COUNT(*) FROM efatura WHERE project=?",
                             (os.path.abspath(project),)).fetchone()[0]


def rows(project, start=None, end=None):
    sql, args = "SELECT row_json FROM efatura WHERE project=?", [os.path.abspath(project)]
    if start:
        sql += " AND date >= ?"; args.append(start)
    if end:
        sql += " AND date <= ?"; args.append(end)
    with history._lock:
        # same day: in the order they were imported (= the portal's order, like his sheets)
        return [json.loads(r[0]) for r in _db().execute(sql + " ORDER BY date, rowid", args).fetchall()]


def clear(project):
    with history._lock:
        _db().execute("DELETE FROM efatura WHERE project=?", (os.path.abspath(project),))
        _db().commit()


# ------------------------------------------------------------------ comparison
def compare(project, start=None, end=None):
    """Compares the client's invoices (history) with the imported e-Fatura rows for a period.

    Returns a dict of lists:
      matched     [(invoice, efatura_row, how)]   how = "number" | "probable" (same NIF+date+total)
      differ      [(invoice, efatura_row, [differences])]
      missing     [efatura_row]  — in e-Fatura, no receipt in the folder
      not_in_ef   [invoice]      — receipt in the folder, not in e-Fatura
      cancelled   [efatura_row]  — cancelled by the supplier (not matched, nothing expected)
    """
    from src.services import multi
    invoices = []
    for inv in history.query(None, None, project):  # PDFs with several invoices: each one on its own
        if inv["values"].get("_not_invoice") or (inv["values"].get("_type") or "invoice") != "invoice":
            continue  # bank notes, emails…: kept as support, but e-Fatura only lists invoices
        parts = multi.parts(inv["values"])
        if not parts:
            invoices.append(inv)
            continue
        copies = inv["values"].get("_copies") or []
        for i, part in enumerate(parts):
            invoices.append({**inv, "values": multi.part_values(inv["values"], part), "hash": f"{inv['hash']}:{i}",
                             "file_name": copies[i] if i < len(copies) else inv["file_name"], "part_of": inv["hash"]})
    if start or end:  # by each invoice's own date
        invoices = [i for i in invoices if (not start or str(i["values"].get("date") or "")[:10] >= start)
                    and (not end or "" < str(i["values"].get("date") or "")[:10] <= end)]
    all_rows = rows(project, start, end)
    ef = [r for r in all_rows if not is_cancelled(r)]
    by_number = {}
    for i, r in enumerate(ef):
        by_number.setdefault((r["supplier_nif"], norm_number(r["number"])), []).append(i)
    used = set()
    result = {"matched": [], "differ": [], "missing": [], "not_in_ef": [],
              "cancelled": [r for r in all_rows if is_cancelled(r)]}

    def nif_of(inv):
        v = inv["values"]
        return re.sub(r"\D", "", str(v.get("_nif") or v.get("supplier_nif") or ""))[-9:]

    pending = []
    for inv in invoices:
        v = inv["values"]
        key = (nif_of(inv), norm_number(v.get("invoice_number")))
        cands = [i for i in by_number.get(key, []) if i not in used] if key[1] else []
        if not cands and key[1]:  # NIF unknown (no QR): match on the number alone if it's unique
            same = [i for (n, num), idx in by_number.items() if num == key[1] for i in idx if i not in used]
            cands = same if len(same) == 1 else []
        if cands:
            i = cands[0]
            used.add(i)
            diffs = _differences(v, ef[i])
            (result["differ"] if diffs else result["matched"]).append(
                (inv, ef[i], diffs) if diffs else (inv, ef[i], "number"))
        else:
            pending.append(inv)
    # Second pass: no number match → same NIF (if known) + date + total
    for inv in pending:
        v = inv["values"]
        nif = nif_of(inv)
        cands = [i for i, r in enumerate(ef) if i not in used and r["date"] == str(v.get("date") or "")[:10]
                 and _same_amount(v.get("total_value"), r["total"]) and (not nif or r["supplier_nif"] == nif)]
        if len(cands) == 1:
            used.add(cands[0])
            result["matched"].append((inv, ef[cands[0]], "probable"))
        else:
            result["not_in_ef"].append(inv)
    result["missing"] = [r for i, r in enumerate(ef) if i not in used]
    return result


def _same_amount(a, b):
    try:
        return a is not None and b is not None and abs(float(a) - float(b)) < 0.01
    except (TypeError, ValueError):
        return False


def _differences(values, row):
    out = []
    if values.get("date") and row["date"] and str(values["date"])[:10] != row["date"]:
        out.append(tr("date {a} vs e-Fatura {b}", a=str(values['date'])[:10], b=row['date']))
    if values.get("total_value") not in (None, "") and not _same_amount(values.get("total_value"), row["total"]):
        out.append(tr("total {a} vs e-Fatura {b}", a=values.get('total_value'), b=f"{row['total']:.2f}"))
    return out


# ------------------------------------------------------------------ what the user decided per case
def _rdb():
    db = _db()
    db.execute("CREATE TABLE IF NOT EXISTS efatura_resolved (project TEXT, item TEXT, resolution TEXT, at TEXT, "
               "PRIMARY KEY (project, item))")
    return db


def row_key(r):
    """Stable id of an e-Fatura row (for 'not needed')."""
    return f"ef:{r['supplier_nif']}|{norm_number(r['number']) or ''}|{r['date']}|{r['total']:.2f}"


def invoice_key(inv):
    return f"inv:{inv['hash']}"


def resolutions(project):
    with history._lock:
        return dict(_rdb().execute("SELECT item, resolution FROM efatura_resolved WHERE project=?",
                                   (os.path.abspath(project),)).fetchall())


def resolve(project, item, resolution):
    """resolution: e.g. 'not_needed', 'kept', 'registered'; None undoes it."""
    with history._lock:
        db = _rdb()
        if resolution:
            db.execute("INSERT OR REPLACE INTO efatura_resolved VALUES (?,?,?,?)",
                       (os.path.abspath(project), item, resolution,
                        datetime.datetime.now().isoformat(timespec="seconds")))
        else:
            db.execute("DELETE FROM efatura_resolved WHERE project=? AND item=?", (os.path.abspath(project), item))
        db.commit()


# ------------------------------------------------------------------ status code per e-Fatura document
def _cdb():
    db = _db()
    db.execute("CREATE TABLE IF NOT EXISTS efatura_codes (project TEXT, row TEXT, code INTEGER, at TEXT, "
               "PRIMARY KEY (project, row))")
    return db


def codes(project):
    """{row_key: code} chosen by the user for this client."""
    with history._lock:
        return dict(_cdb().execute("SELECT row, code FROM efatura_codes WHERE project=?",
                                   (os.path.abspath(project),)).fetchall())


def set_codes(project, pairs):
    """Many codes at once (importing a workbook): [(row_key, code), …] in one transaction."""
    now = datetime.datetime.now().isoformat(timespec="seconds")
    project = os.path.abspath(project)
    with history._lock:
        db = _cdb()
        db.executemany("INSERT OR REPLACE INTO efatura_codes VALUES (?,?,?,?)",
                       [(project, k, int(c), now) for k, c in pairs if c])
        db.commit()


def set_code(project, key, code):
    """code: 1..8 (see CODES); None removes it."""
    with history._lock:
        db = _cdb()
        if code:
            db.execute("INSERT OR REPLACE INTO efatura_codes VALUES (?,?,?,?)",
                       (os.path.abspath(project), key, int(code),
                        datetime.datetime.now().isoformat(timespec="seconds")))
        else:
            db.execute("DELETE FROM efatura_codes WHERE project=? AND row=?", (os.path.abspath(project), key))
        db.commit()


def monthly_totals(rows_):
    """Per month: documents, VAT, total, base. Credit notes subtract; cancelled documents are left out."""
    out = {}
    for r in rows_:
        if is_cancelled(r) or not r.get("date"):
            continue
        m = out.setdefault(r["date"][:7], {"month": r["date"][:7], "count": 0, "vat": 0.0, "total": 0.0, "base": 0.0})
        sign = -1 if r.get("credit_note") else 1
        m["count"] += 1
        m["vat"] += sign * (r.get("vat") or 0)
        m["total"] += sign * (r.get("total") or 0)
        m["base"] += sign * (r["base"] if r.get("base") is not None else (r.get("total") or 0) - (r.get("vat") or 0))
    return [out[k] for k in sorted(out)]


def delete_project(project):
    """Removes everything e-Fatura keeps for a client (rows, decisions, codes, kept export files)."""
    import shutil
    project = os.path.abspath(project)
    with history._lock:
        db = _cdb()
        _rdb()
        for table, col in (("efatura", "project"), ("efatura_resolved", "project"), ("efatura_codes", "project")):
            db.execute(f"DELETE FROM {table} WHERE {col}=?", (project,))
        if db.execute("SELECT name FROM sqlite_master WHERE name='efatura_workbook'").fetchone():
            db.execute("DELETE FROM efatura_workbook WHERE project=?", (project,))
        db.commit()
    shutil.rmtree(exports_dir(project), ignore_errors=True)


def move_project(old, new):
    """Moves a client's e-Fatura data (rows, decisions, codes, workbook, kept files) to its new folder."""
    old, new = os.path.abspath(old), os.path.abspath(new)
    with history._lock:
        db = _cdb()
        _rdb()
        tables = ["efatura", "efatura_resolved", "efatura_codes"]
        if db.execute("SELECT name FROM sqlite_master WHERE name='efatura_workbook'").fetchone():
            tables.append("efatura_workbook")
        for t in tables:
            db.execute(f"UPDATE {t} SET project=? WHERE project=?", (new, old))
        db.commit()
    a, b = exports_dir(old), exports_dir(new)
    if os.path.isdir(a) and not os.path.exists(b):
        import shutil
        shutil.move(a, b)
        if db.execute("SELECT name FROM sqlite_master WHERE name='efatura_workbook'").fetchone():
            with history._lock:
                for proj, cp in db.execute("SELECT project, copy FROM efatura_workbook WHERE project=?", (new,)).fetchall():
                    if cp and cp.startswith(a):
                        db.execute("UPDATE efatura_workbook SET copy=? WHERE project=?", (b + cp[len(a):], proj))
                db.commit()
