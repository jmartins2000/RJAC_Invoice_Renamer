"""The fields read from each invoice, configurable by the user.

Each field says what Gemini should look for, its type, and whether it goes into the
filename and/or the Excel. Built-in fields can be switched off but not deleted; the user
can add their own. The order of the list is the order in the filename and the Excel.
"""
import re
from dataclasses import asdict, dataclass

SEPARATORS = {" ~ ": "Tilde  ( ~ )", " - ": "Dash  ( - )", " _ ": "Underscore  ( _ )", " ": "Space"}
DEFAULT_SEPARATOR = " ~ "
TYPES = ("text", "number", "date")


@dataclass
class FieldDef:
    key: str
    label: str
    instructions: str
    type: str = "text"          # text | number | date
    enabled: bool = True        # extracted at all
    in_filename: bool = False
    in_excel: bool = True
    builtin: bool = False


BUILTIN = [
    FieldDef("date", "Date",
             'The issue/invoice date ("Data", "Data de emissão", "Invoice date", "Date of issue"). '
             "Prefer the issue date over due dates or service periods.",
             "date", True, True, True, True),
    FieldDef("total_value", "Total",
             'The grand total charged, including taxes ("Total", "Total a pagar", "Amount due", "Total (EUR)"). '
             "For credit notes or refunds, use the positive amount.",
             "number", True, True, True, True),
    FieldDef("invoice_number", "Invoice no.",
             'The document\'s own identifier, e.g. labelled "Fatura", "Fatura-Recibo", "FR", "FT", "Nº", '
             '"Invoice number", "Receipt number". Copy it exactly, keeping spaces, slashes and hyphens. '
             "Not customer numbers, NIF/VAT numbers, order numbers or ATCUD codes.",
             "text", True, True, True, True),
    FieldDef("supplier", "Supplier",
             "The name of the business that ISSUED the document (the seller), not the customer.",
             "text", True, True, True, True),
]

# Ready-made extras, off until the user switches them on.
PRESETS = [
    FieldDef("supplier_nif", "Supplier NIF",
             "The tax number (NIF / VAT ID / Contribuinte) of the business that issued the document, "
             "without country prefix spaces. Not the customer's NIF.",
             "text", False, False, True, True),
    FieldDef("net_amount", "Net amount",
             'The total before VAT ("Total ilíquido", "Incidência", "Subtotal", "Net").', "number",
             False, False, True, True),
    FieldDef("vat_amount", "VAT",
             'The total VAT/IVA charged ("IVA", "Total IVA", "VAT"). 0 if the document says VAT is exempt '
             "or not applicable.", "number", False, False, True, True),
    FieldDef("vat_rate", "VAT rate",
             'The VAT/IVA rate(s) applied, e.g. "23%" or "6% / 23%".', "text", False, False, True, True),
    FieldDef("currency", "Currency", "ISO 4217 code of the total, e.g. EUR, USD.", "text",
             False, False, True, True),
]

# Pseudo-field for the filename only (not extracted).
ORIGINAL = "original"


def defaults():
    return [FieldDef(**asdict(f)) for f in BUILTIN + PRESETS]


def from_settings(raw):
    """Stored list of dicts → FieldDefs, adding any built-ins/presets missing from older settings."""
    if not raw:
        return defaults()
    out, seen = [], set()
    for d in raw:
        try:
            f = FieldDef(**{k: d[k] for k in FieldDef.__dataclass_fields__ if k in d})
        except TypeError:
            continue
        if f.key not in seen:
            out.append(f)
            seen.add(f.key)
    for f in defaults():
        if f.key not in seen:
            out.append(f)
    return out


def to_settings(fields):
    return [asdict(f) for f in fields]


def make_key(label, existing):
    base = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") or "field"
    if base in ("is_invoice", ORIGINAL):
        base = f"custom_{base}"
    key, i = base, 2
    while key in existing:
        key, i = f"{base}_{i}", i + 1
    return key


# ---------------------------------------------------------------- document types
# A client's folder holds one type of document. "invoice" is built in (QR codes, e-Fatura); other
# types are for documents that support accounting entries but aren't invoices (bank notes, …): each
# has its own fields and filename. Dates and amounts keep the keys "date" and "total_value" in every
# type, so periods, totals and sorting work the same.
INVOICE = "invoice"
BANK = "bank"


