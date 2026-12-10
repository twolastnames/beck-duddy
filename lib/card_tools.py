"""Read-only lookups in the card knowledge database for the chat assistant.

These are the only ways the chat assistant and the deck import (decks.py) can
reach the database built by bin/construct_knowledge and classified by
bin/classify_cards. Nothing in this module talks to an AI model: it holds the
lookup functions, the descriptions of them that are offered to the model as
tools, and call_tool() to run one.

The database is opened read-only, every value coming from the model is passed
to SQL as a parameter, and every result is limited in size.

Every card returned carries "owned": the number of copies in the printings
table, which is how the assistant tells owned cards from the rest.
"""

import sqlite3
from pathlib import Path

DEFAULT_LIMIT = 20
MAX_LIMIT = 50
NAME_MATCHES = 5

COLOR_NAMES = {"white": "W", "blue": "U", "black": "B", "red": "R", "green": "G"}
CARD_TYPES = (
    "Creature", "Planeswalker", "Instant", "Sorcery",
    "Enchantment", "Artifact", "Land", "Battle",
)

OWNED_COUNT = "(SELECT COUNT(*) FROM printings p WHERE p.card_id = d.id)"
COLOR_LIST = "(SELECT GROUP_CONCAT(c.color, '') FROM colors c WHERE c.card_id = d.id)"
IS_OWNED = "EXISTS (SELECT 1 FROM printings p WHERE p.card_id = d.id)"
HAS_COLOR = "EXISTS (SELECT 1 FROM colors c WHERE c.card_id = d.id AND c.color = ?)"
NO_COLOR = "NOT EXISTS (SELECT 1 FROM colors c WHERE c.card_id = d.id)"

CARD_SELECT = (
    "SELECT d.id, d.name, d.cost, d.value, d.type, d.text, d.power, d.toughness, "
    f"{OWNED_COUNT} AS owned, {COLOR_LIST} AS colors "
    "FROM descriptions d"
)


class ToolError(Exception):
    """A lookup could not be done; the message says why."""


# --------------------------------------------------------------------------
# Database access
# --------------------------------------------------------------------------

def has_table(db, name):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def open_database(path):
    """Open the knowledge database read-only."""
    path = Path(path)
    if not path.is_file():
        raise ToolError(
            f"knowledge database not found: {path} "
            "(build it with bin/construct_knowledge first)"
        )
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        for table in ("descriptions", "colors", "printings"):
            if not has_table(db, table):
                db.close()
                raise ToolError(
                    f"no {table} table in {path}; run bin/construct_knowledge first"
                )
    except sqlite3.Error as exc:
        raise ToolError(f"cannot open knowledge database {path}: {exc}") from exc
    return db


def relationship_terms(db):
    """The actions and objects used by the stored card classifications."""
    terms = {"actions": [], "objects": []}
    try:
        if has_table(db, "relationships"):
            for kind, column in (("actions", "action"), ("objects", "object")):
                rows = db.execute(
                    f"SELECT DISTINCT {column} FROM relationships ORDER BY {column}"
                ).fetchall()
                terms[kind] = [row[0] for row in rows]
    except sqlite3.Error as exc:
        raise ToolError(f"cannot read the card classifications: {exc}") from exc
    return terms


# --------------------------------------------------------------------------
# Helpers for building queries and results
# --------------------------------------------------------------------------

def whole_number(value, name, default):
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a whole number, not {value!r}") from None


def number(value, name):
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a number, not {value!r}") from None


def page_bounds(args):
    """The (limit, offset) asked for, kept within the allowed range."""
    limit = whole_number(args.get("limit"), "limit", DEFAULT_LIMIT)
    offset = whole_number(args.get("offset"), "offset", 0)
    return min(max(limit, 1), MAX_LIMIT), max(offset, 0)


def escape_like(value):
    """The value with the wildcard characters of LIKE escaped."""
    return str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def contains(value):
    """LIKE pattern for text that contains the value."""
    return f"%{escape_like(value)}%"


