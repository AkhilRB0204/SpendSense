"""CSV import: mapping, date/amount formats, bad rows, redaction, duplicates, size limit,
one-transaction saves and per-user isolation."""
from datetime import date, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

import auth
import csv_import as ci
import mainmenu
from database import models
from database.database import SessionLocal

CATS = [(1, "Food"), (2, "Rent"), (3, "Transportation"), (4, "Utilities"),
        (5, "Entertainment"), (6, "Shopping"), (7, "Health")]


# ------------------------------------------------------------ dates

@pytest.mark.parametrize("text,day_first,expected", [
    ("12/15/2025", False, date(2025, 12, 15)),
    ("12/15/25", False, date(2025, 12, 15)),
    ("12-15-2025", False, date(2025, 12, 15)),
    ("2025-12-15", False, date(2025, 12, 15)),
    ("2025/12/15", False, date(2025, 12, 15)),
    ("20251215", False, date(2025, 12, 15)),
    ("15 Dec 2025", False, date(2025, 12, 15)),
    ("15-Dec-2025", False, date(2025, 12, 15)),
    ("Dec 15, 2025", False, date(2025, 12, 15)),
    ("December 15, 2025", False, date(2025, 12, 15)),
    ("2025-12-15T10:30:00", False, date(2025, 12, 15)),
    ("12/15/2025 10:30", False, date(2025, 12, 15)),
    ("15/12/2025", True, date(2025, 12, 15)),
    ("03/04/2025", True, date(2025, 4, 3)),
    ("03/04/2025", False, date(2025, 3, 4)),
])
def test_date_formats(text, day_first, expected):
    assert ci.parse_date(text, day_first) == expected


@pytest.mark.parametrize("text", ["", "13/45/2025", "yesterday", "15/12/2025", "2025-02-30", "01/01/1800"])
def test_bad_dates(text):
    with pytest.raises(ValueError):
        ci.parse_date(text)  # 15/12/2025 is invalid as month-first


# ------------------------------------------------------------ amounts

@pytest.mark.parametrize("text,expected", [
    ("-12.50", "12.50"),
    ("$-12.50", "12.50"),
    ("-$12.50", "12.50"),
    ("($1,234.56)", "1234.56"),
    ("(12.50)", "12.50"),
    ("12.50-", "12.50"),
    ("12.50 DR", "12.50"),
    ("-1,000,000.00", "1000000.00"),
    ("- $ 7", "7.00"),
    ("-USD 5.25", "5.25"),
])
def test_spending_amounts_default_sign(text, expected):
    assert ci.parse_amount(text) == Decimal(expected)


@pytest.mark.parametrize("text,expected", [("$1,234.56", "1234.56"), ("12.5", "12.50"), ("+40", "40.00")])
def test_positive_is_spending(text, expected):
    assert ci.parse_amount(text, positive_is_spending=True) == Decimal(expected)


@pytest.mark.parametrize("text,positive_is_spending,reason", [
    ("", False, "empty"),
    ("abc", False, "Unrecognized"),
    ("12,50", False, "Unrecognized"),     # European decimal comma
    ("1,23,456.00", False, "Unrecognized"),
    ("-0.00", False, "greater than 0"),
    ("-12.345", False, "2 decimal"),
    ("-1,000,000.01", False, "at most 1,000,000.00"),
    ("-10,000,000,000", False, "at most 1,000,000.00"),
    ("-$10000000000.00", False, "at most 1,000,000.00"),
    ("(10,000,000,000.00)", False, "at most 1,000,000.00"),
    ("10,000,000,000", True, "at most 1,000,000.00"),
    ("25.00", False, "deposits or refunds"),   # positive = deposit in a bank export
    ("12.50 CR", False, "deposits or refunds"),
    ("-25.00", True, "deposits or refunds"),   # negative = refund in a card export
])
def test_bad_amounts(text, positive_is_spending, reason):
    with pytest.raises(ValueError, match=reason):
        ci.parse_amount(text, positive_is_spending)


# ------------------------------------------------------------ redaction

