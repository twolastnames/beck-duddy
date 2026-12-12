"""An editable working copy of a deck.

decks.import_deck turns a deck file into a Deck. A WorkingDeck keeps that
deck as it was imported and holds a separate copy of it that can be changed
with add_card, remove_card, move_card and replace_card. Changes only ever
touch the working copy, which lives in memory: never the imported deck, and
never the file it came from. A WorkingDeck can also be started without a
file, as a new deck with no cards (see new_working_deck).

A change is made on a draft first and kept only when it is allowed, so a
refused change (EditError) leaves the working deck exactly as it was. A
change is refused when it would make the deck use more copies of a card than
the user owns; what counts as owned is decided by decks.check_ownership, the
same check the import uses. Cards that came with the imported deck stay in
the working deck even when they are not owned or not identified, and can
still be moved, removed or replaced.

save_deck writes the working deck to a new JSON file and export_deck writes
it to a new MTG Arena deck file. Neither ever replaces an existing file.
Nothing here talks to an AI model.
"""

import copy
import dataclasses
import json
import sqlite3
from pathlib import Path

import card_tools
import decks

SECTION_ALIASES = {"deck": "mainboard", "main": "mainboard", "side": "sideboard"}

SAVE_VERSION = 1

# The longest deck name whose "Name ..." line of a deck file is read back.
MAX_NAME_LENGTH = decks.MAX_LINE_LENGTH - len("Name ")


class EditError(decks.DeckError):
    """A change to a working deck was refused; the deck is as it was."""


# --------------------------------------------------------------------------
# Checking what a change asks for
# --------------------------------------------------------------------------

def section_name(name):
    """The standard name of a deck section; EditError when there is none."""
    key = str(name or "").strip().lower()
    key = SECTION_ALIASES.get(key, key)
    if key not in decks.SECTIONS:
        raise EditError(
            f"unknown deck section {name!r}: use {', '.join(decks.SECTIONS)}"
        )
    return key


def checked_quantity(quantity):
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise EditError(
            f"the quantity must be a whole number of at least 1, not {quantity!r}"
        )
    return quantity


# --------------------------------------------------------------------------
# Entries of a section
# --------------------------------------------------------------------------

def entry_key(entry):
    """What makes two entries of a section the same: the card and the printing."""
    card = entry.card_id if entry.card_id is not None else entry.card_name.casefold()
    return (card, entry.set_code, entry.collector_number)


def put(entries, card):
    """Add an entry to a section, joining one for the same card and printing."""
    for entry in entries:
        if entry_key(entry) == entry_key(card):
            entry.quantity += card.quantity
            return
    entries.append(card)


def put_card(entries, row, quantity):
    """Add copies of a card from the database (a row of card_tools) to a section.

    The database does not say which printing the user owns, so the copies
    join the card's entry in the section: the one without printing
    information when there is one, otherwise the card's first entry. A new
    entry gets the name that MTG Arena deck files use for the card.
    """
    same = [entry for entry in entries if entry.card_id == row["id"]]
    plain = [
        entry for entry in same
        if entry.set_code is None and entry.collector_number is None
    ]
    if same:
        (plain or same)[0].quantity += quantity
    else:
        name = decks.arena_name(row["name"], row["type"])
        entries.append(decks.DeckCard(row["id"], quantity, name))


def take(entries, card, quantity, section):
    """Remove copies of a card from a section. Returns them as [DeckCard].

    card is a card id, or the name of an entry that has no card id (a card
    the import could not identify). When the card has several entries
    (printings), copies are taken from the last one first; the copies
    returned keep their printing. Entries left with no copies are removed.
    EditError is raised, and nothing is taken, when the section does not
    hold that many copies.
    """
    if isinstance(card, int) and not isinstance(card, bool):
        matches = [entry for entry in entries if entry.card_id == card]
        label = matches[0].card_name if matches else f"card id {card}"
        missing = "it is not there"
    elif isinstance(card, str) and card.strip():
        label = decks.one_line(card)
        matches = [
            entry for entry in entries
            if entry.card_id is None
            and entry.card_name.casefold() == label.casefold()
        ]
        missing = (
            "no entry without a card id has that name there "
            "(use the card id for an identified card)"
        )
    else:
        raise EditError(
            "give a card id, or the name of an entry that has no card id, "
            f"not {card!r}"
        )

    present = sum(entry.quantity for entry in matches)
    if quantity > present:
        found = f"only {present} there" if present else missing
        raise EditError(
            f"cannot take {quantity} of {label} from the {section}: {found}"
        )

    taken = []
    for entry in reversed(matches):
        part = min(quantity, entry.quantity)
        if part:
            taken.append(dataclasses.replace(entry, quantity=part))
            entry.quantity -= part
            quantity -= part
    entries[:] = [entry for entry in entries if entry.quantity > 0]
    taken.reverse()
    return taken