@dataclass
class DocType:
    id: str
    name: str
    fields: list
    separator: str
    original: bool      # append the original filename

    @property
    def invoice(self):
        return self.id == INVOICE


def _core(date_help, amount_help):
    return [FieldDef("date", "Date", date_help, "date", True, True, True, True),
            FieldDef("total_value", "Amount", amount_help, "number", True, True, True, True)]


def bank_fields():
    return _core('The date of the movement ("Data do Movimento"). If there is none, the date of the document.',
                 'The amount moved ("Montante", "Montante Debitado", "Montante Creditado", "Valor"), as a positive '
                 "number.") + [
        FieldDef("invoice_number", "Document no.",
                 'The bank document\'s own number ("Nr.Doc.", "Nº de Documento"). Copy it exactly. Not account '
                 "numbers, IBANs or references of other entities.", "text", True, True, True, False),
        FieldDef("operation", "Operation",
                 'The type of operation as printed, e.g. "Débito Directo SEPA", "Transferência a Crédito", '
                 '"Pagamento de Serviços", "Constituição Dep. Prazo".', "text", True, True, True, False),
        FieldDef("supplier", "Entity",
                 "The other party of the movement: the creditor, beneficiary, payer or service entity "
                 '(e.g. "Nome da Entidade Credora"). Empty if there is none. Never the account holder and never '
                 "the bank itself.", "text", True, True, True, False),
        FieldDef("description", "Description",
                 'The movement\'s description line ("Descritivo do Movimento"), exactly as printed.', "text",
                 False, False, True, False),
        FieldDef("bank", "Bank", "The bank that issued the document.", "text", False, False, True, False),
    ]


def blank_fields():
    """Starting point for a type the user creates: date, amount, number, entity — all editable."""
    return _core("The date of the document.", "The main amount of the document, as a positive number.") + [
        FieldDef("invoice_number", "Document no.", "The document's own number or reference. Copy it exactly.",
                 "text", True, True, True, False),
        FieldDef("supplier", "Entity", "The entity that issued the document, or that it is about.",
                 "text", True, True, True, False),
    ]


def _plain_fields(raw):
    out, seen = [], set()
    for d in raw or []:
        try:
            f = FieldDef(**{k: d[k] for k in FieldDef.__dataclass_fields__ if k in d})
        except TypeError:
            continue
        if f.key not in seen:
            out.append(f)
            seen.add(f.key)
    return out


def _stored_types():
    """{id: dict} of the user's types; the bank type is there from the start."""
    from src.services import settings
    stored = settings.load().get("doc_types")
    if stored is None:
        stored = {BANK: {"name": "Bank documents", "fields": to_settings(bank_fields()),
                         "separator": DEFAULT_SEPARATOR, "original": False}}
        settings.save(doc_types=stored)
    return stored


def get_type(type_id=None):
    from src.services import settings
    prefs = settings.load()
    if type_id and type_id != INVOICE:
        d = _stored_types().get(type_id)
        if d:
            return DocType(type_id, d.get("name") or type_id, _plain_fields(d.get("fields")),
                           d.get("separator") or DEFAULT_SEPARATOR, bool(d.get("original")))
    return DocType(INVOICE, "Invoices", from_settings(prefs.get("fields")),
                   prefs.get("separator") or DEFAULT_SEPARATOR, bool(prefs.get("filename_original")))


def types():
    """Every type, invoices first."""
    return [get_type(INVOICE)] + [get_type(t) for t in _stored_types()]


def save_type(t):
    from src.services import settings
    if t.invoice:
        settings.save(fields=to_settings(t.fields), separator=t.separator, filename_original=bool(t.original))
        return
    stored = dict(_stored_types())
    stored[t.id] = {"name": t.name, "fields": to_settings(t.fields), "separator": t.separator, "original": bool(t.original)}
    settings.save(doc_types=stored)


def create_type(name):
    stored = _stored_types()
    tid = make_key(name, set(stored) | {INVOICE})
    t = DocType(tid, name.strip(), blank_fields(), DEFAULT_SEPARATOR, False)
    save_type(t)
    return t


def delete_type(type_id):
    from src.services import settings
    stored = dict(_stored_types())
    stored.pop(type_id, None)
    settings.save(doc_types=stored)


def load(type_id=None):
    return get_type(type_id).fields


