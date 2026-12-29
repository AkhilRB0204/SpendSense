"""
CSV import of bank / card exports: decoding, column mapping, date and amount parsing,
redaction of card and account numbers, and keyword category suggestions.

Pure functions only: nothing here touches the database or the filesystem. The raw upload
is held in memory for the length of one request and never written anywhere.
Every cell is untrusted text; it is cleaned here and rendered as plain text by the UI.
"""
import csv
import io
import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from database.schemas import validate_expense_amount

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 5000
MAX_COLUMNS = 100
MAX_CELL_CHARS = 500
MAX_DESCRIPTION_CHARS = 255
PREVIEW_ROWS = 10
FORMAT_GUESS_ROWS = 50   # rows sampled to guess each column's amount format
AMOUNT_FORMATS = ("dot", "comma")   # "1,234.56" / "1.234,56"


class CsvImportError(ValueError):
    """The file as a whole can't be used (not text, no header, too many rows...)."""


# ---------------------------------------------------------------- reading

_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def clean_cell(value: str) -> str:
    """Untrusted cell -> single-line, trimmed, length-capped text."""
    return _CONTROL.sub(" ", value or "").strip()[:MAX_CELL_CHARS]


def decode(raw: bytes) -> str:
    if b"\x00" in raw:
        raise CsvImportError("This doesn't look like a CSV text file")
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1")


def read_csv(raw: bytes):
    """Returns (headers, records) where records is [(row_number, [cells])].
    Row numbers match what a spreadsheet shows: the header is row 1."""
    text = decode(raw)
    if not text.strip():
        raise CsvImportError("The file is empty")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    headers, records = None, []
    try:
        for i, cells in enumerate(reader, start=1):
            cells = [clean_cell(c) for c in cells]
            if not any(cells):
                continue
            if len(cells) > MAX_COLUMNS:
                raise CsvImportError(f"Row {i} has more than {MAX_COLUMNS} columns")
            if headers is None:
                headers = cells
                continue
            records.append((i, cells))
            if len(records) > MAX_ROWS:
                raise CsvImportError(f"The file has more than {MAX_ROWS} rows; split it into smaller files")
    except csv.Error as e:
        raise CsvImportError(f"Couldn't read the CSV: {e}")
    if headers is None:
        raise CsvImportError("The file is empty")
    if not records:
        raise CsvImportError("The file has a header row but no data rows")
    return headers, records


# ---------------------------------------------------------------- redaction

_SENSITIVE_HEADER = re.compile(r"account|acct|card|iban|routing|sort\s*code|a/c", re.I)
_CARD = re.compile(r"(?<![\dA-Za-z])\d(?:[ -]?\d){12,18}(?![\dA-Za-z])")       # 13-19 digits
_LONG_DIGITS = re.compile(r"(?<![\dA-Za-z])\d{9,}(?![\dA-Za-z])")                # account / routing
_LABELED = re.compile(r"\b(acct|account|acc|a/c|card)(\s*(?:no\.?|number|#|:)?\s*)(\d[\d -]{4,}\d)", re.I)
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]){10,30}\b")


def _mask(s: str) -> str:
    keep = re.sub(r"[^A-Za-z0-9]", "", s)[-4:]
    return f"****{keep}"


def redact(text: str) -> str:
    """Mask card numbers, IBANs and account numbers, keeping only the last 4 characters."""
    text = _IBAN.sub(lambda m: _mask(m.group(0)), text)
    text = _CARD.sub(lambda m: _mask(m.group(0)), text)
    text = _LABELED.sub(lambda m: m.group(1) + m.group(2) + _mask(m.group(3)), text)
    text = _LONG_DIGITS.sub(lambda m: _mask(m.group(0)), text)
    return text


def is_sensitive_header(header: str) -> bool:
    return bool(_SENSITIVE_HEADER.search(header or ""))


def redact_cell(header: str, value: str) -> str:
    """A whole column named like an account/card number is masked outright."""
    if value and is_sensitive_header(header):
        return _mask(value)
    return redact(value)


