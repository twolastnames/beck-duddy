"""The deck tools of the chat assistant, and the deck they look at.

A DeckSession belongs to one chat. It holds the working deck: the deck file
that was imported last, as a working_deck.WorkingDeck, and the deck folder,
which is the only folder the assistant can read deck files from.

The tools offered to the model only look: import_deck reads a deck file,
get_current_deck returns the working deck and get_deck_summary its counts.
Deck files are only ever read (see decks.import_deck), and no tool here
changes the working deck or writes a file. Problems are returned to the
model as {"error": message}.

DeckSession.call_tool runs any tool of the chat: the deck tools here and,
for every other name, the card tools of card_tools.py. Nothing in this
module talks to an AI model.
"""

import dataclasses
import sqlite3
from pathlib import Path

import card_tools
import decks
import working_deck

MAX_LISTED_FILES = 50

# Names used in the type counts for cards without a known card type.
UNIDENTIFIED = "unidentified"
OTHER = "Other"

# Kinds of issue found while reading the file; they stay true for the deck.
FILE_ISSUES = ("unreadable", "quantity")

NO_DECK = (
    "no deck is loaded: import a deck file with import_deck, or ask the user "
    "to type /import followed by the path of the file"
)


# --------------------------------------------------------------------------
# The session: one working deck and the folder that may be read
# --------------------------------------------------------------------------

class DeckSession:
    """The working deck of one chat and the folder deck files are read from.

    db is the card knowledge database as opened by card_tools.open_database.
    decks_dir is the deck folder. working is the WorkingDeck, or None until
    a deck is imported.
    """

    def __init__(self, db, decks_dir):
        self.db = db
        self.decks_dir = Path(decks_dir).resolve()
        self.working = None

    def deck(self):
        """The WorkingDeck; DeckError when no deck has been imported."""
        if self.working is None:
            raise decks.DeckError(NO_DECK)
        return self.working

    def deck_files(self):
        """The .txt files in the deck folder, as paths from that folder."""
        try:
            files = sorted(
                path.relative_to(self.decks_dir).as_posix()
                for pattern in ("*", "*/*")
                for path in self.decks_dir.glob(pattern)
                if path.suffix.lower() == ".txt" and path.is_file()
            )
        except (OSError, ValueError):
            return []
        return files[:MAX_LISTED_FILES]

    def _user_path(self, file_path):
        """A path typed by the user: a relative one may be in the deck folder."""
        try:
            path = Path(str(file_path)).expanduser()
            if (
                not path.is_absolute()
                and not path.is_file()
                and (self.decks_dir / path).is_file()
            ):
                return self.decks_dir / path
        except (OSError, ValueError, RuntimeError):
            pass
        return file_path

    def import_file(self, file_path, deck_format=None, restricted=True):
        """Import a deck file as the working deck. Returns the WorkingDeck.

        When restricted, only a .txt file inside the deck folder can be
        read; that is how the assistant imports. Without it the path is one
        the user gave. The file is only read. The working deck is replaced
        only when the import succeeds; DeckError is raised when it does not.
        """
        if restricted:
            directory = self.decks_dir
        else:
            directory, file_path = None, self._user_path(file_path)
        self.working = working_deck.import_working_deck(
            self.db, file_path, directory, deck_format
        )
        return self.working

    def call_tool(self, name, arguments):
        """Run one tool of the chat and return its result as a dictionary.

        Deck tools are run here; any other name is passed to the card tools.
        Problems are returned as {"error": message} rather than raised, so
        the model can read them and correct its call.
        """
        if name not in TOOLS:
            return card_tools.call_tool(self.db, name, arguments)
        function, _, properties, required = TOOLS[name]
        if not isinstance(arguments, dict):
            return {"error": "the arguments must be a JSON object"}
        unknown = sorted(set(arguments) - set(properties))
        if unknown:
            return {"error": f"unknown argument(s) for {name}: {', '.join(unknown)}"}
        missing = [key for key in required if arguments.get(key) is None]
        if missing:
            return {"error": f"missing argument(s) for {name}: {', '.join(missing)}"}
        try:
            return function(self, arguments)
        except decks.DeckError as exc:
            return {"error": str(exc)}
        except sqlite3.Error as exc:
            return {"error": f"database error: {exc}"}


# --------------------------------------------------------------------------
# Views of a deck
# --------------------------------------------------------------------------

def deck_issues(working):
    """Everything about a working deck that needs attention. Returns [Issue].

    The lines of the imported file that were left out, then what is wrong
    with the deck as it is now: cards that are not identified in the card
    database and cards used beyond the copies owned.
    """
    from_file = [
        issue for issue in working.import_issues if issue.kind in FILE_ISSUES
    ]
    return from_file + working.issues()


def issue_info(issue):
    """An Issue as a dictionary, without the fields that do not apply."""
    return {
        key: value
        for key, value in dataclasses.asdict(issue).items()
        if value is not None
    }


def card_row(db, entry):
    """The database row of a deck entry's card; None when it is not identified."""
    if entry.card_id is None:
        return None
    return card_tools.card_by_id(db, entry.card_id)


def type_names(row):
    """The card types a card is counted under, from its database row.

    A card with several faces is counted by its front face, and a card with
    several types (an artifact creature) under each of them. A card that is
    not identified in the database (row None) has no known type.
    """
    if row is None:
        return [UNIDENTIFIED]
    front = (row["type"] or "").split(" // ")[0]
    return [kind for kind in card_tools.CARD_TYPES if kind in front] or [OTHER]


