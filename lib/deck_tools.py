"""The deck tools of the chat assistant, and the deck they work on.

A DeckSession belongs to one chat. It holds the working deck: the deck file
that was imported last, or a new deck that was started without cards, as a
working_deck.WorkingDeck, which keeps the deck as it began and a separate
copy in memory that the tools change. It also knows the folders that may be
used:

  decks_dir   the only folder the assistant can read deck files from
  export_dir  the only folder exported deck files are created in
              ("exports" inside the deck folder unless another is given)
  saved_dir   where saved working copies are created ("saved" inside it)

The tools offered to the model are narrow: each checks its arguments and
calls working_deck.py or decks.py, which enforce the rules (only cards the
user owns, no more copies than owned, files inside the approved folders).
Deck files are only ever read (see decks.import_deck); changes are made to
the working deck in memory, and save_deck and export_deck only ever create
a new file (see decks.write_new_file). Problems are returned to the model
as {"error": message}.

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
    "to type /import followed by the path of the file, or /new to start a "
    "deck without cards"
)
UNSAVED_CHANGES = (
    "the working deck has changes that were not saved or exported, and "
    "importing a deck would discard them: ask the user whether to export or "
    "save the deck first; if they agree to lose the changes, import with "
    "discard_changes set to true"
)
SAVED_NOTE = (
    "This is a working copy in the application's own format, not a file for "
    "MTG Arena. The chat cannot open saved copies again yet. Use export_deck "
    "for a file that MTG Arena, or a later import, can read."
)


# --------------------------------------------------------------------------
# The session: one working deck and the folders that may be used
# --------------------------------------------------------------------------

class DeckSession:
    """The working deck of one chat and the folders its files may be in.

    db is the card knowledge database as opened by card_tools.open_database.
    decks_dir is the deck folder; export_dir is the folder for exported deck
    files, by default "exports" inside the deck folder. working is the
    WorkingDeck, or None until a deck is imported or started. revision goes
    up every time the working deck is imported, started or changed.
    """

    def __init__(self, db, decks_dir, export_dir=None):
        self.db = db
        self.decks_dir = Path(decks_dir).resolve()
        self.export_dir = (
            Path(export_dir).resolve() if export_dir
            else self.decks_dir / "exports"
        )
        self.saved_dir = self.decks_dir / "saved"
        self.working = None
        self.revision = 0
        # The working deck as last imported, started, saved or exported.
        self._kept = None

    def _state(self):
        return dataclasses.asdict(self.working.get_current_deck())

    def deck(self):
        """The WorkingDeck; DeckError when there is no working deck yet."""
        if self.working is None:
            raise decks.DeckError(NO_DECK)
        return self.working

    def has_unsaved_changes(self):
        """Whether the working deck was changed since it was last put in a file.

        That is: since it was imported, saved or exported, or since it was
        started as a new deck without cards.
        """
        return self.working is not None and self._state() != self._kept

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
        self._kept = self._state()
        self.revision += 1
        return self.working

    def new_deck(self, name=None):
        """Start a new deck without cards as the working deck. Returns the WorkingDeck.

        The name is optional. No file is read or created. The working deck
        is replaced only when the new deck can be started; DeckError is
        raised when the name cannot be used.
        """
        self.working = working_deck.new_working_deck(self.db, name)
        self._kept = self._state()
        self.revision += 1
        return self.working

    def save(self, name=None):
        """Save the working deck as a new JSON file. Returns the file's path.

        The file is created in saved_dir and named after name, or else after
        the deck; an existing file is never replaced.
        """
        path = self.deck().save_deck(self.saved_dir, name)
        self._kept = self._state()
        return path

    def export(self, file_name=None):
        """Write the working deck to a new MTG Arena deck file. Returns its path.

        The file is created inside export_dir and nowhere else, and is named
        file_name, or else after the deck. An existing file is never
        replaced, so the path returned can differ from the name asked for.
        DeckError is raised, and no file is created, when there is no deck,
        the deck cannot be written or the name leads outside the folder.
        """
        path = self.deck().export_deck(file_name or None, self.export_dir)
        self._kept = self._state()
        return path

    def changed(self, message):
        """Record a change that was made; returns its result for the model."""
        self.revision += 1
        deck = self.working.get_current_deck()
        return {
            "done": message,
            "cards_per_section": {
                section: sum(entry.quantity for entry in getattr(deck, section))
                for section in decks.SECTIONS
            },
        }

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
# Arguments sent by the model
# --------------------------------------------------------------------------

def integer(value, name):
    """A whole number sent by the model, which may write 2, 2.0 or "2"."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    elif isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError:
            pass
    if isinstance(value, bool) or not isinstance(value, int):
        raise decks.DeckError(f"{name} must be a whole number, not {value!r}")
    return value