# ---------------------------------------------------------------- mapping

_GUESS = {
    "date": re.compile(r"date|posted|time", re.I),
    "description": re.compile(r"desc|payee|merchant|memo|detail|narrative|name|transaction", re.I),
    "amount": re.compile(r"amount|amt|debit|value|total", re.I),
}


def guess_mapping(headers):
    """Best guess of {field: column index or None}; the user confirms it in the UI."""
    mapping, used = {}, set()
    for field in ("date", "amount", "description"):
        idx = next((i for i, h in enumerate(headers)
                    if i not in used and _GUESS[field].search(h) and not is_sensitive_header(h)), None)
        mapping[field] = idx
        if idx is not None:
            used.add(idx)
    return mapping


_DEBIT = re.compile(r"debit|withdrawal|money\s*out|paid\s*out|spent", re.I)
_CREDIT = re.compile(r"credit|deposit|money\s*in|paid\s*in|refund", re.I)


def guess_debit_credit(headers):
    """{"debit": i, "credit": j} when the file has separate debit and credit columns, else None."""
    find = lambda rx: next((i for i, h in enumerate(headers) if rx.search(h) and not is_sensitive_header(h)), None)
    debit, credit = find(_DEBIT), find(_CREDIT)
    return {"debit": debit, "credit": credit} if None not in (debit, credit) and debit != credit else None


def is_debit_credit(mapping) -> bool:
    return mapping.get("debit") is not None or mapping.get("credit") is not None


def validate_mapping(headers, mapping):
    if is_debit_credit(mapping):
        fields, names = ("date", "description", "debit", "credit"), "date, description, debit and credit"
    else:
        fields, names = ("date", "description", "amount"), "date, description and amount"
    cols = [mapping.get(f) for f in fields]
    if any(c is None for c in cols):
        raise CsvImportError(f"Choose a column for {names}")
    if len(set(cols)) != len(cols):
        raise CsvImportError(("Date, description, debit and credit must be four different columns"
                              if len(cols) == 4 else "Date, description and amount must be three different columns"))
    if any(c < 0 or c >= len(headers) for c in cols):
        raise CsvImportError("A mapped column doesn't exist in this file")


# ---------------------------------------------------------------- dates

_DATE_FORMATS_MDY = ["%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y", "%m.%d.%Y"]
_DATE_FORMATS_DMY = ["%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%d-%m-%y", "%d.%m.%Y"]
_DATE_FORMATS_ANY = [
    "%Y-%m-%d", "%Y/%m/%d", "%Y%m%d",
    "%d %b %Y", "%d-%b-%Y", "%d-%b-%y", "%b %d %Y", "%b %d, %Y",
    "%d %B %Y", "%B %d %Y", "%B %d, %Y",
]


def parse_date(value: str, day_first: bool = False) -> date:
    s = value.strip()
    if not s:
        raise ValueError("Date is empty")
    # Drop a time of day: "2025-12-15T10:30:00", "12/15/2025 10:30", "2025-12-15 10:30:00Z"
    s = re.split(r"[T ](?=\d{1,2}:\d{2})", s, maxsplit=1)[0].strip()
    formats = (_DATE_FORMATS_DMY if day_first else _DATE_FORMATS_MDY) + _DATE_FORMATS_ANY
    for fmt in formats:
        try:
            d = datetime.strptime(s, fmt).date()
        except ValueError:
            continue
        if not 1900 <= d.year <= 2100:
            break
        return d
    raise ValueError(f"Unrecognized date '{value}'")


# ---------------------------------------------------------------- amounts

_NUMBER = {
    "dot": re.compile(r"^(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$"),     # 1,234.56
    "comma": re.compile(r"^(?:\d{1,3}(?:\.\d{3})+|\d+)(?:,\d+)?$"),   # 1.234,56
}
_FORMAT_LABEL = {"dot": "1,234.56", "comma": "1.234,56"}
_CURRENCY_CODE = re.compile(r"(?i)(?<![a-z])(usd|cad|aud|nzd|eur|gbp|chf|jpy|inr|sek|nok|dkk|mxn|brl|zar)(?![a-z])")


