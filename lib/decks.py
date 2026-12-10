"""MTG Arena deck files: reading one into a structured deck, writing a new one.

A deck file in the text format that MTG Arena exports is turned into a Deck:
four sections (commander, companion, mainboard, sideboard) of DeckCard
entries. The steps are kept apart:

  parse_deck       text -> Deck, without looking at any database
  resolve_deck     gives each entry its card id from the card database
  check_ownership  compares the deck with the copies the user owns

import_deck reads a file and runs them in that order. It returns the deck
together with a list of Issue: everything that could not be read, identified
or covered by the user's collection. Entries are never dropped or swapped
for another card because of such a problem.

serialize_deck turns a Deck back into the text of a deck file and
export_deck writes that text to a new file. The text is made from the deck
alone, so the same deck always gives the same text.

Card identity and ownership come from the card knowledge database through
card_tools. That database has no set codes or collector numbers, so printing
information is kept as the deck file wrote it and is not checked.

Files: deck files that are imported are only ever opened for reading, and
their contents are treated as data: nothing in them is executed. Writing
only ever creates a new file (see write_new_file): no existing file is
replaced or changed. Nothing here talks to an AI model.
"""

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

import card_tools

SECTIONS = ("commander", "companion", "mainboard", "sideboard")

# Headings recognized in a deck file (lower case) and the section they start.
FILE_HEADINGS = {
    "about": "about",
    "commander": "commander",
    "companion": "companion",
    "deck": "mainboard",
    "sideboard": "sideboard",
}
# The heading written for each section: About, Commander, Companion, Deck,
# Sideboard.
HEADINGS = {
    section: heading.capitalize() for heading, section in FILE_HEADINGS.items()
}

# "4 Card Name", "4x Card Name", "4 Card Name (SET)", "4 Card Name (SET) 123"
CARD_LINE = re.compile(
    r"^(?P<quantity>\d+)[xX]?\s+(?P<name>.+?)"
    r"(?:\s+\((?P<set>[A-Za-z0-9]+)\)(?:\s+(?P<number>\S+))?)?$"
)
# "Name Example Deck", "Name: Example Deck"
NAME_LINE = re.compile(r"^name(?:(?:\s+|\s*:\s*)(?P<name>.*))?$", re.IGNORECASE)

# Card types whose two-part cards MTG Arena writes as "Front /// Back".
SPLIT_CARD_TYPES = ("Instant", "Sorcery", "Room")

MAX_FILE_BYTES = 1_000_000
MAX_LINE_LENGTH = 200
MAX_SHOWN_LENGTH = 80
MAX_UNREADABLE = 20

MAX_STEM_LENGTH = 80
MAX_NEW_FILE_ATTEMPTS = 1000
UNUSABLE_IN_FILE_NAMES = '<>:"|?*\\'
WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)
}


class DeckError(Exception):
    """A deck could not be read or written; the message says why."""


@dataclass
class DeckCard:
    """Copies of one card in one section of a deck.

    card_id is the card's id in the descriptions table, or None when the name
    could not be matched to exactly one card. card_name is the name as deck
    files write it. set_code and collector_number say which printing, when
    the deck file gave one; two printings of the same card are two entries
    with the same card_id.
    """
    card_id: Optional[int]
    quantity: int
    card_name: str
    set_code: Optional[str] = None
    collector_number: Optional[str] = None


@dataclass
class Deck:
    """A deck: optional name and format, and four sections of DeckCard.

    format is optional information supplied by the user; a deck file does not
    record it. source is the path of the file the deck was imported from.
    """
    name: Optional[str] = None
    format: Optional[str] = None
    commander: List[DeckCard] = field(default_factory=list)
    companion: List[DeckCard] = field(default_factory=list)
    mainboard: List[DeckCard] = field(default_factory=list)
    sideboard: List[DeckCard] = field(default_factory=list)
    source: Optional[str] = None

    def entries(self):
        """Every (section name, DeckCard) of the deck, section by section."""
        for section in SECTIONS:
            for entry in getattr(self, section):
                yield section, entry


@dataclass
class Issue:
    """Something about an imported deck that needs attention.

    kind is one of:
      unreadable  a line of the file was not understood and was left out
      quantity    a line asked for no copies of a card and was left out
      unknown     the card name is not in the card database
      ambiguous   the card name matches more than one card
      unowned     the deck uses more copies than the user owns
    section, card_name and quantity are given when the issue is about a card;
    owned is the number of copies the user owns, for the kind "unowned".
    """
    kind: str
    message: str
    section: Optional[str] = None
    card_name: Optional[str] = None
    quantity: Optional[int] = None
    owned: Optional[int] = None


# --------------------------------------------------------------------------
# Parsing: text -> Deck
# --------------------------------------------------------------------------

def one_line(text):
    """Text as one clean line: no control characters, single spaces."""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())