@pytest.mark.parametrize("text,leaked,kept", [
    ("PAYMENT 4111 1111 1111 1111 THANK YOU", "4111 1111", "****1111"),
    ("VISA 4111-1111-1111-1234", "4111-1111", "****1234"),
    ("Transfer to 123456789012", "123456789012", "****9012"),
    ("ACCT# 12345678 ONLINE XFER", "12345678", "****5678"),
    ("Wire GB82WEST12345698765432", "GB82WEST", "****5432"),
])
def test_redacts_card_and_account_numbers(text, leaked, kept):
    out = ci.redact(text)
    assert leaked not in out and kept in out


def test_redaction_leaves_ordinary_text_alone():
    s = "STARBUCKS #12345 SEATTLE WA 12/15 card ending 1234"
    assert ci.redact(s) == s


def test_preview_masks_account_columns_and_card_numbers():
    raw = (b"Date,Description,Amount,Account Number\n"
           b"12/15/2025,COFFEE 4111111111111111,-4.50,00123456\n")
    headers, records = ci.read_csv(raw)
    p = ci.preview(headers, records)
    row = p["rows"][0]
    assert row[3] == "****3456"
    assert "4111111111111111" not in row[1] and "****1111" in row[1]
    assert p["mapping"] == {"date": 0, "description": 1, "amount": 2}


# ------------------------------------------------------------ reading & mapping

def test_reads_semicolon_and_tab_files_and_bom():
    for raw in ("﻿Date;Payee;Amt\n2025-12-01;Shop;-3,00\n".encode("utf-8"),
                b"Posted\tMemo\tDebit\n12/01/2025\tShop\t-3.00\n"):
        headers, records = ci.read_csv(raw)
        assert len(headers) == 3 and records[0][0] == 2


@pytest.mark.parametrize("headers,expected", [
    (["Transaction Date", "Description", "Amount"], {"date": 0, "description": 1, "amount": 2}),
    (["Amount", "Posted Date", "Payee"], {"date": 1, "description": 2, "amount": 0}),
    (["Card No.", "Date", "Merchant", "Debit"], {"date": 1, "description": 2, "amount": 3}),
    (["foo", "bar", "baz"], {"date": None, "description": None, "amount": None}),
])
def test_guess_mapping(headers, expected):
    assert ci.guess_mapping(headers) == expected


def test_custom_mapping_reorders_columns():
    raw = b"Ref,Amt,When,Note\nA1,-9.99,2025-12-02,Netflix\n"
    headers, records = ci.read_csv(raw)
    out = ci.parse_rows(headers, records, {"date": 2, "description": 3, "amount": 1}, CATS, set())
    assert out["rows"][0] | {} == {"row": 2, "date": "2025-12-02", "description": "Netflix",
                                   "amount": 9.99, "category_id": 5, "duplicate": None}


@pytest.mark.parametrize("mapping", [
    {"date": 0, "description": 0, "amount": 1},
    {"date": 0, "description": None, "amount": 1},
    {"date": 0, "description": 1, "amount": 9},
])
def test_invalid_mapping(mapping):
    headers, records = ci.read_csv(b"a,b,c\n1,2,3\n")
    with pytest.raises(ci.CsvImportError):
        ci.parse_rows(headers, records, mapping, CATS, set())


@pytest.mark.parametrize("raw,msg", [
    (b"", "empty"),
    (b"Date,Desc,Amount\n", "no data rows"),
    (b"\x00\x01binary", "CSV text"),
    (b"a,b\n" + b"1,2\n" * (ci.MAX_ROWS + 1), "more than"),
])
def test_unusable_files(raw, msg):
    with pytest.raises(ci.CsvImportError, match=msg):
        ci.read_csv(raw)


def test_bad_rows_are_reported_with_row_number_and_reason():
    raw = (b"Date,Description,Amount\n"
           b"12/01/2025,Good,-5.00\n"
           b"not a date,Bad date,-5.00\n"
           b"12/02/2025,Bad amount,abc\n"
           b"\n"                                  # blank line keeps spreadsheet numbering
           b"12/03/2025,,-5.00\n"
           b"12/04/2025,Deposit,100.00\n"
           b"12/05/2025,Short row\n")
    headers, records = ci.read_csv(raw)
    out = ci.parse_rows(headers, records, {"date": 0, "description": 1, "amount": 2}, CATS, set())
    assert [r["row"] for r in out["rows"]] == [2]
    assert [(e["row"], e["reason"].split()[0]) for e in out["errors"]] == [
        (3, "Unrecognized"), (4, "Unrecognized"), (6, "Description"), (7, "Amount"), (8, "Amount")]