def _strip_currency(value: str) -> str:
    """Drop currency codes and symbols ($, €, £, ¥, ₹, ...) and every kind of space
    (including the non-breaking and thin spaces used as thousands separators)."""
    s = _CURRENCY_CODE.sub("", value)
    return "".join(c for c in s if not c.isspace() and unicodedata.category(c) != "Sc")


def _split_sign(value: str):
    """Return (digits-and-separators, negative, credit_marker) for an amount cell."""
    s = _strip_currency(value.strip())
    negative = credit = False
    if s.startswith("(") and s.endswith(")"):
        negative, s = True, s[1:-1]
    if re.search(r"(?i)dr$", s):
        negative, s = True, s[:-2]
    elif re.search(r"(?i)cr$", s):
        credit, s = True, s[:-2]
    if s.startswith("-"):
        negative, s = True, s[1:]
    elif s.endswith("-"):
        negative, s = True, s[:-1]
    elif s.startswith("+"):
        s = s[1:]
    return s, negative, credit


def parse_number(value: str, amount_format: str = "dot"):
    """Parse an amount cell into (magnitude, negative). Raises ValueError(reason)."""
    if amount_format not in AMOUNT_FORMATS:
        raise ValueError(f"Unknown amount format '{amount_format}'")
    if not value.strip():
        raise ValueError("Amount is empty")
    s, negative, _ = _split_sign(value)
    if not _NUMBER[amount_format].match(s):
        raise ValueError(f"Unrecognized amount '{value}' (amount format {_FORMAT_LABEL[amount_format]})")
    if amount_format == "comma":
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        return Decimal(s), negative
    except InvalidOperation:
        raise ValueError(f"Unrecognized amount '{value}'")


def guess_amount_format(values) -> str:
    """"comma" if the sample reads as 1.234,56-style numbers, else "dot". Ambiguous values
    (e.g. "1,234" or "1.500", which work either way) don't count; the user can always override."""
    votes = {"dot": 0, "comma": 0}
    for v in values:
        s = _split_sign(v)[0]
        if re.fullmatch(r"\d+(?:\.\d{3})*,\d{1,2}|\d{1,3}(?:\.\d{3}){2,}", s):
            votes["comma"] += 1
        elif re.fullmatch(r"\d+(?:,\d{3})*\.\d{1,2}|\d{1,3}(?:,\d{3}){2,}", s):
            votes["dot"] += 1
    return "comma" if votes["comma"] > votes["dot"] else "dot"


def parse_amount(value: str, positive_is_spending: bool = False, amount_format: str = "dot") -> Decimal:
    """Return the spending amount as a positive Decimal, or raise ValueError(reason).

    Accepts currency codes and symbols, spaces, thousands separators (per amount_format), and
    negatives written as -12.50, $-12.50, -$12.50, (12.50), 12.50- or 12.50 DR. By default (most
    bank exports) negative = money out = spending, and positive amounts are deposits/refunds.
    """
    amount, negative = parse_number(value, amount_format)
    # Same rule as manual entry (> 0, <= 1,000,000.00, whole cents), same message
    amount = validate_expense_amount(amount)
    is_spending = negative != positive_is_spending  # XOR
    if not is_spending:
        kind = "positive" if not negative else "negative"
        raise ValueError(f"Amount is {kind}, which this file uses for deposits or refunds, not spending")
    return amount