def optional_name(value, name):
    """An optional name sent by the model; None when it is left out or blank."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise decks.DeckError(f"{name} must be text")
    return value.strip() or None


def card_reference(args):
    """The card of the deck a call is about: a card id, or an entry's name."""
    if args.get("card_id") is not None:
        return integer(args["card_id"], "card_id")
    name = args.get("card_name")
    if isinstance(name, str) and name.strip():
        return name
    raise decks.DeckError(
        "give the card_id of the card, or the card_name of a deck entry that "
        "has no card id"
    )


def card_label(db, card):
    """A card's name for a message; card is a card id or an entry's name."""
    if isinstance(card, int):
        row = card_tools.card_by_id(db, card)
        return row["name"] if row is not None else f"card id {card}"
    return decks.one_line(card)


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
    if session.has_unsaved_changes() and args.get("discard_changes") is not True:
        raise decks.DeckError(UNSAVED_CHANGES)
    try:
        working = session.import_file(path.strip(), deck_format)
    except decks.DeckError as exc:
        return {"error": str(exc), "deck_files": session.deck_files()}
    return deck_contents(session.db, working)


def get_current_deck(session, args):
    return deck_contents(session.db, session.deck())


def get_deck_summary(session, args):
    return deck_summary(session.db, session.deck().get_current_deck())


def add_card(session, args):
    card_id = integer(args["card_id"], "card_id")
    quantity = integer(args["quantity"], "quantity")
    section = working_deck.section_name(args["section"])
    session.deck().add_card(card_id, quantity, section)
    return session.changed(
        f"added {quantity} x {card_label(session.db, card_id)} to the {section}"
    )


def remove_card(session, args):
    card = card_reference(args)
    quantity = integer(args["quantity"], "quantity")
    section = working_deck.section_name(args["section"])
    session.deck().remove_card(card, quantity, section)
    return session.changed(
        f"removed {quantity} x {card_label(session.db, card)} from the {section}"
    )


def move_card(session, args):
    card = card_reference(args)
    quantity = integer(args["quantity"], "quantity")
    source = working_deck.section_name(args["from_section"])
    destination = working_deck.section_name(args["to_section"])
    session.deck().move_card(card, quantity, source, destination)
    return session.changed(
        f"moved {quantity} x {card_label(session.db, card)} "
        f"from the {source} to the {destination}"
    )


def replace_card(session, args):
    card = card_reference(args)
    replacement = integer(args["replacement_card_id"], "replacement_card_id")
    quantity = integer(args["quantity"], "quantity")
    section = working_deck.section_name(args["section"])
    session.deck().replace_card(card, replacement, quantity, section)
    return session.changed(
        f"replaced {quantity} x {card_label(session.db, card)} "
        f"with {card_label(session.db, replacement)} in the {section}"
    )


def save_deck(session, args):
    path = session.save(optional_name(args.get("name"), "name"))
    return {
        "done": "saved a working copy of the deck",
        "file": str(path),
        "note": SAVED_NOTE,
    }


def export_deck(session, args):
    file_name = optional_name(args.get("file_name"), "file_name")
    # Looked up before the file is written, so that nothing can fail after a
    # file was created and leave that file unreported.
    issues = deck_issues(session.deck())
    path = session.export(file_name)
    return {
        "done": "exported the working deck to a new MTG Arena deck file",
        "file": str(path),
        "file_name": path.name,
        "folder": str(path.parent),
        "issues": [issue_info(issue) for issue in issues],
    }


# --------------------------------------------------------------------------
# Tool descriptions offered to the model
# --------------------------------------------------------------------------