def add_contains(where, params, column, value):
    if value not in (None, ""):
        where.append(f"{column} LIKE ? ESCAPE '\\'")
        params.append(contains(value))


def where_clause(where):
    return " AND ".join(where) or "1 = 1"


def card_filters(args):
    """SQL conditions and parameters for the card filters present in args."""
    where, params = [], []
    for column, key in (
        ("d.name", "name"),
        ("d.text", "text"),
        ("d.cost", "mana_cost"),
        ("d.type", "card_type"),
    ):
        add_contains(where, params, column, args.get(key))

    color = args.get("color")
    if color not in (None, ""):
        text = str(color).strip().lower()
        if text in ("colorless", "c"):
            where.append(NO_COLOR)
        else:
            letters = COLOR_NAMES.get(text, text.upper())
            if not letters or any(letter not in "WUBRG" for letter in letters):
                raise ToolError(
                    f"unknown color {color!r}: use W, U, B, R, G, a color name "
                    "or 'colorless'"
                )
            for letter in letters:
                where.append(HAS_COLOR)
                params.append(letter)

    for operator, key in ((">=", "min_mana_value"), ("<=", "max_mana_value")):
        if args.get(key) is not None:
            where.append(f"d.value {operator} ?")
            params.append(number(args[key], key))
    return where, params


def card_info(row, full):
    """One card as a dictionary; the rules text and stats only when full."""
    card = {
        "id": row["id"],
        "name": row["name"],
        "mana_cost": row["cost"],
        "type": row["type"],
        "colors": list(row["colors"] or ""),
        "owned": row["owned"],
    }
    if full:
        card["mana_value"] = row["value"]
        card["text"] = row["text"]
        for field in ("power", "toughness"):
            if row[field] is not None:
                card[field] = row[field]
    return card


def card_by_id(db, card_id):
    """The card with this id as a row of CARD_SELECT, or None."""
    return db.execute(f"{CARD_SELECT} WHERE d.id = ?", (card_id,)).fetchone()


def cards_by_name(db, name):
    """The cards a name refers to, as rows of CARD_SELECT.

    The name is matched exactly, ignoring case. A card with several faces is
    stored under its full name ("Front // Back") but is often called by its
    front face alone, so when no card has exactly this name, the cards whose
    front face has it are returned. More than one row means the name is
    ambiguous; no rows means no card has it.
    """
    rows = db.execute(
        f"{CARD_SELECT} WHERE d.name = ? COLLATE NOCASE ORDER BY d.id", (name,)
    ).fetchall()
    if not rows:
        rows = db.execute(
            f"{CARD_SELECT} WHERE d.name LIKE ? ESCAPE '\\' ORDER BY d.name",
            (escape_like(name) + " // %",),
        ).fetchall()
    return rows


