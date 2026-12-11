"""Tests for importing MTG Arena deck files (lib/decks.py).

Run from the repository root:
  python -m unittest discover -s tests
"""

import importlib.machinery
import importlib.util
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"  # the programs; the database schema is read from here
LIB = ROOT / "lib"  # the modules that are tested
sys.path.insert(0, str(LIB))

import card_tools  # noqa: E402
import decks  # noqa: E402


def knowledge_schema():
    """The schema that bin/construct_knowledge gives the card database."""
    loader = importlib.machinery.SourceFileLoader(
        "construct_knowledge", str(BIN / "construct_knowledge")
    )
    spec = importlib.util.spec_from_loader("construct_knowledge", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module.SCHEMA


SCHEMA = knowledge_schema()

# (name, type line, copies owned). Not all of these are real cards.
CARDS = (
    ("Llanowar Elves", "Creature — Elf Druid", 4),
    ("Shock", "Instant", 2),
    ("Forest", "Basic Land — Forest", 1),
    ("Lurrus of the Dream-Den", "Legendary Creature — Cat Nightmare", 1),
    ("Atraxa, Praetors' Voice", "Legendary Creature — Phyrexian Angel Horror", 1),
    ("Fire // Ice", "Instant // Instant", 1),
    (
        "Delver of Secrets // Insectile Aberration",
        "Creature — Human Wizard // Creature — Human Insect",
        1,
    ),
    ("Twin Peak // North Face", "Land // Land", 1),
    ("Twin Peak // South Face", "Land // Land", 1),
    ("Lost Relic", "Artifact", 0),
)


class ImportDeckTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

        database = self.folder / "knowledge.db"
        db = sqlite3.connect(str(database))
        db.executescript(SCHEMA)
        self.ids = {}
        for name, type_line, copies in CARDS:
            card_id = db.execute(
                "INSERT INTO descriptions (name, type) VALUES (?, ?)",
                (name, type_line),
            ).lastrowid
            db.executemany(
                "INSERT INTO printings (card_id, arena_id) VALUES (?, ?)",
                [(card_id, 70000 + card_id)] * copies,
            )
            self.ids[name] = card_id
        db.commit()
        db.close()

        self.db = card_tools.open_database(database)
        self.addCleanup(self.db.close)

        self.decks = self.folder / "decks"
        self.decks.mkdir()

    # ----------------------------------------------------------------------

    def write(self, text, name="deck.txt"):
        path = self.decks / name
        path.write_text(text, encoding="utf-8")
        return path

    def import_text(self, text, **options):
        return decks.import_deck(self.db, self.write(text), **options)

    @staticmethod
    def rows(entries):
        return [
            (e.card_id, e.quantity, e.card_name, e.set_code, e.collector_number)
            for e in entries
        ]

    @staticmethod
    def kinds(issues):
        return [issue.kind for issue in issues]

    # ----------------------------------------------------------------------
    # Sections
    # ----------------------------------------------------------------------

    def test_basic_deck(self):
        deck, issues = self.import_text("Deck\n4 Llanowar Elves\n2 Shock\n")
        self.assertEqual(issues, [])
        self.assertEqual(
            self.rows(deck.mainboard),
            [
                (self.ids["Llanowar Elves"], 4, "Llanowar Elves", None, None),
                (self.ids["Shock"], 2, "Shock", None, None),
            ],
        )
        self.assertEqual(deck.sideboard, [])
        self.assertEqual(deck.commander, [])
        self.assertEqual(deck.companion, [])
        self.assertIsNone(deck.name)
        self.assertIsNone(deck.format)

    def test_name_mainboard_and_sideboard(self):
        deck, issues = self.import_text(
            "About\nName Example Deck\n\n"
            "Deck\n4 Llanowar Elves\n\n"
            "Sideboard\n2 Shock\n"
        )
        self.assertEqual(issues, [])
        self.assertEqual(deck.name, "Example Deck")
        self.assertEqual(
            self.rows(deck.mainboard),
            [(self.ids["Llanowar Elves"], 4, "Llanowar Elves", None, None)],
        )
        self.assertEqual(
            self.rows(deck.sideboard),
            [(self.ids["Shock"], 2, "Shock", None, None)],
        )

    def test_commander(self):
        deck, issues = self.import_text(
            "Commander\n1 Atraxa, Praetors' Voice\n\nDeck\n4 Llanowar Elves\n"
        )
        self.assertEqual(issues, [])
        self.assertEqual(
            self.rows(deck.commander),
            [(
                self.ids["Atraxa, Praetors' Voice"], 1,
                "Atraxa, Praetors' Voice", None, None,
            )],
        )
        self.assertEqual(
            self.rows(deck.mainboard),
            [(self.ids["Llanowar Elves"], 4, "Llanowar Elves", None, None)],
        )

    def test_companion_also_listed_in_the_sideboard(self):
        deck, issues = self.import_text(
            "Companion\n1 Lurrus of the Dream-Den\n\n"
            "Deck\n4 Llanowar Elves\n\n"
            "Sideboard\n1 Lurrus of the Dream-Den\n"
        )
        lurrus = (
            self.ids["Lurrus of the Dream-Den"], 1,
            "Lurrus of the Dream-Den", None, None,
        )
        self.assertEqual(issues, [])
        self.assertEqual(self.rows(deck.companion), [lurrus])
        self.assertEqual(self.rows(deck.sideboard), [lurrus])

    def test_companion_also_in_the_mainboard_needs_two_copies(self):
        deck, issues = self.import_text(
            "Companion\n1 Lurrus of the Dream-Den\n\n"
            "Deck\n1 Lurrus of the Dream-Den\n"
        )
        self.assertEqual(self.kinds(issues), ["unowned"])
        self.assertEqual(issues[0].quantity, 2)
        self.assertEqual(issues[0].owned, 1)

    def test_cards_before_any_heading_go_to_the_mainboard(self):
        deck, issues = self.import_text("4 Llanowar Elves\n2 Shock\n")
        self.assertEqual(issues, [])
        self.assertEqual(len(deck.mainboard), 2)

    # ----------------------------------------------------------------------
    # Card entries
    # ----------------------------------------------------------------------

    def test_entries_with_and_without_printing_information(self):
        deck, issues = self.import_text(
            "Deck\n4 Llanowar Elves (DOM) 168\n2 Shock\n"
        )
        self.assertEqual(issues, [])
        self.assertEqual(
            self.rows(deck.mainboard),
            [
                (self.ids["Llanowar Elves"], 4, "Llanowar Elves", "DOM", "168"),
                (self.ids["Shock"], 2, "Shock", None, None),
            ],
        )

    def test_repeated_entries(self):
        deck, issues = self.import_text(
            "Deck\n"
            "2 Llanowar Elves\n"
            "1 Shock (M21) 159\n"
            "2 Llanowar Elves\n"
            "1 Shock (DOM) 141\n"
        )
        self.assertEqual(issues, [])
        self.assertEqual(
            self.rows(deck.mainboard),
            [
                (self.ids["Llanowar Elves"], 4, "Llanowar Elves", None, None),
                (self.ids["Shock"], 1, "Shock", "M21", "159"),
                (self.ids["Shock"], 1, "Shock", "DOM", "141"),
            ],
        )

    def test_names_of_cards_with_several_faces(self):
        deck, issues = self.import_text(
            "Deck\n1 Fire /// Ice\n1 Delver of Secrets\n"
        )
        self.assertEqual(issues, [])
        self.assertEqual(
            self.rows(deck.mainboard),
            [
                (self.ids["Fire // Ice"], 1, "Fire /// Ice", None, None),
                (
                    self.ids["Delver of Secrets // Insectile Aberration"], 1,
                    "Delver of Secrets", None, None,
                ),
            ],
        )

    def test_whitespace_and_spelling_variations(self):
        path = self.decks / "deck.txt"
        path.write_bytes(
            b"\xef\xbb\xbfabout\r\n"
            b"  Name:  My   Deck \r\n"
            b"\r\n\r\n"
            b"DECK:\r\n"
            b"\t4x  Llanowar   Elves  (dom)  168 \r\n"
            b"   2 Shock\r\n"
            b"sideboard\r\n"
            b"1 Forest\r\n"
        )
        deck, issues = decks.import_deck(self.db, path)
        self.assertEqual(issues, [])
        self.assertEqual(deck.name, "My Deck")
        self.assertEqual(
            self.rows(deck.mainboard),
            [
                (self.ids["Llanowar Elves"], 4, "Llanowar Elves", "dom", "168"),
                (self.ids["Shock"], 2, "Shock", None, None),
            ],
        )
        self.assertEqual(
            self.rows(deck.sideboard),
            [(self.ids["Forest"], 1, "Forest", None, None)],
        )

    def test_parsing_needs_no_database(self):
        deck, issues = decks.parse_deck("Deck\n4 Any Card (SET) 12\n")
        self.assertEqual(issues, [])
        self.assertEqual(
            self.rows(deck.mainboard), [(None, 4, "Any Card", "SET", "12")]
        )

    # ----------------------------------------------------------------------
    # Problems that are reported
    # ----------------------------------------------------------------------

    def test_unknown_card_is_kept_and_reported(self):
        deck, issues = self.import_text(
            "Deck\n4 Llanowar Elves\n3 Nonexistent Card (XYZ) 7\n"
        )
        self.assertEqual(
            self.rows(deck.mainboard),
            [
                (self.ids["Llanowar Elves"], 4, "Llanowar Elves", None, None),
                (None, 3, "Nonexistent Card", "XYZ", "7"),
            ],
        )
        self.assertEqual(self.kinds(issues), ["unknown"])
        self.assertEqual(issues[0].card_name, "Nonexistent Card")
        self.assertEqual(issues[0].quantity, 3)
        self.assertEqual(issues[0].section, "mainboard")

    def test_ambiguous_name_is_kept_and_reported(self):
        deck, issues = self.import_text("Deck\n2 Twin Peak\n")
        self.assertEqual(
            self.rows(deck.mainboard), [(None, 2, "Twin Peak", None, None)]
        )
        self.assertEqual(self.kinds(issues), ["ambiguous"])
        self.assertEqual(issues[0].quantity, 2)
        self.assertIn("Twin Peak // North Face", issues[0].message)
        self.assertIn("Twin Peak // South Face", issues[0].message)

    def test_more_copies_than_owned(self):
        deck, issues = self.import_text("Deck\n4 Shock\n")
        self.assertEqual(
            self.rows(deck.mainboard),
            [(self.ids["Shock"], 4, "Shock", None, None)],
        )
        self.assertEqual(self.kinds(issues), ["unowned"])
        self.assertEqual(issues[0].card_name, "Shock")
        self.assertEqual(issues[0].quantity, 4)
        self.assertEqual(issues[0].owned, 2)

    def test_copies_are_counted_over_all_sections(self):
        deck, issues = self.import_text("Deck\n2 Shock\n\nSideboard\n1 Shock\n")
        self.assertEqual(self.kinds(issues), ["unowned"])
        self.assertEqual(issues[0].quantity, 3)
        self.assertEqual(issues[0].owned, 2)

    def test_card_with_no_copies_owned(self):
        deck, issues = self.import_text("Sideboard\n1 Lost Relic\n")
        self.assertEqual(
            self.rows(deck.sideboard),
            [(self.ids["Lost Relic"], 1, "Lost Relic", None, None)],
        )
        self.assertEqual(self.kinds(issues), ["unowned"])
        self.assertEqual(issues[0].owned, 0)

    def test_basic_lands_have_no_copy_limit(self):
        deck, issues = self.import_text("Deck\n20 Forest\n")
        self.assertEqual(issues, [])
        self.assertEqual(
            self.rows(deck.mainboard),
            [(self.ids["Forest"], 20, "Forest", None, None)],
        )

    def test_unreadable_line_is_reported(self):
        deck, issues = self.import_text(
            "Deck\n4 Llanowar Elves\nthis is not a card\n"
        )
        self.assertEqual(len(deck.mainboard), 1)
        self.assertEqual(self.kinds(issues), ["unreadable"])
        self.assertIn("line 3", issues[0].message)

    def test_zero_quantity_is_reported(self):
        deck, issues = self.import_text("Deck\n0 Shock\n4 Llanowar Elves\n")
        self.assertEqual(
            self.rows(deck.mainboard),
            [(self.ids["Llanowar Elves"], 4, "Llanowar Elves", None, None)],
        )
        self.assertEqual(self.kinds(issues), ["quantity"])
        self.assertEqual(issues[0].card_name, "Shock")

    def test_file_without_cards_is_refused(self):
        with self.assertRaises(decks.DeckError):
            self.import_text("hello\nthis is not a deck\n")

    # ----------------------------------------------------------------------
    # Format and files
    # ----------------------------------------------------------------------

    def test_format_is_only_what_the_user_says(self):
        deck, _ = self.import_text("Deck\n2 Shock\n")
        self.assertIsNone(deck.format)
        deck, _ = self.import_text("Deck\n2 Shock\n", deck_format=" Standard ")
        self.assertEqual(deck.format, "Standard")

    def test_source_file_is_not_changed(self):
        path = self.write(
            "About\nName Example Deck\n\n"
            "Deck\n4 Llanowar Elves (DOM) 168\n3 Nonexistent Card\n\n"
            "Sideboard\n2 Shock\n"
        )

        def state():
            return (
                path.read_bytes(),
                path.stat().st_mtime_ns,
                sorted(os.listdir(self.decks)),
            )

        before = state()
        deck, _ = decks.import_deck(self.db, path)
        self.assertEqual(state(), before)
        self.assertEqual(deck.source, str(path))

    def test_missing_file(self):
        with self.assertRaises(decks.DeckError):
            decks.import_deck(self.db, self.decks / "missing.txt")

    def test_directory_restriction(self):
        inside = self.write("Deck\n2 Shock\n")
        outside = self.folder / "outside.txt"
        outside.write_text("Deck\n2 Shock\n", encoding="utf-8")
        notes = self.write("Deck\n2 Shock\n", name="notes.md")

        deck, issues = decks.import_deck(self.db, "deck.txt", directory=self.decks)
        self.assertEqual(issues, [])
        self.assertEqual(deck.source, str(inside))

        deck, _ = decks.import_deck(self.db, inside, directory=self.decks)
        self.assertEqual(deck.source, str(inside))

        for path in (outside, "../outside.txt", notes, "notes.md", self.decks):
            with self.subTest(path=str(path)):
                with self.assertRaises(decks.DeckError):
                    decks.import_deck(self.db, path, directory=self.decks)


if __name__ == "__main__":
    unittest.main()