def save(fields, type_id=None):
    t = get_type(type_id)
    t.fields = fields
    save_type(t)


def json_schema(fields, invoice=True):
    """Response schema for Gemini: is_invoice + every enabled field (nullable). For other document
    types (invoice=False): just the fields."""
    props = {"is_invoice": {"type": "boolean",
                            "description": "True only for invoices, receipts, credit notes or similar billing documents."}} if invoice else {}
    for f in fields:
        if not f.enabled:
            continue
        if f.type == "number":
            props[f.key] = {"type": "number", "nullable": True, "description": f.label}
        elif f.type == "date":
            props[f.key] = {"type": "string", "description": f"{f.label}, as YYYY-MM-DD, or empty"}
        else:
            props[f.key] = {"type": "string", "description": f"{f.label}, or empty"}
    if not invoice:
        return {"type": "object", "properties": props, "required": list(props)}
    # A statement can hold several invoices (Via Verde, EDP…): list them too (empty for a single invoice)
    props["invoices"] = {
        "type": "array", "description": "Every invoice in this document when it holds more than one; else empty.",
        "items": {"type": "object", "properties": {
            "supplier": {"type": "string", "description": "Company that issued this invoice"},
            "supplier_nif": {"type": "string", "description": "That company's NIF, digits only, or empty"},
            "invoice_number": {"type": "string", "description": "This invoice's number, exactly as printed"},
            "date": {"type": "string", "description": "This invoice's date, YYYY-MM-DD"},
            "total_value": {"type": "number", "nullable": True, "description": "This invoice's total"},
        }, "required": ["supplier", "supplier_nif", "invoice_number", "date", "total_value"]},
    }
    return {"type": "object", "properties": props, "required": list(props)}


def prompt(fields, invoice=True, type_name=""):
    import datetime
    today = datetime.date.today().isoformat()
    if not invoice:  # documents that support accounting entries but aren't invoices (bank notes, …)
        lines = [
            f"You are reading a single document of the type \"{type_name}\" (often Portuguese), kept by an "
            "accountant as support for accounting entries. It is not necessarily an invoice.",
            f"Today's date is {today}. Documents can be dated anywhere up to today, including this year.",
            "Copy every digit exactly as printed, including years. Never change a year or a number to make it look "
            "more plausible.",
            "Extract the fields below. Only use information printed in THIS document.",
            "If a field is not present, return an empty string (or null for numbers). Never guess or invent values.",
            "Numbers use a dot as decimal separator (1.234,56 → 1234.56). Dates are YYYY-MM-DD.",
            "",
        ]
        for f in fields:
            if f.enabled:
                lines.append(f"- {f.key} ({f.label}, {f.type}): {f.instructions}")
        return "\n".join(lines)
    lines = [
        "You are reading a single document that is usually a supplier invoice (often Portuguese).",
        f"Today's date is {today}. Documents can be dated anywhere up to today, including this year.",
        "Copy every digit exactly as printed, including years. Never change a year or a number to make it look "
        "more plausible.",
        "Portuguese documents usually print dates as YYYY-MM-DD or DD-MM-YYYY; card-terminal slips may use YY-MM-DD. "
        "Never take the year from a document series (e.g. 'FS 2021/171048' is a series, not a date).",
        "Extract the fields below. Only use information printed in THIS document.",
        "If a field is not present, return an empty string (or null for numbers). Never guess or invent values.",
        "Numbers use a dot as decimal separator (1.234,56 → 1234.56). Dates are YYYY-MM-DD.",
        "",
        "- is_invoice: true for invoices, receipts, credit notes or similar billing documents; false for anything "
        "else (a bank note, an email, a screenshot of an app, a statement, a letter…). EVEN WHEN FALSE, still extract "
        "what the document shows — the accountant keeps it as support for an entry: its date, its main amount, its own "
        "number or reference, and as supplier the other party it is about (who was paid or who paid: the creditor, "
        "beneficiary or payer; for a bank document never the bank itself or the account holder, unless there is no "
        "other party). Leave a field empty only when the document really doesn't show it.",
    ]
    for f in fields:
        if f.enabled:
            lines.append(f"- {f.key} ({f.label}, {f.type}): {f.instructions}")
    lines.append("- invoices: some documents hold SEVERAL invoices (e.g. a Via Verde statement with invoices from "
                 "different companies, or an EDP bill with a separate invoice for the audiovisual contribution); each "
                 "has its own number, total and usually its own QR code. Then list every one of them (supplier, "
                 "supplier_nif, invoice_number, date, total_value), and use the document's own date, total to pay and "
                 "number for the fields above. For an ordinary single invoice, return an empty list.")
    return "\n".join(lines)