def test_out_of_range_amounts_use_manual_entry_rule():
    """Same validator and message as POST /expenses."""
    from database.schemas import EXPENSE_AMOUNT_MSG
    raw = (b"Date,Description,Amount\n"
           b"12/01/2025,Typo,\"-10,000,000,000.00\"\n"
           b"12/02/2025,Max,\"-1,000,000.00\"\n"
           b"12/03/2025,Just over,-1000000.01\n")
    headers, records = ci.read_csv(raw)
    out = ci.parse_rows(headers, records, {"date": 0, "description": 1, "amount": 2}, CATS, set())
    assert [(r["row"], r["amount"]) for r in out["rows"]] == [(3, 1000000.0)]
    assert out["errors"] == [{"row": 2, "reason": EXPENSE_AMOUNT_MSG}, {"row": 4, "reason": EXPENSE_AMOUNT_MSG}]


def test_duplicates_within_the_same_file_are_flagged():
    raw = (b"Date,Description,Amount\n"
           b"12/01/2025,Coffee,-4.50\n"
           b"12/01/2025,COFFEE ,-4.50\n"      # same after trimming / case
           b"12/01/2025,Coffee,-4.75\n"      # different amount
           b"12/02/2025,Coffee,-4.50\n"      # different date
           b"12/01/2025,Coffee,(4.50)\n"     # same again, other notation
           b"12/05/2025,Lunch,-9.00\n")
    headers, records = ci.read_csv(raw)
    existing = {ci.duplicate_key(date(2025, 12, 5), Decimal("9.00"), "lunch")}
    out = ci.parse_rows(headers, records, {"date": 0, "description": 1, "amount": 2}, CATS, existing)
    assert [r["duplicate"] for r in out["rows"]] == [None, "file", None, None, "file", "existing"]
    assert out["duplicates"] == 3


# ------------------------------------------------------------ categories

@pytest.mark.parametrize("desc,expected", [
    ("UBER EATS 1234", 1),            # food beats transport
    ("UBER TRIP HELP.UBER.COM", 3),
    ("PG&E GAS & ELECTRIC", 4),       # utility beats "gas"
    ("SHELL OIL 5744", 3),
    ("NETFLIX.COM", 5),
    ("AMAZON MKTPLACE", 6),
    ("CVS/PHARMACY #123", 7),
    ("Monthly rent - Oak St", 2),
    ("ZZZ UNKNOWN MERCHANT", None),
])
def test_category_suggestions(desc, expected):
    assert ci.suggest_category(desc, CATS) == expected


def test_category_uses_users_own_names_and_fallback():
    cats = [(10, "Dining"), (11, "Coffee"), (12, "Other")]
    assert ci.suggest_category("BLUE BOTTLE COFFEE", cats) == 11   # user's own name wins
    assert ci.suggest_category("CHIPOTLE 0423", cats) == 10        # rule -> synonym
    assert ci.suggest_category("ZZZ UNKNOWN", cats) == 12          # catch-all


# ------------------------------------------------------------ API

def _mk_user(db, email):
    u = models.User(name=email.split("@")[0], email=email, password="x")
    db.add(u)
    db.commit()
    cats = {}
    for name in ("Food", "Entertainment", "Shopping"):
        c = models.Category(name=name, user_id=u.user_id)
        db.add(c)
        db.commit()
        cats[name] = c.category_id
    return u.user_id, cats


@pytest.fixture(scope="module")
def api():
    db = SessionLocal()
    alice, alice_cats = _mk_user(db, "alice-import@example.com")
    bob, bob_cats = _mk_user(db, "bob-import@example.com")
    # Bob already has an expense identical to a row Alice will import
    db.add(models.Expense(user_id=bob, category_id=bob_cats["Food"], amount=Decimal("4.50"),
                          description="STARBUCKS", expense_date=datetime(2025, 12, 1)))
    db.commit()
    db.close()

    who = {"user_id": alice}
    mainmenu.limiter.enabled = False
    mainmenu.app.dependency_overrides[auth.get_current_user] = lambda: dict(who)
    with TestClient(mainmenu.app) as client:
        yield client, who, {"alice": (alice, alice_cats), "bob": (bob, bob_cats)}
    mainmenu.app.dependency_overrides.clear()
    mainmenu.limiter.enabled = True


