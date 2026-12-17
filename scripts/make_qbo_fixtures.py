"""Write the recorded QuickBooks Online exchanges in tests/fixtures/quickbooks/.

There is no QuickBooks sandbox behind this build yet, so these are built from the documented
shapes of the Accounting API v3 (JournalEntry create and query, Preferences, the Fault body)
and the OAuth 2.0 token endpoint, for the running example's Dec 28 journal: Bluewater's final
freight bill and the landed cost true-up. Replace them with real recordings from a sandbox
company when one exists: same file names, same exchanges.

    python3 scripts/make_qbo_fixtures.py
"""
from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "quickbooks"
MV = "75"
NOTE = ("Built from the documented QuickBooks Online Accounting API v3 and OAuth 2.0 token response shapes "
        "(no sandbox company yet); ids, tokens and times are made up. {{request_id}} and {{doc_number}} are "
        "filled in by tests/support/qbo.py.")
QUERY = "select * from JournalEntry where DocNumber = '{{doc_number}}'"


def token(refresh="RT1-sandbox-0001", access="eyJ.sandbox-access-0001"):
    return {"request": {"method": "POST", "url": "token"},
            "response": {"status": 200, "body": {"token_type": "bearer", "expires_in": 3600,
                                                 "x_refresh_token_expires_in": 8726400,
                                                 "refresh_token": refresh, "access_token": access}}}


def preferences(close="2026-11-30"):
    prefs = {"AccountingInfoPrefs": {"TrackDepartments": False, "ClassTrackingPerTxn": False,
                                     "CustomerTerminology": "Customers"},
             "CurrencyPrefs": {"MultiCurrencyEnabled": False, "HomeCurrency": {"value": "USD"}},
             "domain": "QBO", "sparse": False, "Id": "1", "SyncToken": "6",
             "MetaData": {"CreateTime": "2026-09-01T09:12:44-07:00", "LastUpdatedTime": "2026-12-10T16:02:11-08:00"}}
    if close:
        prefs["AccountingInfoPrefs"]["BookCloseDate"] = close
    return {"request": {"method": "GET", "url": "preferences", "query": {"minorversion": MV}},
            "response": {"status": 200, "body": {"Preferences": prefs, "time": "2026-12-28T22:00:01.118-08:00"}}}


def journal(note="TrueMargin daily summary {{doc_number}}; request {{request_id}}; entries 13, 14", total=4485.00,
            jid="1482"):
    return {"Adjustment": False, "TotalAmt": total, "domain": "QBO", "sparse": False, "Id": jid, "SyncToken": "0",
            "MetaData": {"CreateTime": "2026-12-28T22:00:03-08:00", "LastUpdatedTime": "2026-12-28T22:00:03-08:00"},
            "DocNumber": "{{doc_number}}", "TxnDate": "2026-12-28", "PrivateNote": note,
            "CurrencyRef": {"value": "USD", "name": "United States Dollar"},
            "Line": [
                {"Id": "0", "Description": "TrueMargin 2000", "Amount": 4485.00, "DetailType": "JournalEntryLineDetail",
                 "JournalEntryLineDetail": {"PostingType": "Credit",
                                            "Entity": {"Type": "Vendor", "EntityRef": {"value": "58", "name": "Bluewater Freight"}},
                                            "AccountRef": {"value": "33", "name": "Accounts Payable (A/P)"}}},
                {"Id": "1", "Description": "TrueMargin 1310", "Amount": 280.98, "DetailType": "JournalEntryLineDetail",
                 "JournalEntryLineDetail": {"PostingType": "Debit", "AccountRef": {"value": "39", "name": "Inventory Asset"}}},
                {"Id": "2", "Description": "TrueMargin 2100", "Amount": 4200.00, "DetailType": "JournalEntryLineDetail",
                 "JournalEntryLineDetail": {"PostingType": "Debit", "AccountRef": {"value": "41", "name": "Accrued Freight"}}},
                {"Id": "3", "Description": "TrueMargin 5010", "Amount": 4.02, "DetailType": "JournalEntryLineDetail",
                 "JournalEntryLineDetail": {"PostingType": "Debit",
                                            "AccountRef": {"value": "88", "name": "Landed Cost Variance"}}}]}


CREATE = {"method": "POST", "url": "journalentry", "query": {"requestid": "{{request_id}}", "minorversion": MV}}
LOOKUP = {"method": "GET", "url": "query", "query": {"query": QUERY, "minorversion": MV}}


def created():
    return {"request": CREATE, "response": {"status": 200, "body": {"JournalEntry": journal(),
                                                                    "time": "2026-12-28T22:00:03.512-08:00"}}}


def timed_out():
    return {"request": CREATE, "timeout": True}


def found(*jes):
    return {"request": LOOKUP, "response": {"status": 200, "body": {
        "QueryResponse": {"JournalEntry": list(jes), "startPosition": 1, "maxResults": len(jes)},
        "time": "2026-12-28T23:00:02.007-08:00"}}}


def empty():
    return {"request": LOOKUP, "response": {"status": 200, "body": {"QueryResponse": {},
                                                                    "time": "2026-12-28T23:00:02.007-08:00"}}}


def fault(status, ftype, code, message, detail):
    return {"status": status, "body": {"Fault": {"Error": [{"Message": message, "Detail": detail, "code": code,
                                                            "element": ""}], "type": ftype},
                                       "time": "2026-12-28T22:00:03.512-08:00"}}


RECORDINGS = {
    "success.json": [token(), preferences(), created()],
    "timeout_then_found.json": [token(), preferences(), timed_out(), found(journal())],
    "timeout_then_not_found.json": [token(), preferences(), timed_out(), empty(), preferences(), created()],
    "token_refresh.json": [
        token(),
        preferences(),
        {"request": CREATE, "response": fault(401, "AUTHENTICATION", "3200", "message=AuthenticationFailed; "
                                              "errorCode=003200; statusCode=401", "Token expired")},
        token("RT1-sandbox-0002", "eyJ.sandbox-access-0002"),
        created()],
    "reconnect.json": [{"request": {"method": "POST", "url": "token"},
                        "response": {"status": 400, "body": {"error": "invalid_grant",
                                                             "error_description": "Token has been expired or revoked."}}}],
    "closed_period.json": [token(), preferences("2026-12-31")],
    "not_ours.json": [token(), preferences(), timed_out(),
                      found(journal("Freight adjustment entered by hand", 285.00, "1477"))],
    "rejected.json": [token(), preferences(), {"request": CREATE, "response": fault(
        400, "ValidationFault", "2500", "Invalid Reference Id",
        "Invalid Reference Id : Accounts element id 88 not found")}],
    "throttled.json": [token(), preferences(), {"request": CREATE, "response": {
        "status": 429, "body": "<html><body>Too Many Requests</body></html>"}}],
    "server_error.json": [token(), preferences(), {"request": CREATE, "response": fault(
        503, "SERVICE", "10000", "An application error has occurred while processing your request",
        "System Failure Error: Service Unavailable")}],
}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, exchanges in RECORDINGS.items():
        (OUT / name).write_text(json.dumps({"_note": NOTE, "exchanges": exchanges}, indent=1) + "\n")
    print(f"wrote {len(RECORDINGS)} recordings to {OUT}")


if __name__ == "__main__":
    main()
