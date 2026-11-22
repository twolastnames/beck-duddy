#!/usr/bin/env python3
"""Insert card‑action classifications into the knowledge database.

The script expects a JSON file (or stdin) containing a list of classification
records.  Each record must have the following keys:

    {
        "card_name": "Name of the card as it appears in the descriptions table",
        "action":    "standardized action verb (e.g. \"draw\", \"counter\")",
        "object":    "standardized object noun (e.g. \"card\", \"spell\")",
        "detail":    "optional free‑form detail string (may be empty or omitted)"
    }

The script validates that the referenced card exists, de‑duplicates records,
and inserts them into the ``relationships`` table using ``INSERT OR IGNORE``.
Errors (missing cards, malformed entries, etc.) are written to a log file so
they can be reviewed and retried.

Typical usage:

    python bin/classify_cards.py knowledge.db classifications.json

If the JSON file is omitted, the script reads from STDIN, which makes it easy
to pipe output from an external AI service.
"""

import argparse
import json
import sys
import sqlite3
from pathlib import Path
from typing import List, Dict, Any

LOG_FILE = "classification_errors.log"


def die(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    sys.exit(1)


def load_classifications(path: Path) -> List[Dict[str, Any]]:
    """Load JSON classification data from a file or stdin."""
    try:
        if path == Path("-"):
            data = json.load(sys.stdin)
        else:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        if not isinstance(data, list):
            die("classification JSON must be a list of objects")
        return data
    except json.JSONDecodeError as exc:
        die(f"invalid JSON: {exc}")
    except OSError as exc:
        die(f"cannot read classification file: {exc}")


def validate_record(record: Dict[str, Any]) -> bool:
    """Return True if the record contains the required keys and correct types."""
    required = {"card_name", "action", "object"}
    if not required.issubset(record.keys()):
        return False
    if not isinstance(record["card_name"], str):
        return False
    if not isinstance(record["action"], str):
        return False
    if not isinstance(record["object"], str):
        return False
    # ``detail`` is optional; if present it must be a string.
    if "detail" in record and not isinstance(record["detail"], str):
        return False
    return True


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Insert card‑action classifications into the knowledge DB."
    )
    parser.add_argument(
        "database",
        help="Path to the knowledge sqlite3 database (created by construct_knowledge).",
    )
    parser.add_argument(
        "classifications",
        nargs="?",
        default="-",
        help="Path to JSON file with classifications; use '-' or omit to read from STDIN.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="Number of rows to insert per transaction (default: 500).",
    )
    args = parser.parse_args()

    db_path = Path(args.database)
    if not db_path.is_file():
        die(f"database not found: {db_path}")

    classifications_path = Path(args.classifications)

    records = load_classifications(classifications_path)

    # Open DB
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON;")

    # Cache card name → id mapping to avoid repeated look‑ups.
    name_to_id: Dict[str, int] = {}
    cur = conn.execute("SELECT id, name FROM descriptions")
    for row in cur.fetchall():
        name_to_id[row[1]] = row[0]

    to_insert: List[tuple] = []
    errors: List[str] = []

    for idx, rec in enumerate(records, start=1):
        if not validate_record(rec):
            errors.append(f"Record #{idx} malformed: {rec}")
            continue

        card_name = rec["card_name"]
        card_id = name_to_id.get(card_name)
        if card_id is None:
            errors.append(f"Record #{idx} unknown card name: {card_name}")
            continue

        action = rec["action"].strip().lower()
        obj = rec["object"].strip().lower()
        detail = rec.get("detail", "").strip() or None

        to_insert.append((card_id, action, obj, detail))

    # Insert in batches, using INSERT OR IGNORE to avoid duplicates.
    inserted = 0
    try:
        for i in range(0, len(to_insert), args.batch_size):
            batch = to_insert[i : i + args.batch_size]
            conn.executemany(
                """
                INSERT OR IGNORE INTO relationships
                (card_id, action, object, detail)
                VALUES (?, ?, ?, ?)
                """,
                batch,
            )
            conn.commit()
            inserted += len(batch)
    except sqlite3.Error as exc:
        die(f"database error during insertion: {exc}")
    finally:
        conn.close()

    # Write errors to log file
    if errors:
        with open(LOG_FILE, "w", encoding="utf-8") as log:
            for line in errors:
                log.write(line + "\n")
        print(f"{len(errors)} classification errors written to {LOG_FILE}", file=sys.stderr)

    print(f"Inserted {inserted} classification rows (duplicates ignored).")


if __name__ == "__main__":
    main()