def add_entry(entries, card):
    """Add copies to a section, joining an entry for the same card and printing."""
    for entry in entries:
        if (
            entry.card_name.casefold() == card.card_name.casefold()
            and entry.set_code == card.set_code
            and entry.collector_number == card.collector_number
        ):
            entry.quantity += card.quantity
            return
    entries.append(card)


def parse_deck(text):
    """Parse the text of an MTG Arena deck file. Returns (Deck, [Issue]).

    Headings (About, Commander, Companion, Deck, Sideboard) start a section;
    "Name ..." under About gives the deck its name. Card lines are a
    quantity, a card name and optionally "(SET)" and a collector number.
    Card lines that come before any heading go to the mainboard. Lines for
    the same card and printing in one section are joined into one entry.

    No database is used: every entry has card_id None until resolve_deck.
    Lines that cannot be understood are reported and left out.
    """
    deck = Deck()
    issues = []
    unreadable = 0
    section = None

    for number, raw in enumerate(text.splitlines(), 1):
        line = one_line(raw)
        if not line:
            continue

        heading = FILE_HEADINGS.get(line.rstrip(":").rstrip().lower())
        if heading:
            section = heading
            continue

        if len(line) <= MAX_LINE_LENGTH:
            named = NAME_LINE.match(line)
            if named and deck.name is None and section in (None, "about"):
                deck.name = named.group("name") or None
                continue

            match = CARD_LINE.match(line)
            if match:
                quantity = int(match.group("quantity"))
                name = match.group("name")
                target = section if section in SECTIONS else "mainboard"
                if quantity < 1:
                    issues.append(Issue(
                        "quantity",
                        f"line {number} asks for no copies of {name} "
                        "and was left out",
                        section=target, card_name=name, quantity=quantity,
                    ))
                else:
                    add_entry(
                        getattr(deck, target),
                        DeckCard(
                            None, quantity, name,
                            match.group("set"), match.group("number"),
                        ),
                    )
                continue

        unreadable += 1
        if unreadable <= MAX_UNREADABLE:
            shown = line[:MAX_SHOWN_LENGTH]
            if len(line) > MAX_SHOWN_LENGTH:
                shown += "..."
            issues.append(Issue(
                "unreadable",
                f"line {number} was not understood and was left out: {shown}",
            ))

    if unreadable > MAX_UNREADABLE:
        issues.append(Issue(
            "unreadable",
            f"{unreadable - MAX_UNREADABLE} more line(s) were not understood "
            "and were left out",
        ))
    return deck, issues


# --------------------------------------------------------------------------
# Card identification: names -> card ids
# --------------------------------------------------------------------------

def lookup_names(name):
    """The spellings of a deck file's card name to look up in the database.

    The database stores a card with several faces as "Front // Back"; deck
    files may write "Front /// Back".
    """
    names = [name]
    if " /// " in name:
        names.append(name.replace(" /// ", " // "))
    return names


def resolve_deck(db, deck):
    """Set the card_id of every entry from the card database. Returns [Issue].

    An entry whose name matches no card, or more than one, keeps card_id None
    and is reported; it stays in the deck with its quantity and section.
    """
    issues = []
    for section, entry in deck.entries():
        rows = []
        for name in lookup_names(entry.card_name):
            rows = card_tools.cards_by_name(db, name)
            if rows:
                break

        if len(rows) == 1:
            entry.card_id = rows[0]["id"]
            continue

        entry.card_id = None
        label = f"{entry.quantity} x {entry.card_name} ({section})"
        if rows:
            matches = ", ".join(row["name"] for row in rows)
            issue = Issue(
                "ambiguous",
                f"{label}: the name matches more than one card ({matches}), "
                "so the card was not identified",
            )
        else:
            issue = Issue(
                "unknown",
                f"{label}: not in the card database (the card is not in "
                "your collection, or its name is not recognized)",
            )
        issue.section = section
        issue.card_name = entry.card_name
        issue.quantity = entry.quantity
        issues.append(issue)
    return issues


# --------------------------------------------------------------------------
# Ownership: deck -> copies owned
# --------------------------------------------------------------------------

def is_basic_land(type_line):
    return "Basic" in (type_line or "") and "Land" in (type_line or "")