SECTION = {
    "type": "string",
    "enum": list(decks.SECTIONS),
    "description": "The section of the deck.",
}
CARD_ID = {
    "type": "integer",
    "description": "The card's id in the card database: \"card_id\" in deck "
    "entries, \"id\" in card search results.",
}
CARD_NAME = {
    "type": "string",
    "description": "Only for a deck entry whose card_id is null (a card that "
    "was not identified in the card database): the entry's name. Use card_id "
    "for every other card.",
}
QUANTITY = {
    "type": "integer",
    "description": "The number of copies, at least 1.",
}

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
        "can be imported. Importing is refused while the working deck has "
        "changes that were not saved or exported, unless discard_changes is "
        "true.",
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
            "discard_changes": {
                "type": "boolean",
                "description": "Set this to true only after the user agreed "
                "to lose the changes of the working deck that were not saved "
                "or exported.",
            },
        },
        ("file_path",),
    ),
    "get_current_deck": (
        get_current_deck,
        "Get the working deck as it is now: its name, format, the file it "
        "was imported from (null for a deck that was started without a "
        "file), and the entries of its sections commander, companion, "
        "mainboard and sideboard. Each entry has card_id (null "
        "when the card was not identified in the card database), name, "
        "quantity (copies in the deck), the printing when the file gave one "
        "and, for identified cards, type, mana cost and \"owned\" (copies "
        "the user owns). Rules text is not included (use get_card_details). "
        "\"issues\" lists unknown, ambiguous and unowned cards and lines of "
        "the file that were left out. For counts, use get_deck_summary.",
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
    "add_card": (
        add_card,
        "Add copies of a card from the user's collection to a section of the "
        "working deck. Refused when the card is not in the card database, "
        "when the user owns no copies of it, or when the deck would then use "
        "more copies than the user owns, counting every section (basic lands "
        "have no limit). The result has \"done\" when the card was added and "
        "\"error\" when it was not.",
        {"card_id": CARD_ID, "quantity": QUANTITY, "section": SECTION},
        ("card_id", "quantity", "section"),
    ),
    "remove_card": (
        remove_card,
        "Remove copies of a card from a section of the working deck. Refused "
        "when the section holds fewer copies than asked. Give card_id, or "
        "card_name for an entry that has no card id.",
        {
            "card_id": CARD_ID,
            "card_name": CARD_NAME,
            "quantity": QUANTITY,
            "section": SECTION,
        },
        ("quantity", "section"),
    ),
    "move_card": (
        move_card,
        "Move copies of a card from one section of the working deck to "
        "another, for example from the mainboard to the sideboard. The "
        "copies keep their printing. Refused when the section holds fewer "
        "copies than asked. Give card_id, or card_name for an entry that has "
        "no card id.",
        {
            "card_id": CARD_ID,
            "card_name": CARD_NAME,
            "quantity": QUANTITY,
            "from_section": dict(SECTION, description="The section to take from."),
            "to_section": dict(SECTION, description="The section to move to."),
        },
        ("quantity", "from_section", "to_section"),
    ),
    "replace_card": (
        replace_card,
        "Replace copies of a card in a section of the working deck with the "
        "same number of copies of a card from the user's collection. The "
        "replacement is checked like an added card: the user must own it, in "
        "enough copies. When the call is refused nothing changes: the card "
        "that was to be replaced stays in the deck. Give card_id, or "
        "card_name for an entry that has no card id, for the card to take "
        "out.",
        {
            "card_id": CARD_ID,
            "card_name": CARD_NAME,
            "replacement_card_id": {
                "type": "integer",
                "description": "The id in the card database of the card to "
                "put in.",
            },
            "quantity": QUANTITY,
            "section": SECTION,
        },
        ("replacement_card_id", "quantity", "section"),
    ),
    "save_deck": (
        save_deck,
        "Save the working deck as a working copy in the application's own "
        "format (not a file for MTG Arena; use export_deck for that). A new "
        "file is always created and no existing file is replaced, so the "
        "name can differ from the one asked for: \"file\" in the result is "
        "the path of the file that was created. The deck was saved only if "
        "the result has \"file\". Saved copies cannot be opened again in the "
        "chat yet.",
        {
            "name": {
                "type": "string",
                "description": "Name for the saved copy; the deck's name when "
                "left out.",
            },
        },
        (),
    ),
    "export_deck": (
        export_deck,
        "Write the working deck to a new MTG Arena deck file (.txt) in the "
        "export folder. The application writes the file from the working "
        "deck; you do not supply its contents. A new file is always created "
        "and no existing file is ever replaced, so the name can differ from "
        "the one asked for: \"file\" in the result is the full path of the "
        "file that was created, \"file_name\" its name and \"folder\" the "
        "folder it is in. The deck was exported only if the result has "
        "\"file\"; an \"error\" means that no file was created. \"issues\" "
        "lists what still needs attention in the exported deck, such as "
        "cards the user does not own or that were not identified; those "
        "cards are written to the file as they are in the deck.",
        {
            "file_name": {
                "type": "string",
                "description": "Name for the file, for example \"My Green "
                "Deck\"; \".txt\" is added. It names the file only: the "
                "deck's name inside the file is not changed. The file is "
                "always created inside the export folder. Leave it out to "
                "name the file after the deck.",
            },
        },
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