CSV = (b"Date,Description,Amount,Card\n"
       b"12/01/2025,STARBUCKS,-4.50,4111111111111111\n"
       b"12/02/2025,NETFLIX.COM,-15.99,4111111111111111\n"
       b"12/03/2025,REFUND,20.00,4111111111111111\n")
MAP = "date_col=0&description_col=1&amount_col=2"


def _expenses(user_id):
    db = SessionLocal()
    try:
        return db.query(models.Expense).filter(models.Expense.user_id == user_id).all()
    finally:
        db.close()


def test_preview_endpoint(api):
    client, who, users = api
    r = client.post("/expenses/import/preview", content=CSV, headers={"Content-Type": "text/csv"})
    assert r.status_code == 200
    body = r.json()
    assert body["total_rows"] == 3 and len(body["rows"]) == 3
    assert body["mapping"] == {"date": 0, "description": 1, "amount": 2}
    assert "4111111111111111" not in r.text


def test_preview_caps_at_ten_rows(api):
    client, *_ = api
    raw = b"Date,Description,Amount\n" + b"12/01/2025,X,-1.00\n" * 25
    assert len(client.post("/expenses/import/preview", content=raw).json()["rows"]) == 10


def test_size_limit(api):
    client, *_ = api
    big = b"Date,Description,Amount\n" + b"12/01/2025,X,-1.00\n" * (ci.MAX_BYTES // 18 + 10)
    assert len(big) > ci.MAX_BYTES
    for path in ("/expenses/import/preview", f"/expenses/import/parse?{MAP}"):
        r = client.post(path, content=big)
        assert r.status_code == 413 and "2 MB" in r.text
    # Streamed without a Content-Length header: still cut off
    r = client.post("/expenses/import/preview", content=iter([big[:ci.MAX_BYTES], b"more"]))
    assert r.status_code == 413
    row = b"12/01/2025,%s,-1.00\n" % (b"x" * 980)   # ~1 KB rows, just under the limit in total
    ok = b"Date,Description,Amount\n" + row * (ci.MAX_BYTES // len(row) - 1)
    assert ci.MAX_BYTES - 2048 < len(ok) <= ci.MAX_BYTES
    assert client.post("/expenses/import/preview", content=ok).status_code == 200


def test_parse_suggests_categories_reports_errors_and_is_per_user(api):
    client, who, users = api
    alice, ac = users["alice"]
    who["user_id"] = alice
    r = client.post(f"/expenses/import/parse?{MAP}", content=CSV)
    body = r.json()
    assert [row["category_id"] for row in body["rows"]] == [ac["Food"], ac["Entertainment"]]
    # Bob's identical STARBUCKS expense is not Alice's duplicate
    assert body["duplicates"] == 0
    assert body["errors"] == [{"row": 4, "reason": "Amount is positive, which this file uses "
                                                   "for deposits or refunds, not spending"}]


def test_commit_saves_skips_duplicates_and_never_touches_other_users(api):
    client, who, users = api
    alice, ac = users["alice"]
    bob, bc = users["bob"]
    bob_before = [(e.expense_id, e.amount, e.description) for e in _expenses(bob)]
    who["user_id"] = alice
    rows = [{"row": 2, "date": "2025-12-01", "description": "STARBUCKS", "amount": 4.5, "category_id": ac["Food"]},
            {"row": 3, "date": "2025-12-02", "description": "NETFLIX 4111 1111 1111 1111",
             "amount": 15.99, "category_id": ac["Entertainment"]}]

    r = client.post("/expenses/import/commit", json={"rows": rows})
    assert r.json() == {"imported": 2, "skipped_duplicates": 0, "skipped_rows": []}
    saved = _expenses(alice)
    assert {e.user_id for e in saved} == {alice}
    assert "4111" not in " ".join(e.description for e in saved)   # re-redacted server side

    # Same rows again: both are now duplicates of Alice's own expenses
    r = client.post("/expenses/import/commit", json={"rows": rows})
    assert r.json() == {"imported": 0, "skipped_duplicates": 2, "skipped_rows": [2, 3]}
    # Re-uploading the file flags STARBUCKS; NETFLIX.COM differs from the saved "NETFLIX ****1111"
    parse = client.post(f"/expenses/import/parse?{MAP}", content=CSV).json()
    assert [r["duplicate"] for r in parse["rows"]] == ["existing", None] and parse["duplicates"] == 1

    assert [(e.expense_id, e.amount, e.description) for e in _expenses(bob)] == bob_before


def test_commit_rejects_other_users_category_and_saves_nothing(api):
    client, who, users = api
    alice, ac = users["alice"]
    bob, bc = users["bob"]
    who["user_id"] = alice
    before = len(_expenses(alice))
    rows = [{"row": 2, "date": "2025-11-01", "description": "OK", "amount": 1, "category_id": ac["Food"]},
            {"row": 3, "date": "2025-11-02", "description": "SNEAKY", "amount": 1, "category_id": bc["Food"]}]
    r = client.post("/expenses/import/commit", json={"rows": rows})
    assert r.status_code == 422 and "row(s): 3" in r.text
    assert len(_expenses(alice)) == before          # all or nothing
    assert all(e.description != "SNEAKY" for e in _expenses(bob))


def test_commit_cannot_set_user_id(api):
    client, who, users = api
    alice, ac = users["alice"]
    bob, _ = users["bob"]
    who["user_id"] = alice
    row = {"date": "2025-10-01", "description": "X", "amount": 1, "category_id": ac["Food"], "user_id": bob}
    assert client.post("/expenses/import/commit", json={"rows": [row]}).status_code == 422


def test_commit_is_one_transaction(api, monkeypatch):
    client, who, users = api
    alice, ac = users["alice"]
    who["user_id"] = alice
    before = len(_expenses(alice))
    from sqlalchemy.orm import Session

    def boom(self):
        raise RuntimeError("db down")
    monkeypatch.setattr(Session, "commit", boom)
    rows = [{"date": f"2025-09-0{i}", "description": f"R{i}", "amount": 1, "category_id": ac["Food"]}
            for i in range(1, 4)]
    r = client.post("/expenses/import/commit", json={"rows": rows})
    monkeypatch.undo()
    assert r.status_code == 500 and "nothing was saved" in r.text
    assert len(_expenses(alice)) == before


@pytest.mark.parametrize("amount", [0, -5, 1000000.01])
def test_commit_validates_amounts(api, amount):
    client, who, users = api
    alice, ac = users["alice"]
    who["user_id"] = alice
    row = {"date": "2025-10-01", "description": "X", "amount": amount, "category_id": ac["Food"]}
    r = client.post("/expenses/import/commit", json={"rows": [row]})
    assert r.status_code == 422 and "1,000,000.00" in r.text


def test_import_requires_login(api):
    client, *_ = api
    saved = mainmenu.app.dependency_overrides.pop(auth.get_current_user)
    try:
        assert client.post("/expenses/import/preview", content=CSV).status_code == 401
        assert client.post("/expenses/import/commit", json={"rows": []}).status_code == 401
    finally:
        mainmenu.app.dependency_overrides[auth.get_current_user] = saved


def test_parse_and_commit_skip_in_file_duplicates(api):
    client, who, users = api
    alice, ac = users["alice"]
    who["user_id"] = alice
    raw = (b"Date,Description,Amount\n"
           b"08/01/2025,Gym,-30.00\n08/01/2025,Gym,-30.00\n08/01/2025,Gym,-30.00\n")
    body = client.post(f"/expenses/import/parse?{MAP}", content=raw).json()
    assert [r["duplicate"] for r in body["rows"]] == [None, "file", "file"] and body["duplicates"] == 2
    # Even if a client sends all three, the server keeps only the first
    rows = [{"row": r["row"], "date": r["date"], "description": r["description"],
             "amount": r["amount"], "category_id": ac["Food"]} for r in body["rows"]]
    r = client.post("/expenses/import/commit", json={"rows": rows})
    assert r.json() == {"imported": 1, "skipped_duplicates": 2, "skipped_rows": [3, 4]}


def test_ten_billion_rejected_on_parse_commit_and_manual_entry(api):
    from database.schemas import EXPENSE_AMOUNT_MSG
    client, who, users = api
    alice, ac = users["alice"]
    who["user_id"] = alice
    raw = b'Date,Description,Amount\n07/01/2025,Typo,"-$10,000,000,000.00"\n07/02/2025,Ok,-1.00\n'
    body = client.post(f"/expenses/import/parse?{MAP}", content=raw).json()
    assert body["errors"] == [{"row": 2, "reason": EXPENSE_AMOUNT_MSG}] and len(body["rows"]) == 1
    row = {"row": 2, "date": "2025-07-01", "description": "Typo", "amount": 10000000000, "category_id": ac["Food"]}
    before = len(_expenses(alice))
    r = client.post("/expenses/import/commit", json={"rows": [row]})
    assert r.status_code == 422 and EXPENSE_AMOUNT_MSG in r.text
    r = client.post("/expenses", json={"category_id": ac["Food"], "amount": 10000000000, "description": "Typo"})
    assert r.status_code == 422 and EXPENSE_AMOUNT_MSG in r.text
    assert len(_expenses(alice)) == before


def test_import_endpoints_are_rate_limited(api):
    client, who, users = api
    who["user_id"] = users["alice"][0]
    limit = int(mainmenu.IMPORT_RATE_LIMIT.split("/")[0])
    calls = [
        lambda: client.post("/expenses/import/preview", content=CSV),
        lambda: client.post(f"/expenses/import/parse?{MAP}", content=CSV),
        # Valid body that reaches the endpoint (another user's category -> 422, nothing saved).
        # Bodies FastAPI rejects before the endpoint runs aren't counted; they cost nothing.
        lambda: client.post("/expenses/import/commit", json={"rows": [
            {"date": "2025-06-01", "description": "X", "amount": 1, "category_id": users["bob"][1]["Food"]}]}),
    ]
    mainmenu.limiter.enabled = True
    mainmenu.limiter.reset()
    try:
        for call in calls:
            codes = [call().status_code for _ in range(limit + 1)]
            assert 429 not in codes[:limit] and codes[limit] == 429
    finally:
        mainmenu.limiter.reset()
        mainmenu.limiter.enabled = False


# ------------------------------------------------------------ amount formats

@pytest.mark.parametrize("text,fmt,expected", [
    ("-1,234.56", "dot", "1234.56"),
    ("-1234.56", "dot", "1234.56"),
    ("-1 234.56", "dot", "1234.56"),            # space thousands
    ("-1 234.56", "dot", "1234.56"),       # non-breaking space
    ("($1,234.56)", "dot", "1234.56"),
    ("-€12.50", "dot", "12.50"),
    ("-1.234,56", "comma", "1234.56"),
    ("-1234,56", "comma", "1234.56"),
    ("-12,5", "comma", "12.50"),
    ("-1 234,56 €", "comma", "1234.56"),
    ("-1 234,56", "comma", "1234.56"),     # narrow no-break space (French exports)
    ("(1.234,56 €)", "comma", "1234.56"),
    ("EUR -7,00", "comma", "7.00"),
    ("-£3", "comma", "3.00"),
    ("₹-1,500.00", "dot", "1500.00"),
    ("CHF (12.00)", "dot", "12.00"),
])
def test_amount_formats(text, fmt, expected):
    assert ci.parse_amount(text, amount_format=fmt) == Decimal(expected)


@pytest.mark.parametrize("text,fmt", [
    ("-12,50", "dot"),          # decimal comma read as 1,234.56-style
    ("-1.234,56", "dot"),
    ("-1,234.56", "comma"),
    ("-1.23.4", "comma"),
])
def test_amount_in_the_wrong_format_is_unrecognized(text, fmt):
    with pytest.raises(ValueError, match="Unrecognized amount"):
        ci.parse_amount(text, amount_format=fmt)


@pytest.mark.parametrize("values,expected", [
    (["-12.50", "-1,234.56", "-3.99"], "dot"),
    (["-12,50", "-1.234,56", "-3,99"], "comma"),
    (["(1.234,56 €)", "-7,00"], "comma"),
    (["-1,500", "-2,250"], "dot"),             # ambiguous: no evidence, default
    (["-1.234.567", "-5"], "comma"),
    ([], "dot"),
])
def test_guess_amount_format(values, expected):
    assert ci.guess_amount_format(values) == expected


def test_wrong_guess_is_overridden_by_the_user():
    # Whole-euro amounts with dot thousands: "1.500" looks like 1.5 in the default format
    raw = b"Datum;Beschreibung;Betrag\n01.12.2025;Miete;-1.500\n02.12.2025;Strom;-2.250\n"
    headers, records = ci.read_csv(raw)
    assert ci.preview(headers, records)["amount_formats"][2] == "dot"   # the (wrong) guess
    mapping = {"date": 0, "description": 1, "amount": 2}
    wrong = ci.parse_rows(headers, records, mapping, CATS, set(), day_first=True)
    assert [r["amount"] for r in wrong["rows"]] == [1.5, 2.25]   # plausible but wrong: why the format is always shown
    right = ci.parse_rows(headers, records, mapping, CATS, set(), day_first=True, amount_format="comma")
    assert [r["amount"] for r in right["rows"]] == [1500.0, 2250.0] and right["errors"] == []


def test_preview_guesses_format_per_column_and_debit_credit_columns():
    raw = (b"Date,Description,Debit,Credit,Balance\n"
           b"01/12/2025,Rent,\"1.200,00\",,\"3.000,00\"\n"
           b"02/12/2025,Refund,,\"25,50\",\"3.025,50\"\n")
    p = ci.preview(*ci.read_csv(raw))
    assert p["debit_credit"] == {"debit": 2, "credit": 3}
    assert p["amount_formats"][2:] == ["comma", "comma", "comma"]
    assert ci.preview(*ci.read_csv(CSV))["debit_credit"] is None


# ------------------------------------------------------------ debit / credit columns

DC_MAP = {"date": 0, "description": 1, "debit": 2, "credit": 3}


def _dc(lines, fmt="dot"):
    raw = ("Date,Description,Debit,Credit\n" + "\n".join(lines) + "\n").encode()
    return ci.parse_rows(*ci.read_csv(raw), DC_MAP, CATS, set(), amount_format=fmt)


def test_debit_is_spending_credit_is_rejected():
    out = _dc(["12/01/2025,Groceries,45.10,", "12/02/2025,Refund,,20.00",
               "12/03/2025,Coffee,-4.50,", "12/04/2025,Cinema,($12.00),", "12/05/2025,Pharmacy,7.25,0.00"])
    assert [(r["row"], r["amount"]) for r in out["rows"]] == [(2, 45.10), (4, 4.50), (5, 12.00), (6, 7.25)]
    assert out["errors"] == [{"row": 3, "reason": "Amount is in the credit column, which is for deposits "
                                                  "or refunds, not spending"}]


@pytest.mark.parametrize("line,reason", [
    ("12/01/2025,Odd,10.00,5.00", "Both debit and credit have a value"),
    ("12/01/2025,Odd,,", "Debit and credit are both empty"),
    ("12/01/2025,Odd,0.00,0", "Debit and credit are both empty"),
    ("12/01/2025,Odd,abc,", "Unrecognized amount"),
    ("12/01/2025,Odd,,abc", "Unrecognized amount"),
    ("12/01/2025,Odd,12.345,", "2 decimal"),
    ("12/01/2025,Odd,\"10,000,000,000\",", "at most 1,000,000.00"),
])
def test_debit_credit_edge_cases(line, reason):
    out = _dc([line])
    assert out["rows"] == [] and reason in out["errors"][0]["reason"]


def test_debit_credit_with_decimal_comma():
    out = _dc(['12/01/2025,Miete,"1.200,50",', '12/02/2025,Erstattung,,"9,99"'], fmt="comma")
    assert [r["amount"] for r in out["rows"]] == [1200.50] and "credit column" in out["errors"][0]["reason"]


@pytest.mark.parametrize("mapping,msg", [
    ({"date": 0, "description": 1, "debit": 2, "credit": None}, "debit and credit"),
    ({"date": 0, "description": 1, "debit": 2, "credit": 2}, "four different columns"),
    ({"date": 0, "description": 1, "debit": 2, "credit": 9}, "doesn't exist"),
])
def test_invalid_debit_credit_mapping(mapping, msg):
    headers, records = ci.read_csv(b"a,b,c,d\n1,2,3,4\n")
    with pytest.raises(ci.CsvImportError, match=msg):
        ci.parse_rows(headers, records, mapping, CATS, set())


# ------------------------------------------------------------ in-file duplicates, normalized

def test_in_file_duplicates_use_normalized_description():
    raw = (b"Date,Description,Amount\n"
           b"12/01/2025,Starbucks #12,-4.50\n"
           b"12/01/2025,STARBUCKS 12,$-4.50\n"        # same after case / punctuation
           b"12/01/2025,starbucks  #12.,(4.50)\n"     # same again
           b"12/01/2025,Starbucks #13,-4.50\n")       # different store
    out = ci.parse_rows(*ci.read_csv(raw), {"date": 0, "description": 1, "amount": 2}, CATS, set())
    assert [r["duplicate"] for r in out["rows"]] == [None, "file", "file", None]
    assert out["duplicates"] == 2


# ------------------------------------------------------------ endpoints

def test_parse_endpoint_debit_credit_and_comma_format(api):
    client, who, users = api
    who["user_id"] = users["alice"][0]
    raw = (b"Datum;Text;Soll;Haben\n"
           b"01.11.2025;Supermarkt;\"1.234,56\";\n"
           b"02.11.2025;Gutschrift;;\"10,00\"\n"
           b"03.11.2025;Beides;\"5,00\";\"5,00\"\n")
    q = "date_col=0&description_col=1&debit_col=2&credit_col=3&amount_mode=debit_credit&amount_format=comma&day_first=true"
    body = client.post(f"/expenses/import/parse?{q}", content=raw).json()
    assert [(r["date"], r["amount"]) for r in body["rows"]] == [("2025-11-01", 1234.56)]
    assert [e["row"] for e in body["errors"]] == [3, 4]
    # The debit/credit mode needs both columns; the amount format must be one of the two
    assert client.post("/expenses/import/parse?date_col=0&description_col=1&debit_col=2&amount_mode=debit_credit",
                       content=raw).status_code == 400
    assert client.post(f"/expenses/import/parse?{MAP}&amount_format=space", content=CSV).status_code == 422


def test_user_can_keep_flagged_duplicates(api):
    client, who, users = api
    alice, ac = users["alice"]
    who["user_id"] = alice
    raw = (b"Date,Description,Amount\n"
           b"07/01/2025,Parking,-3.00\n07/01/2025,PARKING.,-3.00\n07/01/2025,Parking,-3.00\n")
    body = client.post(f"/expenses/import/parse?{MAP}", content=raw).json()
    assert [r["duplicate"] for r in body["rows"]] == [None, "file", "file"] and body["duplicates"] == 2
    rows = [{"row": r["row"], "date": r["date"], "description": r["description"], "amount": r["amount"],
             "category_id": ac["Food"], "keep_duplicate": r["row"] == 3} for r in body["rows"]]
    r = client.post("/expenses/import/commit", json={"rows": rows})
    assert r.json() == {"imported": 2, "skipped_duplicates": 1, "skipped_rows": [4]}
    # Re-importing flags all three against the now-existing expenses; keeping one saves just that one
    body = client.post(f"/expenses/import/parse?{MAP}", content=raw).json()
    assert [r["duplicate"] for r in body["rows"]] == ["existing"] * 3
    keep = [{"row": 2, "date": "2025-07-01", "description": "Parking", "amount": 3.0,
             "category_id": ac["Food"], "keep_duplicate": True}]
    assert client.post("/expenses/import/commit", json={"rows": keep}).json()["imported"] == 1
    assert sum(1 for e in _expenses(alice) if e.description.lower().startswith("parking")) == 3