def check_ownership(db, deck):
    """Compare the identified cards of a deck with the copies owned. Returns [Issue].

    The copies of a card are counted over the whole deck, whatever their
    printing. A companion that is also listed in the sideboard, as MTG Arena
    writes it, is counted once. Basic lands have no limit, because Arena
    gives every player any number of them. Entries without a card_id are not
    looked at here; resolve_deck reports those.
    """
    copies = {}
    for section, entry in deck.entries():
        if entry.card_id is not None:
            per_section = copies.setdefault(
                entry.card_id, dict.fromkeys(SECTIONS, 0)
            )
            per_section[section] += entry.quantity

    issues = []
    for card_id, per_section in copies.items():
        needed = (
            per_section["commander"]
            + per_section["mainboard"]
            + max(per_section["sideboard"], per_section["companion"])
        )
        row = card_tools.card_by_id(db, card_id)
        if row is None:
            issues.append(Issue(
                "unknown",
                f"card id {card_id} is not in the card database",
                quantity=needed,
            ))
            continue

        owned = row["owned"]
        if owned == 0:
            message = f"{needed} x {row['name']} in the deck: you own none"
        elif needed > owned and not is_basic_land(row["type"]):
            message = f"{needed} x {row['name']} in the deck: you own only {owned}"
        else:
            continue
        issues.append(Issue(
            "unowned", message,
            card_name=row["name"], quantity=needed, owned=owned,
        ))
    return issues


# --------------------------------------------------------------------------
# Importing a file
# --------------------------------------------------------------------------

def deck_file_path(file_path, directory=None):
    """The checked, absolute path of a deck file to read.

    With a directory, only a .txt file inside that directory can be read: a
    relative path is taken from the directory, and a path that leads outside
    it (through "..", an absolute path or a link) is refused. Without one,
    the path is taken as given by the user.
    """
    base = None
    try:
        path = Path(str(file_path)).expanduser()
        if directory is None:
            resolved = path.resolve()
        else:
            base = Path(directory).resolve()
            resolved = (base / path).resolve()
        found = resolved.is_file()
    except (OSError, ValueError, RuntimeError) as exc:
        raise DeckError(f"not a usable file path: {file_path!r} ({exc})") from None

    if base is not None:
        if base not in resolved.parents:
            raise DeckError(f"{file_path} is not a file in the deck folder {base}")
        if resolved.suffix.lower() != ".txt":
            raise DeckError(
                f"only .txt deck files can be read from the deck folder: {file_path}"
            )
    if not found:
        raise DeckError(f"deck file not found: {resolved}")
    return resolved


def read_deck_file(path):
    """The text of a deck file. The file is opened for reading only."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise DeckError(f"cannot read deck file {path}: {exc}") from exc
    if len(data) > MAX_FILE_BYTES:
        raise DeckError(f"too large to be a deck file: {path}")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise DeckError(f"not a text file: {path}") from None


def import_deck(db, file_path, directory=None, deck_format=None):
    """Read an MTG Arena deck file. Returns (Deck, [Issue]).

    db is the card knowledge database as opened by card_tools.open_database.
    directory, when given, is the only folder the file may be read from (see
    deck_file_path). deck_format is the format the user says the deck is for;
    it is stored on the deck and not guessed when missing.

    Every card entry of the file is kept with its quantity and section, also
    when the card is unknown, ambiguous or not owned; those are reported in
    the issues. The file itself is only read. DeckError is raised when the
    file cannot be used at all.
    """
    path = deck_file_path(file_path, directory)
    deck, issues = parse_deck(read_deck_file(path))
    if not any(True for _ in deck.entries()):
        raise DeckError(
            f"no card entries found in {path}: it does not look like an "
            "MTG Arena deck file"
        )
    deck.source = str(path)
    if deck_format is not None:
        deck.format = one_line(str(deck_format)) or None

    try:
        issues += resolve_deck(db, deck)
        issues += check_ownership(db, deck)
    except sqlite3.Error as exc:
        raise DeckError(f"database error while importing {path}: {exc}") from exc
    return deck, issues


# --------------------------------------------------------------------------
# Serializing: Deck -> text
# --------------------------------------------------------------------------

def arena_name(name, type_line):
    """The name MTG Arena deck files use for a card of the card database.

    The database names a card with several faces "Front // Back". Arena
    writes a split card (every half an instant or a sorcery) and a Room as
    "Front /// Back", and any other such card by its front face alone.
    """
    if " // " not in name:
        return name
    faces = (type_line or "").split(" // ")
    if len(faces) > 1 and all(
        any(kind in face for kind in SPLIT_CARD_TYPES) for face in faces
    ):
        return name.replace(" // ", " /// ")
    return name.split(" // ")[0]


def card_line(entry):
    """The line of a deck file for one entry of a deck.

    The printing is written when the entry has a set code, with the
    collector number when it has one too. DeckError is raised for an entry
    that the file format cannot hold: one whose line parse_deck would not
    read back as the same quantity, name and printing.
    """
    line = f"{entry.quantity} {entry.card_name}"
    if entry.set_code:
        line += f" ({entry.set_code})"
        if entry.collector_number:
            line += f" {entry.collector_number}"

    read_back = None
    if len(line) <= MAX_LINE_LENGTH and line == one_line(line):
        match = CARD_LINE.match(line)
        if match:
            read_back = (
                int(match.group("quantity")), match.group("name"),
                match.group("set"), match.group("number"),
            )
    wanted = (
        entry.quantity, entry.card_name,
        entry.set_code or None, entry.collector_number or None,
    )
    if read_back != wanted or entry.quantity < 1:
        raise DeckError(f"this entry cannot be written to a deck file: {entry!r}")
    return line


def serialize_deck(deck):
    """The text of an MTG Arena deck file for a deck.

    "About" with the deck's name comes first when the deck has a name, then
    the sections Commander, Companion, Deck and Sideboard, each with one
    line per entry in the order of the deck. Commander, Companion and
    Sideboard are left out when they are empty. parse_deck reads the text
    back into the same name, sections and entries.

    DeckError is raised when the deck has no cards, or has an entry that the
    file format cannot hold (see card_line).
    """
    if not any(True for _ in deck.entries()):
        raise DeckError("the deck has no cards to export")

    blocks = []
    name = one_line(deck.name or "")
    if name:
        blocks.append([HEADINGS["about"], f"Name {name}"])
    for section in SECTIONS:
        entries = getattr(deck, section)
        if entries or section == "mainboard":
            blocks.append(
                [HEADINGS[section]] + [card_line(entry) for entry in entries]
            )
    return "\n\n".join("\n".join(block) for block in blocks) + "\n"


# --------------------------------------------------------------------------
# Creating files
# --------------------------------------------------------------------------

def file_stem(name):
    """A safe file name, without extension, made from a deck name."""
    stem = "".join(ch if ch.isalnum() or ch in " -_" else "_" for ch in str(name))
    stem = " ".join(stem.split()).strip(" _-")[:MAX_STEM_LENGTH].rstrip(" _-")
    if not stem:
        stem = "deck"
    if stem.upper() in WINDOWS_RESERVED:
        stem = f"deck-{stem}"
    return stem


def write_new_file(path, text):
    """Create a new text file. Returns the path of the file created.

    An existing file is never opened for writing: when a file with this path
    exists, "-2", "-3" and so on is added to the name until one is free. The
    folder is created when it is missing. The only file that can be removed
    here is the one this call created itself, when writing it fails halfway.
    OSError is raised when the file cannot be created.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    for number in range(1, MAX_NEW_FILE_ATTEMPTS + 1):
        candidate = path
        if number > 1:
            candidate = path.with_name(f"{path.stem}-{number}{path.suffix}")
        try:
            handle = open(candidate, "x", encoding="utf-8")
        except FileExistsError:
            continue
        try:
            with handle:
                handle.write(text)
        except OSError:
            # Only the file created just above, left half written.
            candidate.unlink(missing_ok=True)
            raise
        return candidate
    raise FileExistsError(
        f"too many files are named like {path.name} in {path.parent}"
    )


