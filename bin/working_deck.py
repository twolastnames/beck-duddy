"""An editable working copy of an imported deck.

decks.import_deck turns a deck file into a Deck. A WorkingDeck keeps that
deck as it was imported and holds a separate copy of it that can be changed
with add_card, remove_card, move_card and replace_card. Changes only ever
touch the working copy, which lives in memory: never the imported deck, and
never the file it came from.

A change is made on a draft first and kept only when it is allowed, so a
refused change (EditError) leaves the working deck exactly as it was. A
change is refused when it would make the deck use more copies of a card than
the user owns; what counts as owned is decided by decks.check_ownership, the
same check the import uses. Cards that came with the imported deck stay in
the working deck even when they are not owned or not identified, and can
still be moved, removed or replaced.

save_deck writes the working deck to a new JSON file. It never replaces an
existing file. Nothing here talks to an AI model.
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
MAX_STEM_LENGTH = 80
MAX_SAVE_ATTEMPTS = 1000
WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)
}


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
    information when there is one, otherwise the card's first entry.
    """
    same = [entry for entry in entries if entry.card_id == row["id"]]
    plain = [
        entry for entry in same
        if entry.set_code is None and entry.collector_number is None
    ]
    if same:
        (plain or same)[0].quantity += quantity
    else:
        entries.append(decks.DeckCard(row["id"], quantity, row["name"]))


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


def file_stem(name):
    """A safe file name, without extension, made from a deck name."""
    stem = "".join(ch if ch.isalnum() or ch in " -_" else "_" for ch in str(name))
    stem = " ".join(stem.split()).strip(" _-")[:MAX_STEM_LENGTH].rstrip(" _-")
    if not stem:
        stem = "deck"
    if stem.upper() in WINDOWS_RESERVED:
        stem = f"deck-{stem}"
    return stem


# --------------------------------------------------------------------------
# The working deck
# --------------------------------------------------------------------------

class WorkingDeck:
    """An imported deck together with an editable working copy of it.

    db is the card knowledge database as opened by card_tools.open_database.
    deck is the imported Deck and issues what its import reported. The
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
        """The deck as it was imported.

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
    # Saving
    # ----------------------------------------------------------------------

    def save_deck(self, directory, name=None):
        """Save the working deck as a new JSON file. Returns the file's path.

        The file is created in directory (which is created when missing) and
        named after name, or else after the deck. An existing file is never
        replaced: when the name is taken, "-2", "-3" and so on is added.
        """
        stem = file_stem(name or self._deck.name or "deck")
        text = json.dumps(
            {"version": SAVE_VERSION, **dataclasses.asdict(self._deck)},
            ensure_ascii=False, indent=1,
        ) + "\n"

        try:
            folder = Path(directory).resolve()
            folder.mkdir(parents=True, exist_ok=True)
            for number in range(1, MAX_SAVE_ATTEMPTS + 1):
                suffix = "" if number == 1 else f"-{number}"
                path = folder / f"{stem}{suffix}.json"
                try:
                    handle = open(path, "x", encoding="utf-8")
                except FileExistsError:
                    continue
                try:
                    with handle:
                        handle.write(text)
                except OSError:
                    # Only the file created just above, left half written.
                    path.unlink(missing_ok=True)
                    raise
                return path
        except OSError as exc:
            raise decks.DeckError(
                f"cannot save the deck in {directory}: {exc}"
            ) from exc
        raise decks.DeckError(
            f"too many saved decks are named {stem} in {directory}"
        )


def import_working_deck(db, file_path, directory=None, deck_format=None):
    """Import a deck file and return a WorkingDeck for it.

    The arguments are those of decks.import_deck, which does the import; the
    file is only read.
    """
    deck, issues = decks.import_deck(db, file_path, directory, deck_format)
    return WorkingDeck(db, deck, issues)
