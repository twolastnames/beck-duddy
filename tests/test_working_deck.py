"""Tests for the editable working copy of a deck (bin/working_deck.py).

Run from the repository root:
  python -m unittest discover -s tests
"""

import dataclasses
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent / "bin"
sys.path.insert(0, str(BIN))

import card_tools  # noqa: E402
import test_decks  # noqa: E402  (the database schema and the sample cards)
import working_deck  # noqa: E402

# Owned in the sample cards: 4 Llanowar Elves, 2 Shock, 1 Forest (basic land),
# 1 Fire // Ice, 1 Delver of Secrets, 1 Lurrus, no Lost Relic.
DECK = (
    "About\nName Test Deck\n\n"
    "Deck\n"
    "3 Llanowar Elves (DOM) 168\n"
    "1 Shock (M21) 159\n"
    "2 Mystery Card (XYZ) 7\n"
    "10 Forest\n\n"
    "Sideboard\n"
    "1 Shock (DOM) 141\n"
)


def create_database(path):
    """Create a card database with the sample cards. Returns {name: card id}."""
    db = sqlite3.connect(str(path))
    db.executescript(test_decks.SCHEMA)
    ids = {}
    for name, type_line, copies in test_decks.CARDS:
        card_id = db.execute(
            "INSERT INTO descriptions (name, type) VALUES (?, ?)",
            (name, type_line),
        ).lastrowid
        db.executemany(
            "INSERT INTO printings (card_id, arena_id) VALUES (?, ?)",
            [(card_id, 70000 + card_id)] * copies,
        )
        ids[name] = card_id
    db.commit()
    db.close()
    return ids


class WorkingDeckTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

        database = self.folder / "knowledge.db"
        ids = create_database(database)
        self.db = card_tools.open_database(database)
        self.addCleanup(self.db.close)

        self.elves = ids["Llanowar Elves"]
        self.shock = ids["Shock"]
        self.forest = ids["Forest"]
        self.fire = ids["Fire // Ice"]
        self.delver = ids["Delver of Secrets // Insectile Aberration"]
        self.lurrus = ids["Lurrus of the Dream-Den"]
        self.relic = ids["Lost Relic"]
        self.source = self.folder / "deck.txt"

    # ----------------------------------------------------------------------

    def open_deck(self, text=DECK):
        self.source.write_text(text, encoding="utf-8")
        return working_deck.import_working_deck(self.db, self.source)

    @staticmethod
    def section(working, name):
        return [
            (e.card_id, e.quantity, e.card_name, e.set_code, e.collector_number)
            for e in getattr(working.get_current_deck(), name)
        ]

    @staticmethod
    def kinds(issues):
        return [issue.kind for issue in issues]

    def refused(self, working, method, *arguments):
        """The change is refused and leaves the working deck as it was."""
        before = dataclasses.asdict(working.get_current_deck())
        with self.assertRaises(working_deck.EditError):
            getattr(working, method)(*arguments)
        self.assertEqual(dataclasses.asdict(working.get_current_deck()), before)

    # ----------------------------------------------------------------------
    # The working copy
    # ----------------------------------------------------------------------

    def test_working_copy_matches_the_imported_deck(self):
        working = self.open_deck()
        deck = working.get_current_deck()
        self.assertEqual(deck, working.original)
        self.assertIsNot(deck, working.original)
        self.assertEqual(deck.name, "Test Deck")
        self.assertEqual(deck.source, str(self.source))
        self.assertEqual(
            self.section(working, "mainboard"),
            [
                (self.elves, 3, "Llanowar Elves", "DOM", "168"),
                (self.shock, 1, "Shock", "M21", "159"),
                (None, 2, "Mystery Card", "XYZ", "7"),
                (self.forest, 10, "Forest", None, None),
            ],
        )
        self.assertEqual(
            self.section(working, "sideboard"),
            [(self.shock, 1, "Shock", "DOM", "141")],
        )
        self.assertEqual(self.kinds(working.import_issues), ["unknown"])

    def test_working_copy_joins_entries_of_the_same_card(self):
        working = self.open_deck("Deck\n1 Fire /// Ice\n1 Fire // Ice\n")
        self.assertEqual(len(working.original.mainboard), 2)
        self.assertEqual(
            self.section(working, "mainboard"),
            [(self.fire, 2, "Fire /// Ice", None, None)],
        )

    def test_original_deck_and_source_file_are_not_changed(self):
        working = self.open_deck()

        def file_state():
            return self.source.read_bytes(), self.source.stat().st_mtime_ns

        original = working.original
        before = file_state()

        working.add_card(self.elves, 1, "mainboard")
        working.remove_card(self.forest, 4, "mainboard")
        working.move_card(self.shock, 1, "mainboard", "sideboard")
        working.replace_card("Mystery Card", self.fire, 1, "mainboard")
        working.save_deck(self.folder / "saved")
        working.export_deck(directory=self.folder / "exported")

        self.assertEqual(file_state(), before)
        self.assertEqual(working.original, original)
        self.assertNotEqual(working.get_current_deck(), original)

        working.original.mainboard.clear()
        self.assertEqual(working.original, original)

    # ----------------------------------------------------------------------
    # Adding
    # ----------------------------------------------------------------------

    def test_add_card(self):
        working = self.open_deck()
        working.add_card(self.elves, 1, "deck")
        working.add_card(self.fire, 1, "sideboard")
        working.add_card(self.delver, 1, "sideboard")
        working.add_card(self.forest, 30, "mainboard")
        self.assertEqual(
            self.section(working, "mainboard"),
            [
                (self.elves, 4, "Llanowar Elves", "DOM", "168"),
                (self.shock, 1, "Shock", "M21", "159"),
                (None, 2, "Mystery Card", "XYZ", "7"),
                (self.forest, 40, "Forest", None, None),
            ],
        )
        # New entries get the names that MTG Arena deck files use.
        self.assertEqual(
            self.section(working, "sideboard"),
            [
                (self.shock, 1, "Shock", "DOM", "141"),
                (self.fire, 1, "Fire /// Ice", None, None),
                (self.delver, 1, "Delver of Secrets", None, None),
            ],
        )

    def test_add_card_is_limited_to_the_copies_owned(self):
        working = self.open_deck()
        # 3 of the 4 Llanowar Elves and both Shocks are already in the deck.
        self.refused(working, "add_card", self.elves, 2, "mainboard")
        self.refused(working, "add_card", self.shock, 1, "sideboard")
        self.refused(working, "add_card", self.relic, 1, "mainboard")
        self.refused(working, "add_card", 9999, 1, "mainboard")

    def test_bad_arguments_are_refused(self):
        working = self.open_deck()
        for quantity in (0, -1, True, "2", 1.5, None):
            with self.subTest(quantity=quantity):
                self.refused(working, "add_card", self.elves, quantity, "mainboard")
                self.refused(
                    working, "remove_card", self.elves, quantity, "mainboard"
                )
        for section in ("graveyard", "", None):
            with self.subTest(section=section):
                self.refused(working, "add_card", self.elves, 1, section)
                self.refused(working, "remove_card", self.elves, 1, section)
        for card in ("Llanowar Elves", True, 1.5, None):
            with self.subTest(card=card):
                self.refused(working, "add_card", card, 1, "mainboard")
        for card in (True, 1.5, None, " "):
            with self.subTest(card=card):
                self.refused(working, "remove_card", card, 1, "mainboard")

    # ----------------------------------------------------------------------
    # Removing
    # ----------------------------------------------------------------------

    def test_remove_card(self):
        working = self.open_deck()
        working.remove_card(self.elves, 2, "mainboard")
        self.assertEqual(
            self.section(working, "mainboard")[0],
            (self.elves, 1, "Llanowar Elves", "DOM", "168"),
        )

        working.remove_card(self.elves, 1, "mainboard")
        working.remove_card("mystery card", 1, "mainboard")
        self.assertEqual(
            self.section(working, "mainboard"),
            [
                (self.shock, 1, "Shock", "M21", "159"),
                (None, 1, "Mystery Card", "XYZ", "7"),
                (self.forest, 10, "Forest", None, None),
            ],
        )

        self.refused(working, "remove_card", self.shock, 2, "mainboard")
        self.refused(working, "remove_card", self.elves, 1, "mainboard")
        self.refused(working, "remove_card", self.forest, 1, "sideboard")
        # A name only refers to an entry that has no card id.
        self.refused(working, "remove_card", "Shock", 1, "mainboard")

    # ----------------------------------------------------------------------
    # Moving
    # ----------------------------------------------------------------------

    def test_move_card(self):
        working = self.open_deck()
        working.move_card(self.shock, 1, "mainboard", "sideboard")
        working.move_card(self.elves, 2, "mainboard", "sideboard")
        working.move_card("Mystery Card", 2, "mainboard", "sideboard")
        self.assertEqual(
            self.section(working, "mainboard"),
            [
                (self.elves, 1, "Llanowar Elves", "DOM", "168"),
                (self.forest, 10, "Forest", None, None),
            ],
        )
        self.assertEqual(
            self.section(working, "sideboard"),
            [
                (self.shock, 1, "Shock", "DOM", "141"),
                (self.shock, 1, "Shock", "M21", "159"),
                (self.elves, 2, "Llanowar Elves", "DOM", "168"),
                (None, 2, "Mystery Card", "XYZ", "7"),
            ],
        )

        self.refused(working, "move_card", self.elves, 2, "mainboard", "sideboard")
        self.refused(working, "move_card", self.elves, 1, "mainboard", "mainboard")
        self.refused(working, "move_card", self.forest, 1, "sideboard", "mainboard")

        working.move_card(self.elves, 1, "mainboard", "sideboard")
        self.assertEqual(
            self.section(working, "mainboard"),
            [(self.forest, 10, "Forest", None, None)],
        )
        self.assertEqual(
            self.section(working, "sideboard")[2],
            (self.elves, 3, "Llanowar Elves", "DOM", "168"),
        )

    def test_move_that_needs_another_copy_is_refused(self):
        # A companion that is also listed in the sideboard is one copy; in
        # the mainboard it would be a second one.
        working = self.open_deck(
            "Companion\n1 Lurrus of the Dream-Den\n\n"
            "Deck\n4 Llanowar Elves\n\n"
            "Sideboard\n1 Lurrus of the Dream-Den\n"
        )
        self.assertEqual(working.issues(), [])
        self.refused(
            working, "move_card", self.lurrus, 1, "sideboard", "mainboard"
        )

    # ----------------------------------------------------------------------
    # Replacing
    # ----------------------------------------------------------------------

    def test_replace_card(self):
        working = self.open_deck()
        working.replace_card("Mystery Card", self.fire, 1, "mainboard")
        working.replace_card(self.shock, self.elves, 1, "mainboard")
        self.assertEqual(
            self.section(working, "mainboard"),
            [
                (self.elves, 4, "Llanowar Elves", "DOM", "168"),
                (None, 1, "Mystery Card", "XYZ", "7"),
                (self.forest, 10, "Forest", None, None),
                (self.fire, 1, "Fire /// Ice", None, None),
            ],
        )
        self.assertEqual(
            self.section(working, "sideboard"),
            [(self.shock, 1, "Shock", "DOM", "141")],
        )

        # The only Fire // Ice owned is already in the deck.
        self.refused(
            working, "replace_card", "Mystery Card", self.fire, 1, "mainboard"
        )
        self.refused(
            working, "replace_card", "Mystery Card", self.relic, 1, "mainboard"
        )
        self.refused(
            working, "replace_card", "Mystery Card", 9999, 1, "mainboard"
        )
        self.refused(
            working, "replace_card", self.elves, self.elves, 1, "mainboard"
        )
        # Only one Delver of Secrets is owned.
        self.refused(
            working, "replace_card", self.forest, self.delver, 2, "mainboard"
        )
        # Only one Fire // Ice is there to replace.
        self.refused(
            working, "replace_card", self.fire, self.delver, 2, "mainboard"
        )

    # ----------------------------------------------------------------------
    # Issues
    # ----------------------------------------------------------------------

    def test_issues_follow_the_working_deck(self):
        working = self.open_deck()
        self.assertEqual(self.kinds(working.issues()), ["unknown"])
        working.replace_card("Mystery Card", self.fire, 1, "mainboard")
        self.assertEqual(self.kinds(working.issues()), ["unknown"])
        working.remove_card("Mystery Card", 1, "mainboard")
        self.assertEqual(working.issues(), [])
        self.assertEqual(self.kinds(working.import_issues), ["unknown"])

    def test_cards_beyond_the_copies_owned_stay_in_the_deck(self):
        working = self.open_deck("Deck\n4 Shock\n1 Lost Relic\n")
        self.assertEqual(
            self.section(working, "mainboard"),
            [
                (self.shock, 4, "Shock", None, None),
                (self.relic, 1, "Lost Relic", None, None),
            ],
        )
        self.assertEqual(self.kinds(working.issues()), ["unowned", "unowned"])

        # They can be moved and removed, but no more can be added.
        self.refused(working, "add_card", self.shock, 1, "sideboard")
        working.move_card(self.shock, 3, "mainboard", "sideboard")
        working.move_card(self.relic, 1, "mainboard", "sideboard")
        working.remove_card(self.shock, 1, "sideboard")
        self.assertEqual(
            self.section(working, "sideboard"),
            [
                (self.shock, 2, "Shock", None, None),
                (self.relic, 1, "Lost Relic", None, None),
            ],
        )
        self.assertEqual(self.kinds(working.issues()), ["unowned", "unowned"])

        working.remove_card(self.shock, 1, "sideboard")
        self.assertEqual(self.kinds(working.issues()), ["unowned"])

    # ----------------------------------------------------------------------
    # Saving
    # ----------------------------------------------------------------------

    def test_save_deck(self):
        working = self.open_deck()
        working.add_card(self.elves, 1, "mainboard")
        saved = self.folder / "saved"

        first = working.save_deck(saved)
        self.assertEqual(first, saved / "Test Deck.json")
        data = json.loads(first.read_text(encoding="utf-8"))
        self.assertEqual(data["name"], "Test Deck")
        self.assertIsNone(data["format"])
        self.assertEqual(
            data["mainboard"][0],
            {
                "card_id": self.elves,
                "quantity": 4,
                "card_name": "Llanowar Elves",
                "set_code": "DOM",
                "collector_number": "168",
            },
        )
        self.assertEqual(
            data["mainboard"][2],
            {
                "card_id": None,
                "quantity": 2,
                "card_name": "Mystery Card",
                "set_code": "XYZ",
                "collector_number": "7",
            },
        )
        self.assertEqual(len(data["sideboard"]), 1)
        self.assertEqual(data["commander"], [])

    def test_save_deck_never_replaces_a_file(self):
        working = self.open_deck()
        saved = self.folder / "saved"
        first = working.save_deck(saved)
        content = first.read_bytes()

        working.remove_card(self.elves, 3, "mainboard")
        second = working.save_deck(saved)
        self.assertEqual(second, saved / "Test Deck-2.json")
        self.assertEqual(first.read_bytes(), content)
        self.assertNotEqual(second.read_bytes(), content)

        third = working.save_deck(saved, name="../../escape")
        self.assertEqual(third, saved / "escape.json")
        self.assertEqual(len(list(saved.iterdir())), 3)


if __name__ == "__main__":
    unittest.main()