def working_copy(deck):
    """A separate copy of a deck, to be edited.

    The name, format, sections, quantities and printing information are
    kept. Entries of one section for the same card and printing are joined.
    """
    result = decks.Deck(name=deck.name, format=deck.format, source=deck.source)
    for section, entry in deck.entries():
        put(getattr(result, section), dataclasses.replace(entry))
    return result


def overused(db, deck):
    """{card name: copies in the deck} for cards used beyond the copies owned."""
    return {
        issue.card_name: issue.quantity
        for issue in decks.check_ownership(db, deck)
        if issue.kind == "unowned"
    }


# --------------------------------------------------------------------------
# The working deck
# --------------------------------------------------------------------------

class WorkingDeck:
    """A deck as it was imported or started, with an editable working copy of it.

    db is the card knowledge database as opened by card_tools.open_database.
    deck is the imported Deck and issues what its import reported; for a new
    deck, deck is a Deck without cards and there are no issues. The
    sections are "commander", "companion", "mainboard" and "sideboard"
    ("deck", "main" and "side" are also understood).
    """

    def __init__(self, db, deck, issues=()):
        self._db = db
        self._original = copy.deepcopy(deck)
        self._deck = working_copy(deck)
        self.import_issues = tuple(issues)

    @property
    def original(self):
        """The deck as it was imported, or started without cards.

        A fresh copy every time, so nothing that is done to it can reach the
        one kept here.
        """
        return copy.deepcopy(self._original)

    def get_current_deck(self):
        """The working deck: the Deck that the changes below are made to."""
        return self._deck

    def issues(self):
        """What is wrong with the working deck as it is now. Returns [Issue].

        Entries that are not identified in the card database (unknown or
        ambiguous names) and cards used beyond the copies owned.
        """
        try:
            # Names are looked up again on a copy to tell which entries are
            # unknown and which are ambiguous; the working deck is not touched.
            return (
                decks.resolve_deck(self._db, copy.deepcopy(self._deck))
                + decks.check_ownership(self._db, self._deck)
            )
        except sqlite3.Error as exc:
            raise decks.DeckError(f"database error: {exc}") from exc

    # ----------------------------------------------------------------------
    # Changes
    # ----------------------------------------------------------------------

    def add_card(self, card_id, quantity, section):
        """Add copies of a card the user owns to a section.

        The card must be in the card database and the user must own enough
        copies of it, counting the ones already in the working deck.
        """
        section = section_name(section)
        quantity = checked_quantity(quantity)

        def edit(draft):
            put_card(getattr(draft, section), self._owned_card(card_id), quantity)

        self._apply(edit)

    def remove_card(self, card, quantity, section):
        """Remove copies of a card from a section.

        card is a card id, or the name of an entry that has no card id.
        """
        section = section_name(section)
        quantity = checked_quantity(quantity)
        self._apply(
            lambda draft: take(getattr(draft, section), card, quantity, section)
        )

    def move_card(self, card, quantity, source, destination):
        """Move copies of a card from one section to another.

        card is a card id, or the name of an entry that has no card id. The
        copies keep their printing information.
        """
        source = section_name(source)
        destination = section_name(destination)
        quantity = checked_quantity(quantity)
        if source == destination:
            raise EditError(f"the cards are already in the {source}")

        def edit(draft):
            for part in take(getattr(draft, source), card, quantity, source):
                put(getattr(draft, destination), part)

        self._apply(edit)

    def replace_card(self, card, replacement_id, quantity, section):
        """Replace copies of a card in a section with a card the user owns.

        card is a card id, or the name of an entry that has no card id. The
        replacement must be in the card database and the user must own
        enough copies of it, counting the ones already in the working deck.
        """
        section = section_name(section)
        quantity = checked_quantity(quantity)

        def edit(draft):
            row = self._owned_card(replacement_id)
            if card == replacement_id:
                raise EditError("the replacement is the same card")
            entries = getattr(draft, section)
            take(entries, card, quantity, section)
            put_card(entries, row, quantity)

        self._apply(edit)

    def _owned_card(self, card_id):
        """The database row of a card that may be added; EditError otherwise."""
        if isinstance(card_id, bool) or not isinstance(card_id, int):
            raise EditError(f"the card id must be a whole number, not {card_id!r}")
        row = card_tools.card_by_id(self._db, card_id)
        if row is None:
            raise EditError(f"no card with id {card_id} is in the card database")
        if row["owned"] == 0:
            raise EditError(
                f"{row['name']} cannot be added: you own no copies of it"
            )
        return row

    def _apply(self, edit):
        """Make a change on a draft of the working deck; keep it when allowed.

        The change is refused when it makes the deck use more copies of a
        card than the user owns, unless the deck already used at least that
        many (cards that came with the import can be moved and removed).
        """
        try:
            draft = copy.deepcopy(self._deck)
            edit(draft)
            before = overused(self._db, self._deck)
            for issue in decks.check_ownership(self._db, draft):
                if (
                    issue.kind == "unowned"
                    and issue.quantity > before.get(issue.card_name, 0)
                ):
                    owned = f"only {issue.owned}" if issue.owned else "none"
                    raise EditError(
                        f"that would put {issue.quantity} x {issue.card_name} "
                        f"in the deck: you own {owned}"
                    )
        except sqlite3.Error as exc:
            raise EditError(f"database error: {exc}") from exc

        for section in decks.SECTIONS:
            setattr(self._deck, section, getattr(draft, section))

    # ----------------------------------------------------------------------
    # Saving and exporting
    # ----------------------------------------------------------------------

    def save_deck(self, directory, name=None):
        """Save the working deck as a new JSON file. Returns the file's path.

        The file is created in directory (which is created when missing) and
        named after name, or else after the deck. An existing file is never
        replaced: when the name is taken, "-2", "-3" and so on is added.
        """
        stem = decks.file_stem(name or self._deck.name or "deck")
        text = json.dumps(
            {"version": SAVE_VERSION, **dataclasses.asdict(self._deck)},
            ensure_ascii=False, indent=1,
        ) + "\n"
        try:
            return decks.write_new_file(
                Path(directory).resolve() / f"{stem}.json", text
            )
        except OSError as exc:
            raise decks.DeckError(
                f"cannot save the deck in {directory}: {exc}"
            ) from exc

    def export_deck(self, file_path=None, directory=None):
        """Write the working deck to a new MTG Arena deck file. Returns its path.

        The arguments are those of decks.export_deck, which does the work: a
        new .txt file is always created, in directory only when one is
        given, and no existing file is ever replaced.
        """
        return decks.export_deck(self._deck, file_path, directory)


def import_working_deck(db, file_path, directory=None, deck_format=None):
    """Import a deck file and return a WorkingDeck for it.

    The arguments are those of decks.import_deck, which does the import; the
    file is only read.
    """
    deck, issues = decks.import_deck(db, file_path, directory, deck_format)
    return WorkingDeck(db, deck, issues)


def new_working_deck(db, name=None):
    """Start a new deck with no cards and return a WorkingDeck for it.

    The name is optional: without one, or with a blank one, the deck has no
    name. No file is read or created. DeckError is raised for a name that is
    too long to be written to a deck file.
    """
    name = decks.one_line(str(name or "")) or None
    if name and len(name) > MAX_NAME_LENGTH:
        raise decks.DeckError(
            f"the deck name is too long: use at most {MAX_NAME_LENGTH} characters"
        )
    return WorkingDeck(db, decks.Deck(name=name))