def export_file_path(file_path, directory=None):
    """The checked, absolute path asked for a deck file that is to be created.

    The file name gets ".txt" added unless it ends in it. With a directory,
    the file can only be created inside that directory: a relative path is
    taken from the directory, and a path that leads outside it (through
    "..", an absolute path or a link) is refused. Without one, the path is
    taken as given by the user. File names that some systems cannot use, or
    use for devices, are refused.
    """
    base = None
    try:
        path = Path(str(file_path).strip()).expanduser()
        if path.suffix.lower() != ".txt":
            path = path.with_name(path.name + ".txt")
        name = path.name
        if directory is None:
            resolved = path.resolve()
        else:
            base = Path(directory).resolve()
            resolved = (base / path).resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        raise DeckError(f"not a usable file path: {file_path!r} ({exc})") from None

    if (
        any(ch in UNUSABLE_IN_FILE_NAMES or not ch.isprintable() for ch in name)
        or name.split(".")[0].strip().upper() in WINDOWS_RESERVED
    ):
        raise DeckError(f"not a usable file name: {name!r}")
    if base is not None and base not in resolved.parents:
        raise DeckError(f"{file_path} is not inside the export folder {base}")
    return resolved


def export_deck(deck, file_path=None, directory=None):
    """Write a deck to a new MTG Arena deck file. Returns the file's path.

    The text is that of serialize_deck. file_path is the file to create;
    without it the file is named after the deck. directory, when given, is
    the only folder the file may be created in (see export_file_path).

    A new file is always created and no existing file is ever replaced: when
    the name is taken, "-2", "-3" and so on is added to it, so the path
    returned can differ from the one asked for. DeckError is raised, and no
    file is created, when the deck cannot be written or the path is not
    allowed.
    """
    text = serialize_deck(deck)
    if file_path is None:
        file_path = file_stem(deck.name or "deck")
    path = export_file_path(file_path, directory)
    try:
        return write_new_file(path, text)
    except OSError as exc:
        raise DeckError(f"cannot create the deck file {path}: {exc}") from exc
