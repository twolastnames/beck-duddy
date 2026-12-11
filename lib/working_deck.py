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