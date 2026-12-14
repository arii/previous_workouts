#!/usr/bin/env python3
"""Write a chosen past workout into the current HRM exercise Google Doc in place.

Reads the sanitized history JSON, builds the exact doc shape the HRM
dashboard parses (one table, one row, 4-6 columns: timing header line +
exercise lines per cell), and either prints the planned table
(dry run, default) or applies it and reads the doc back to verify.

Refuses instead of guessing: unknown date, multiple workouts on one
date without --index, more than 6 phases, or a token without write
scope. Workouts with fewer than 4 phases are padded with empty
columns up to 4 and the padding is reported.
"""
import argparse
import json
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_PATH = os.path.join(REPO_ROOT, "exercise_data",
                         "workout_history_data_categorized.json")
MIN_COLS = 4
MAX_COLS = 6


def load_history():
    with open(DATA_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def pick_workout(data, date, index):
    daily = data.get("daily_workouts", {})
    matches = daily.get(date, [])
    if not matches:
        return None, f"no workout found for date {date}"
    if len(matches) > 1 and index is None:
        files = ", ".join(w.get("filename", "?") for w in matches)
        return None, (f"{len(matches)} workouts on {date} ({files}); "
                       "re-run with --index to choose one")
    if index is not None and not (0 <= index < len(matches)):
        return None, f"--index {index} out of range ({len(matches)} on {date})"
    return matches[index or 0], None


def build_columns(workout):
    """(columns, padded) where each column is [header, exercise, ...]."""
    phases = workout.get("phases", [])
    if len(phases) > MAX_COLS:
        return None, f"{len(phases)} phases exceeds {MAX_COLS}-column doc shape"
    columns = [[p.get("phase", "")] + list(p.get("exercises", []))
               for p in phases]
    padded = 0
    while len(columns) < MIN_COLS:
        columns.append([""])
        padded += 1
    return columns, padded


def check_shape(columns):
    if not (MIN_COLS <= len(columns) <= MAX_COLS):
        return f"need {MIN_COLS}-{MAX_COLS} columns, have {len(columns)}"
    return None


def print_plan(workout, columns, padded):
    print(f"date: {workout.get('date')}  file: {workout.get('filename')}")
    print(f"columns: {len(columns)} (padded with {padded} empty)")
    for i, col in enumerate(columns):
        print(f"--- col {i} ---")
        for line in col:
            print(f"  {line}")
    err = check_shape(columns)
    print("shape check:", "OK single-row "
          f"{len(columns)}-col table" if not err else f"FAIL: {err}")
    return err


def load_creds():
    from google.oauth2.credentials import Credentials
    token_file = os.path.join(REPO_ROOT, "exercise_data", "token.json")
    return Credentials.from_authorized_user_file(token_file)


def docs_service(creds):
    from googleapiclient.discovery import build
    return build("docs", "v1", credentials=creds)


def find_table(doc):
    for el in doc.get("body", {}).get("content", []):
        if "table" in el:
            return el
    return None


def read_back(svc, doc_id):
    doc = svc.documents().get(documentId=doc_id).execute()
    tables = [el for el in doc.get("body", {}).get("content", []) if "table" in el]
    if len(tables) != 1:
        return f"expected 1 table, found {len(tables)}"
    rows = tables[0]["table"]["tableRows"]
    if len(rows) != 1:
        return f"expected 1 row, found {len(rows)}"
    ncols = len(rows[0]["tableCells"])
    if not (MIN_COLS <= ncols <= MAX_COLS):
        return f"expected {MIN_COLS}-{MAX_COLS} columns, found {ncols}"
    return None


def live_write(svc, doc_id, columns):
    doc = svc.documents().get(documentId=doc_id).execute()
    table = find_table(doc)
    if table is None:
        return "no table found in doc; refusing to create a new layout"
    start, end = table["startIndex"], table["endIndex"]
    rows = table["table"]["tableRows"]
    same_shape = len(rows) == 1 and len(rows[0]["tableCells"]) == len(columns)
    if not same_shape:
        svc.documents().batchUpdate(documentId=doc_id, body={"requests": [
            {"deleteContentRange": {"range": {
                "startIndex": start, "endIndex": end}}},
            {"insertTable": {
                "location": {"index": start},
                "rows": 1, "columns": len(columns)}}]}).execute()
        doc = svc.documents().get(documentId=doc_id).execute()
        cells = find_table(doc)["table"]["tableRows"][0]["tableCells"]
        shift = 0
        for cell, col in zip(cells, columns):
            at = cell["startIndex"] + 1 + shift
            text = "\n".join(col) + "\n"
            svc.documents().batchUpdate(documentId=doc_id, body={"requests": [
                {"insertText": {"location": {"index": at},
                                "text": text}}]}).execute()
            shift += len(text)
    else:
        cells = rows[0]["tableCells"]
        svc.documents().batchUpdate(documentId=doc_id, body={"requests": [
            {"deleteContentRange": {"range": {
                "startIndex": c["startIndex"],
                "endIndex": c["endIndex"] - 1}}} for c in cells]}).execute()
        doc = svc.documents().get(documentId=doc_id).execute()
        cells = find_table(doc)["table"]["tableRows"][0]["tableCells"]
        for cell, col in zip(cells, columns):
            text = "\n".join(col) + "\n"
            svc.documents().batchUpdate(documentId=doc_id, body={"requests": [
                {"insertText": {"location": {"index": cell["startIndex"] + 1},
                                "text": text}}]}).execute()
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--date", help="workout date YYYY-MM-DD (default: latest)")
    ap.add_argument("--index", type=int, default=None,
                    help="which workout when a date has several")
    ap.add_argument("--doc-id", default=os.environ.get("GOOGLE_DRIVE_FILE_ID"),
                    help="target doc (default: $GOOGLE_DRIVE_FILE_ID)")
    ap.add_argument("--live", action="store_true",
                    help="actually write (default is dry run)")
    args = ap.parse_args()

    data = load_history()
    date = args.date
    if not date:
        dates = sorted(data.get("daily_workouts", {}))
        if not dates:
            print("FAIL: no workouts in history", file=sys.stderr)
            return 1
        date = dates[-1]
    workout, err = pick_workout(data, date, args.index)
    if err:
        print(f"FAIL: {err}", file=sys.stderr)
        return 1
    columns, padded_or_err = build_columns(workout)
    if columns is None:
        print(f"FAIL: {padded_or_err}", file=sys.stderr)
        return 1
    padded = padded_or_err

    if not args.live:
        print("DRY RUN -- no doc touched")
        return 0 if print_plan(workout, columns, padded) is None else 1

    if not args.doc_id:
        print("FAIL: no doc id (set GOOGLE_DRIVE_FILE_ID)", file=sys.stderr)
        return 1
    creds = load_creds()
    if "https://www.googleapis.com/auth/documents" not in (creds.scopes or []):
        print("FAIL: token is read-only; re-consent with documents "
              "write scope before --live", file=sys.stderr)
        return 1
    svc = docs_service(creds)
    err = live_write(svc, args.doc_id, columns)
    if err:
        print(f"FAIL: {err}", file=sys.stderr)
        return 1
    err = read_back(svc, args.doc_id)
    if err:
        print(f"WRITE APPLIED BUT READ-BACK FAILED: {err}", file=sys.stderr)
        return 1
    print(f"OK: wrote {date} and read back 1 row x {len(columns)} cols")
    return 0


if __name__ == "__main__":
    sys.exit(main())