def parse_debit_credit(debit: str, credit: str, amount_format: str = "dot") -> Decimal:
    """Separate debit and credit columns: a debit is spending (its sign is ignored, since banks
    write debits either way); a credit is a deposit or refund and is rejected with a reason.
    Exactly one of the two must hold a value; a 0 / 0.00 counts as empty."""
    def value(cell):
        if not cell.strip():
            return None
        n, _ = parse_number(cell, amount_format)
        return None if n == 0 else n

    d, c = value(debit), value(credit)
    if d is None and c is None:
        raise ValueError("Debit and credit are both empty")
    if d is not None and c is not None:
        raise ValueError("Both debit and credit have a value; expected one or the other")
    if c is not None:
        raise ValueError("Amount is in the credit column, which is for deposits or refunds, not spending")
    return validate_expense_amount(d)


# ---------------------------------------------------------------- categories

# Checked in order; the first match wins, so more specific rules come first
# ("uber eats" is food before "uber" is transport; "gas & electric" is a utility before "gas").
KEYWORD_RULES = [
    ("rent", ["rent", "landlord", "apartment", "apartments", "property management", "lease", "mortgage", "hoa"]),
    ("utilities", ["electric", "electricity", "gas & electric", "power", "energy", "water", "sewer", "internet",
                   "comcast", "xfinity", "verizon", "at&t", "t-mobile", "spectrum", "utility", "utilities",
                   "pg&e", "con ed", "phone bill", "wireless"]),
    ("food", ["restaurant", "cafe", "café", "coffee", "starbucks", "dunkin", "mcdonald's", "mcdonalds", "burger",
              "pizza", "grocery", "groceries", "supermarket", "whole foods", "trader joe's", "trader joes",
              "safeway", "kroger", "aldi", "publix", "doordash", "uber eats", "grubhub", "chipotle", "bakery",
              "diner", "taco", "sushi", "deli", "bar & grill", "kitchen"]),
    ("transportation", ["uber", "lyft", "taxi", "cab", "shell", "chevron", "exxon", "mobil", "bp", "gas station",
                        "fuel", "gas", "parking", "transit", "metro", "mta", "bart", "train", "amtrak", "airline",
                        "airlines", "toll", "e-zpass", "subway fare"]),
    ("health", ["pharmacy", "cvs", "walgreens", "rite aid", "doctor", "dental", "dentist", "clinic", "hospital",
                "medical", "health", "optometry", "gym", "fitness"]),
    ("entertainment", ["netflix", "spotify", "hulu", "disney+", "disney plus", "hbo", "cinema", "movie", "movies",
                       "theater", "theatre", "amc", "steam", "playstation", "xbox", "nintendo", "concert",
                       "ticketmaster", "eventbrite"]),
    ("shopping", ["amazon", "amzn", "target", "walmart", "costco", "best buy", "ebay", "etsy", "ikea", "mall",
                  "store", "shop", "nordstrom", "macy's", "home depot", "lowe's"]),
]

# A rule matches whichever of the user's own categories has one of these names.
RULE_CATEGORY_NAMES = {
    "rent": {"rent", "housing", "home"},
    "utilities": {"utilities", "utility", "bills"},
    "food": {"food", "dining", "groceries", "restaurants", "food & dining"},
    "transportation": {"transportation", "transport", "travel", "auto", "car", "gas"},
    "health": {"health", "healthcare", "medical", "fitness"},
    "entertainment": {"entertainment", "fun", "subscriptions"},
    "shopping": {"shopping", "retail"},
}
FALLBACK_NAMES = ("other", "misc", "miscellaneous", "uncategorized", "general")

_RULE_PATTERNS = [(rule, re.compile(r"(?<![\w])(?:" + "|".join(re.escape(k) for k in kws) + r")(?![\w])"))
                  for rule, kws in KEYWORD_RULES]