def deck_contents(db, working):
    """The working deck as a dictionary for the model: entries and issues."""
    deck = working.get_current_deck()
    sections = {}
    for section in decks.SECTIONS:
        entries = []
        for entry in getattr(deck, section):
            card = {
                "card_id": entry.card_id,
                "name": entry.card_name,
                "quantity": entry.quantity,
            }
            if entry.set_code:
                card["set_code"] = entry.set_code
            if entry.collector_number:
                card["collector_number"] = entry.collector_number
            row = card_row(db, entry)
            if row is not None:
                card["type"] = row["type"]
                card["mana_cost"] = row["cost"]
                card["owned"] = row["owned"]
            entries.append(card)
        sections[section] = entries
    return {
        "name": deck.name,
        "format": deck.format,
        "source_file": deck.source,
        "sections": sections,
        "issues": [issue_info(issue) for issue in deck_issues(working)],
    }


def deck_summary(db, deck):
    """Counts of a deck: total cards and copies per card type.

    Given for the whole deck and for each section. In the whole deck a
    companion that is also listed in the sideboard, as MTG Arena writes it,
    is counted once (as decks.check_ownership does).
    """
    copies, kinds = {}, {}
    for section, entry in deck.entries():
        key = entry.card_id
        if key is None:
            key = entry.card_name.casefold()
        if key not in kinds:
            kinds[key] = type_names(card_row(db, entry))
        per_section = copies.setdefault(key, dict.fromkeys(decks.SECTIONS, 0))
        per_section[section] += entry.quantity

    def counted(amount):
        total, by_type = 0, {}
        for key, per_section in copies.items():
            number = amount(per_section)
            if number:
                total += number
                for kind in kinds[key]:
                    by_type[kind] = by_type.get(kind, 0) + number
        return {"cards": total, "by_type": by_type}

    whole = counted(
        lambda c: c["commander"] + c["mainboard"]
        + max(c["sideboard"], c["companion"])
    )
    return {
        "name": deck.name,
        "format": deck.format,
        "total_cards": whole["cards"],
        "by_type": whole["by_type"],
        "sections": {
            section: counted(lambda c, section=section: c[section])
            for section in decks.SECTIONS
        },
    }


# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------

def import_deck(session, args):
    path = args["file_path"]
    if not isinstance(path, str) or not path.strip():
        raise decks.DeckError(
            "file_path must be the name of a deck file in the deck folder"
        )
    deck_format = args.get("format")
    if deck_format is not None and not isinstance(deck_format, str):
        raise decks.DeckError("format must be text, for example \"Standard\"")
    try:
        working = session.import_file(path.strip(), deck_format)
    except decks.DeckError as exc:
        return {"error": str(exc), "deck_files": session.deck_files()}
    return deck_contents(session.db, working)


def get_current_deck(session, args):
    return deck_contents(session.db, session.deck())


def get_deck_summary(session, args):
    return deck_summary(session.db, session.deck().get_current_deck())


# --------------------------------------------------------------------------
# Tool descriptions offered to the model
# --------------------------------------------------------------------------

# Each tool: name -> (function(session, arguments), description,
# argument properties, names of the required arguments).
TOOLS = {
    "import_deck": (
        import_deck,
        "Import an MTG Arena deck file from the deck folder and make it the "
        "working deck, replacing any earlier one. Only .txt files inside the "
        "deck folder can be read, and the file is only read, never changed. "
        "Returns the deck as get_current_deck does, with \"issues\": lines "
        "of the file that were not understood (unreadable, quantity), cards "
        "that are not in the card database (unknown), names that match "
        "several cards (ambiguous) and cards used in more copies than the "
        "user owns (unowned). Those cards stay in the deck. When the import "
        "fails, the result has \"error\" and \"deck_files\", the files that "
        "can be imported.",
        {
            "file_path": {
                "type": "string",
                "description": "The deck file, as a path inside the deck "
                "folder, for example \"elves.txt\".",
            },
            "format": {
                "type": "string",
                "description": "The format the user says the deck is for, for "
                "example \"Standard\". Leave it out when the user has not "
                "said; it is never guessed.",
            },
        },
        ("file_path",),
    ),
    "get_current_deck": (
        get_current_deck,
        "Get the working deck: its name, format, the file it was imported "
        "from, and the entries of its sections commander, companion, "
        "mainboard and sideboard. Each entry has card_id (null when the card "
        "was not identified in the card database), name, quantity (copies in "
        "the deck), the printing when the file gave one and, for identified "
        "cards, type, mana cost and \"owned\" (copies the user owns). Rules "
        "text is not included (use get_card_details). \"issues\" lists "
        "unknown, ambiguous and unowned cards and lines of the file that "
        "were left out. For counts, use get_deck_summary.",
        {},
        (),
    ),
    "get_deck_summary": (
        get_deck_summary,
        "Get the counts of the working deck. \"total_cards\" and \"by_type\" "
        "are for the whole deck, in which a companion that is also listed in "
        "the sideboard is counted once. \"sections\" gives \"cards\" and "
        "\"by_type\" for the commander, companion, mainboard and sideboard "
        "separately. \"by_type\" is the number of copies per card type "
        "(Creature, Instant, Sorcery, Artifact, Enchantment, Land, "
        "Planeswalker, Battle), taken from the card database: a card with "
        "several types is counted under each, a card with several faces by "
        "its front face, and cards that were not identified in the card "
        "database under \"unidentified\".",
        {},
        (),
    ),
}

# Every tool of the chat as it is offered to the model: the card tools and
# the deck tools.
TOOL_SCHEMAS = card_tools.TOOL_SCHEMAS + [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": list(required),
            },
        },
    }
    for name, (_, description, properties, required) in TOOLS.items()
]