# ---------------------------------------------------------------- formatting
def display_value(field, value):
    """Value as shown in the form / filename: dates 2026.10.06, numbers 60000.00."""
    if value is None:
        return ""
    if field.type == "number" and isinstance(value, (int, float)):
        return f"{value:.2f}"
    if field.type == "date":
        return str(value).replace("-", ".")
    return str(value)


def parse_value(field, text):
    """Form text → stored value (numbers as float when possible, dates as YYYY-MM-DD)."""
    text = (text or "").strip()
    if not text:
        return None if field.type == "number" else ""
    if field.type == "number":
        t = text.replace("€", "").replace("$", "").replace(" ", "")
        if "," in t and "." in t:
            t = t.replace(".", "").replace(",", ".") if t.rfind(",") > t.rfind(".") else t.replace(",", "")
        elif "," in t:
            t = t.replace(",", ".")
        try:
            return float(t)
        except ValueError:
            return text
    if field.type == "date":
        m = re.fullmatch(r"(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})", text)
        if m:
            y, mo, d = m.groups()
            return f"{y}-{int(mo):02d}-{int(d):02d}"
    return text


FORBIDDEN = re.compile(r'[<>:"/\\|?*]')


def separator_problem(sep):
    """None if `sep` can be used between filename parts, else a short reason."""
    if sep == "":
        return __import__("src.services.i18n", fromlist=["tr"]).tr("The separator can't be empty.")
    if FORBIDDEN.search(sep) or any(ord(c) < 32 for c in sep):
        return 'Windows doesn\'t allow  < > : " / \\ | ? *  in file names.'
    if len(sep) > 10:
        return __import__("src.services.i18n", fromlist=["tr"]).tr("Keep the separator short (10 characters at most).")
    if sep.strip(" .") == "" and sep != " ":
        return __import__("src.services.i18n", fromlist=["tr"]).tr("Use at least one visible character (or a single space).")
    return None


def build_filename(values, original_filename, fields, filename_keys, separator):
    """New filename from the chosen fields, or None if empty."""
    by_key = {f.key: f for f in fields}
    parts = []
    for key in filename_keys:
        if key == ORIGINAL:
            continue
        f = by_key.get(key)
        if not f or not f.enabled:
            continue
        text = FORBIDDEN.sub("_", display_value(f, values.get(key))).strip().rstrip(". ")
        if text:
            parts.append(text)
    name = separator.join(parts)
    if ORIGINAL in filename_keys:
        original = __import__("os").path.splitext(original_filename)[0]
        joiner = "_" if separator == " " else separator
        name = f"{name}{joiner}{original}" if name else original
    ext = __import__("os").path.splitext(original_filename)[1].lower() or ".pdf"
    return f"{name}{ext}" if name else None


def parse_filename(filename, fields, filename_keys, separator):
    """Reverse of build_filename. Returns values or None if the name doesn't fit the pattern."""
    if separator == " ":
        return None  # spaces also occur inside values, so this can't be parsed reliably
    stem = __import__("os").path.splitext(filename)[0]
    by_key = {f.key: f for f in fields}
    keys = [k for k in filename_keys if k == ORIGINAL or (k in by_key and by_key[k].enabled)]
    parts = stem.split(separator)
    if ORIGINAL in keys and len(parts) > len(keys):  # the original name may itself contain the separator
        parts = parts[:len(keys) - 1] + [separator.join(parts[len(keys) - 1:])]
    if len(parts) != len(keys):
        return None
    values = {}
    for key, text in zip(keys, parts):
        if key == ORIGINAL:
            continue
        f = by_key[key]
        v = parse_value(f, text)
        if f.type == "number" and not isinstance(v, float):
            return None
        if f.type == "date" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(v)):
            return None
        values[key] = v
    return values


def filename_keys(fields, include_original):
    keys = [f.key for f in fields if f.enabled and f.in_filename]
    return keys + [ORIGINAL] if include_original else keys