def find_cards(db, where, params, args, full):
    """One page of the cards matching the conditions, with the total count."""
    condition = where_clause(where)
    limit, offset = page_bounds(args)
    total = db.execute(
        f"SELECT COUNT(*) FROM descriptions d WHERE {condition}", params
    ).fetchone()[0]
    rows = db.execute(
        f"{CARD_SELECT} WHERE {condition} ORDER BY d.name LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()
    return {
        "total": total,
        "offset": offset,
        "cards": [card_info(row, full) for row in rows],
    }


def collection_totals(db):
    """Size of the owned collection, broken down by color and card type."""
    cards, copies = db.execute(
        "SELECT COUNT(DISTINCT card_id), COUNT(*) FROM printings"
    ).fetchone()
    by_color = {
        row[0]: row[1]
        for row in db.execute(
            "SELECT c.color, COUNT(DISTINCT c.card_id) FROM colors c "
            "JOIN printings p ON p.card_id = c.card_id GROUP BY c.color"
        )
    }
    by_color["colorless"] = db.execute(
        f"SELECT COUNT(*) FROM descriptions d WHERE {IS_OWNED} AND {NO_COLOR}"
    ).fetchone()[0]
    by_type = {}
    for kind in CARD_TYPES:
        by_type[kind] = db.execute(
            f"SELECT COUNT(*) FROM descriptions d "
            f"WHERE {IS_OWNED} AND d.type LIKE ?",
            (f"%{kind}%",),
        ).fetchone()[0]
    return {
        "distinct_cards": cards,
        "copies": copies,
        "cards_by_color": by_color,
        "cards_by_type": by_type,
    }


# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------

def search_cards(db, args):
    where, params = card_filters(args)
    return find_cards(db, where, params, args, full=True)


def search_relationships(db, args):
    if not has_table(db, "relationships"):
        raise ToolError(
            "the cards have not been classified yet: there is no relationships "
            "table (bin/classify_cards creates it)"
        )
    where, params = [], []
    for column, key in (("r.action", "action"), ("r.object", "object")):
        value = args.get(key)
        if value not in (None, ""):
            where.append(f"{column} = ?")
            params.append(str(value).strip().lower())
    add_contains(where, params, "r.detail", args.get("detail"))
    card_id = whole_number(args.get("card_id"), "card_id", None)
    if card_id is not None:
        where.append("r.card_id = ?")
        params.append(card_id)

    source = (
        "FROM relationships r JOIN descriptions d ON d.id = r.card_id "
        f"WHERE {where_clause(where)}"
    )
    limit, offset = page_bounds(args)
    total = db.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0]
    rows = db.execute(
        "SELECT r.card_id, d.name, d.cost, d.type, r.action, r.object, r.detail, "
        f"{OWNED_COUNT} AS owned, {COLOR_LIST} AS colors "
        f"{source} ORDER BY d.name, r.id LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()
    return {
        "total": total,
        "offset": offset,
        "relationships": [
            {
                "card_id": row["card_id"],
                "name": row["name"],
                "mana_cost": row["cost"],
                "type": row["type"],
                "colors": list(row["colors"] or ""),
                "owned": row["owned"],
                "action": row["action"],
                "object": row["object"],
                "detail": row["detail"],
            }
            for row in rows
        ],
    }


def get_card_details(db, args):
    card_id = whole_number(args.get("card_id"), "card_id", None)
    name = args.get("name")
    if card_id is not None:
        rows = db.execute(f"{CARD_SELECT} WHERE d.id = ?", (card_id,)).fetchall()
    elif name not in (None, ""):
        rows = db.execute(
            f"{CARD_SELECT} WHERE d.name = ? COLLATE NOCASE", (str(name),)
        ).fetchall()
        if not rows:
            rows = db.execute(
                f"{CARD_SELECT} WHERE d.name LIKE ? ESCAPE '\\' "
                "ORDER BY d.name LIMIT ?",
                (contains(name), NAME_MATCHES),
            ).fetchall()
    else:
        raise ToolError("give a card_id or a name")

    classified = has_table(db, "relationships")
    cards = []
    for row in rows:
        card = card_info(row, full=True)
        if classified:
            card["relationships"] = [
                {"action": r["action"], "object": r["object"], "detail": r["detail"]}
                for r in db.execute(
                    "SELECT action, object, detail FROM relationships "
                    "WHERE card_id = ? ORDER BY id",
                    (row["id"],),
                )
            ]
        cards.append(card)
    result = {"cards": cards}
    if not cards:
        result["note"] = "no card with that id or name is in the database"
    return result


def get_collection(db, args):
    where, params = card_filters(args)
    where.append(IS_OWNED)
    result = find_cards(db, where, params, args, full=False)
    result["collection"] = collection_totals(db)
    return result


# --------------------------------------------------------------------------
# Tool descriptions offered to the model
# --------------------------------------------------------------------------

COLOR = {
    "type": "string",
    "description": "A color the card must have: W, U, B, R or G, or the color's "
    "name. Several letters such as \"WU\" require all of them. \"colorless\" "
    "finds cards with no color.",
}
CARD_TYPE = {
    "type": "string",
    "description": "Part of the type line, for example \"Creature\", "
    "\"Legendary\" or \"Elf\".",
}
LIMIT = {
    "type": "integer",
    "description": f"Maximum rows to return (default {DEFAULT_LIMIT}, "
    f"at most {MAX_LIMIT}).",
}
OFFSET = {
    "type": "integer",
    "description": "Rows to skip, to read further pages of a long result.",
}

TOOLS = {
    "search_cards": (
        search_cards,
        "Search the card database by any combination of name, rules text, "
        "color, mana cost and card type. All filters are optional and are "
        "combined with AND; text filters are case-insensitive substring "
        "matches. Returns each card's id, name, mana cost, mana value, type, "
        "rules text, colors and \"owned\" (the number of copies the user "
        "owns), plus \"total\", the number of cards that match.",
        {
            "name": {"type": "string", "description": "Part of the card name."},
            "text": {
                "type": "string",
                "description": "A phrase that must appear in the rules text, "
                "for example \"+1/+1 counter\".",
            },
            "color": COLOR,
            "mana_cost": {
                "type": "string",
                "description": "Part of the mana cost written as symbols, for "
                "example \"{G}{G}\" or \"{X}\".",
            },
            "min_mana_value": {
                "type": "number",
                "description": "Lowest mana value to include.",
            },
            "max_mana_value": {
                "type": "number",
                "description": "Highest mana value to include.",
            },
            "card_type": CARD_TYPE,
            "limit": LIMIT,
            "offset": OFFSET,
        },
    ),
    "search_relationships": (
        search_relationships,
        "Search the card classifications: records of (action, object, detail) "
        "that say what each card does. All filters are optional and are "
        "combined with AND. Returns the matching records, each with the "
        "card's id, name, mana cost, type, colors and \"owned\" count, but "
        "not its rules text (use get_card_details for that). \"total\" is "
        "the number of records that match.",
        {
            "action": {
                "type": "string",
                "description": "Exact action term, for example \"add\", "
                "\"draw\" or \"destroy\".",
            },
            "object": {
                "type": "string",
                "description": "Exact object term, for example \"counter\", "
                "\"token\" or \"creature\".",
            },
            "detail": {
                "type": "string",
                "description": "Text that must appear in the detail, for "
                "example \"+1/+1\" or \"from graveyard\".",
            },
            "card_id": {
                "type": "integer",
                "description": "Only the records of this card.",
            },
            "limit": LIMIT,
            "offset": OFFSET,
        },
    ),
    "get_card_details": (
        get_card_details,
        "Get everything known about a card, by id or by name: name, mana "
        "cost, mana value, colors, type, full rules text, power and "
        "toughness, \"owned\" count and its classification records. A name "
        "is matched exactly, ignoring case; when there is no exact match, up "
        f"to {NAME_MATCHES} cards whose name contains it are returned.",
        {
            "card_id": {"type": "integer", "description": "The card's id."},
            "name": {"type": "string", "description": "The card's name."},
        },
    ),
    "get_collection": (
        get_collection,
        "List the cards the user owns, in alphabetical order, with the "
        "number of copies of each (\"owned\"). Rules text is not included. "
        "Also returns \"collection\": the size of the whole collection and "
        "its breakdown by color and card type. \"total\" is the number of "
        "owned cards that match the filters; use offset to read more.",
        {
            "color": COLOR,
            "card_type": CARD_TYPE,
            "limit": LIMIT,
            "offset": OFFSET,
        },
    ),
}

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties},
        },
    }
    for name, (_, description, properties) in TOOLS.items()
]


def call_tool(db, name, arguments):
    """Run one tool and return its result as a dictionary.

    Problems with the request are returned as {"error": message} rather than
    raised, so the model can read them and correct its call.
    """
    if name not in TOOLS:
        return {"error": f"unknown tool: {name}"}
    function, _, properties = TOOLS[name]
    if not isinstance(arguments, dict):
        return {"error": "the arguments must be a JSON object"}
    unknown = sorted(set(arguments) - set(properties))
    if unknown:
        return {"error": f"unknown argument(s) for {name}: {', '.join(unknown)}"}
    try:
        return function(db, arguments)
    except ToolError as exc:
        return {"error": str(exc)}
    except sqlite3.Error as exc:
        return {"error": f"database error: {exc}"}