def suggest_category(description: str, categories):
    """categories: [(category_id, name)] belonging to the user. Returns a category_id or None."""
    desc = description.lower()
    by_name = {name.strip().lower(): cid for cid, name in categories}
    # 1. The user's own category name appears in the description ("Rent payment", "Coffee")
    for name, cid in sorted(by_name.items(), key=lambda kv: -len(kv[0])):
        if name and re.search(r"(?<![\w])" + re.escape(name) + r"(?![\w])", desc):
            return cid
    # 2. Keyword rules, mapped onto whichever of the user's categories fits the rule
    for rule, pattern in _RULE_PATTERNS:
        if pattern.search(desc):
            for name in RULE_CATEGORY_NAMES[rule]:
                if name in by_name:
                    return by_name[name]
    # 3. A catch-all category if the user has one; otherwise the user must pick
    return next((by_name[n] for n in FALLBACK_NAMES if n in by_name), None)


# ---------------------------------------------------------------- rows

def clean_description(value: str) -> str:
    return re.sub(r"\s+", " ", redact(clean_cell(value))).strip()[:MAX_DESCRIPTION_CHARS]


def normalize_description(description: str) -> str:
    """Lowercase, punctuation dropped, whitespace collapsed: "STARBUCKS #12" == "Starbucks 12"."""
    return " ".join(re.sub(r"[^\w\s]|_", " ", description.lower()).split())


def duplicate_key(d: date, amount: Decimal, description: str):
    return (d, Decimal(amount).quantize(Decimal("0.01")), normalize_description(description))


def preview(headers, records):
    return {
        "headers": [clean_cell(h) for h in headers],
        "rows": [[redact_cell(headers[i] if i < len(headers) else "", c) for i, c in enumerate(cells)]
                 for _, cells in records[:PREVIEW_ROWS]],
        "total_rows": len(records),
        "mapping": guess_mapping(headers),
        # Separate debit/credit columns, if the headers look like it; the user can switch modes
        "debit_credit": guess_debit_credit(headers),
        # Guessed amount format for every column, so the UI can follow whichever column is chosen
        "amount_formats": [guess_amount_format([cells[i] for _, cells in records[:FORMAT_GUESS_ROWS]
                                                if i < len(cells) and cells[i].strip()])
                           for i in range(len(headers))],
    }


def parse_rows(headers, records, mapping, categories, existing_keys,
               day_first=False, positive_is_spending=False, amount_format="dot"):
    """Parse every data row. Returns {"rows": [...], "errors": [{row, reason}], "duplicates": n}.
    Each row's "duplicate" is None, "existing" or "file" (see mark_duplicates); duplicates are
    shown greyed out and skipped on save."""
    validate_mapping(headers, mapping)
    if amount_format not in AMOUNT_FORMATS:
        raise CsvImportError("Amount format must be 1,234.56 or 1.234,56")
    di, si = mapping["date"], mapping["description"]
    split = is_debit_credit(mapping)
    rows, errors = [], []
    for row_no, cells in records:
        get = lambda i: cells[i] if i < len(cells) else ""
        try:
            d = parse_date(get(di), day_first)
            if split:
                amount = parse_debit_credit(get(mapping["debit"]), get(mapping["credit"]), amount_format)
            else:
                amount = parse_amount(get(mapping["amount"]), positive_is_spending, amount_format)
            desc = clean_description(get(si))
            if not desc:
                raise ValueError("Description is empty")
        except ValueError as e:
            errors.append({"row": row_no, "reason": str(e)})
            continue
        rows.append({
            "row": row_no,
            "date": d.isoformat(),
            "description": desc,
            "amount": float(amount),
            "category_id": suggest_category(desc, categories),
        })
    return {"rows": rows, "errors": errors, "duplicates": mark_duplicates(rows, existing_keys)}


def mark_duplicates(rows, existing_keys) -> int:
    """Flag rows that match one of the user's existing expenses ("existing") or an earlier
    row in the same file ("file"); the first occurrence in the file is kept. Returns the count."""
    seen = set()
    for r in rows:
        key = duplicate_key(date.fromisoformat(r["date"]), str(r["amount"]), r["description"])
        if key in existing_keys:
            r["duplicate"] = "existing"
        elif key in seen:
            r["duplicate"] = "file"
        else:
            r["duplicate"] = None
            seen.add(key)
    return sum(1 for r in rows if r["duplicate"])
