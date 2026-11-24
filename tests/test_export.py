"""Tests for exporting decks to MTG Arena deck files (bin/decks.py).

Run from the repository root:
  python -m unittest discover -s tests
"""

import dataclasses
import os
import sys
import tempfile
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent / "bin"
sys.path.insert(0, str(BIN))

import card_tools  # noqa: E402
import decks  # noqa: E402
import test_working_deck  # noqa: E402  (the sample card database)
import working_deck  # noqa: E402

# A deck with every section, written the way the export writes it. Owned in
# the sample cards: 4 Llanowar Elves, 2 Shock, 1 Forest (basic land), 1 each
# of the others; Mystery Card is not in the database.
FULL_DECK = (
    "About\n"
    "Name Example Deck\n"
    "\n"
    "Commander\n"
    "1 Atraxa, Praetors' Voice (ONE) 196\n"
    "\n"
    "Companion\n"
    "1 Lurrus of the Dream-Den\n"
    "\n"
    "Deck\n"
    "4 Llanowar Elves (DOM) 168\n"
    "1 Shock (M21) 159\n"
    "1 Fire /// Ice\n"
    "1 Delver of Secrets\n"
    "3 Mystery Card (XYZ) 7\n"
    "10 Forest\n"
    "\n"
    "Sideboard\n"
    "1 Lurrus of the Dream-Den\n"
    "1 Shock (DOM) 141\n"
)

# FULL_DECK after the changes of test_round_trip_of_an_edited_working_deck.
EDITED_DECK = (
    "About\n"
    "Name Example Deck\n"
    "\n"
    "Commander\n"
    "1 Atraxa, Praetors' Voice (ONE) 196\n"
    "\n"
    "Companion\n"
    "1 Lurrus of the Dream-Den\n"
    "\n"
    "Deck\n"
    "3 Llanowar Elves (DOM) 168\n"
    "1 Shock (M21) 159\n"
    "13 Forest\n"
    "\n"
    "Sideboard\n"
    "1 Lurrus of the Dream-Den\n"
    "1 Shock (DOM) 141\n"
    "1 Fire /// Ice\n"
    "1 Delver of Secrets\n"
    "1 Llanowar Elves (DOM) 168\n"
)


class ExportDeckTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

        database = self.folder / "knowledge.db"
        self.ids = test_working_deck.create_database(database)
        self.db = card_tools.open_database(database)
        self.addCleanup(self.db.close)

        self.imports = self.folder / "imports"
        self.imports.mkdir()
        self.source = self.imports / "deck.txt"
        # The export folder; it does not exist until a deck is exported.
        self.out = self.folder / "exports"

    # ----------------------------------------------------------------------

    def import_text(self, text):
        self.source.write_text(text, encoding="utf-8")
        deck, _ = decks.import_deck(self.db, self.source)
        return deck

    @staticmethod
    def read(path):
        return path.read_text(encoding="utf-8")

    @staticmethod
    def one_card_deck(**fields):
        return decks.Deck(mainboard=[decks.DeckCard(None, 1, "Shock")], **fields)

    # ----------------------------------------------------------------------
    # The text of an exported deck
    # ----------------------------------------------------------------------

    def test_basic_deck(self):
        # No name, no printing information and no other sections: only the
        # Deck section is written.
        text = "Deck\n4 Llanowar Elves\n2 Shock\n"
        deck = self.import_text(text)
        self.assertEqual(decks.serialize_deck(deck), text)

        path = decks.export_deck(deck, "basic", self.out)
        self.assertEqual(path, self.out / "basic.txt")
        self.assertEqual(self.read(path), text)

    def test_deck_with_name_and_sideboard(self):
        text = (
            "About\nName Example Deck\n\n"
            "Deck\n4 Llanowar Elves\n\n"
            "Sideboard\n2 Shock\n"
        )
        self.assertEqual(decks.serialize_deck(self.import_text(text)), text)

    def test_all_sections_and_printing_information(self):
        deck = self.import_text(FULL_DECK)
        self.assertEqual(decks.serialize_deck(deck), FULL_DECK)
        self.assertEqual(decks.serialize_deck(deck), decks.serialize_deck(deck))

    def test_sideboard_without_mainboard(self):
        deck = decks.Deck(sideboard=[decks.DeckCard(None, 2, "Shock")])
        self.assertEqual(decks.serialize_deck(deck), "Deck\n\nSideboard\n2 Shock\n")

    def test_formatting_of_the_imported_file_is_not_kept(self):
        self.source.write_bytes(
            b"\xef\xbb\xbfabout\r\n"
            b"  Name:  My   Deck \r\n"
            b"\r\n\r\n"
            b"SIDEBOARD\r\n"
            b"1 Forest\r\n"
            b"DECK:\r\n"
            b"\t2x  Llanowar   Elves  (dom)  168 \r\n"
            b"   2 Shock\r\n"
            b"2 llanowar elves (dom) 168\r\n"
        )
        deck, issues = decks.import_deck(self.db, self.source)
        self.assertEqual(issues, [])
        self.assertEqual(
            decks.serialize_deck(deck),
            "About\nName My Deck\n\n"
            "Deck\n4 Llanowar Elves (dom) 168\n2 Shock\n\n"
            "Sideboard\n1 Forest\n",
        )

    def test_deck_name_is_read_back_as_written(self):
        deck = self.one_card_deck(name=":: Aggro ::")
        text = decks.serialize_deck(deck)
        self.assertEqual(text, "About\nName :: Aggro ::\n\nDeck\n1 Shock\n")
        again, issues = decks.parse_deck(text)
        self.assertEqual(issues, [])
        self.assertEqual(again, deck)

    def test_arena_names(self):
        for name, type_line, expected in (
            ("Shock", "Instant", "Shock"),
            ("Fire // Ice", "Instant // Instant", "Fire /// Ice"),
            ("Wear // Tear", "Instant // Sorcery", "Wear /// Tear"),
            (
                "Meat Locker // Drowned Diner",
                "Enchantment — Room // Enchantment — Room",
                "Meat Locker /// Drowned Diner",
            ),
            (
                "Delver of Secrets // Insectile Aberration",
                "Creature — Human Wizard // Creature — Human Insect",
                "Delver of Secrets",
            ),
            (
                "Bonecrusher Giant // Stomp",
                "Creature — Giant // Instant — Adventure",
                "Bonecrusher Giant",
            ),
            (
                "Emeria's Call // Emeria, Shattered Skyclave",
                "Sorcery // Land",
                "Emeria's Call",
            ),
            ("Front // Back", None, "Front"),
        ):
            with self.subTest(name=name):
                self.assertEqual(decks.arena_name(name, type_line), expected)

    # ----------------------------------------------------------------------
    # Round trips
    # ----------------------------------------------------------------------

    def test_round_trip(self):
        self.source.write_text(FULL_DECK, encoding="utf-8")
        deck, issues = decks.import_deck(self.db, self.source)

        path = decks.export_deck(deck, directory=self.out)
        self.assertEqual(path, self.out / "Example Deck.txt")
        again, again_issues = decks.import_deck(self.db, path)

        self.assertEqual(again.source, str(path))
        self.assertEqual(dataclasses.replace(again, source=deck.source), deck)
        self.assertEqual(
            [issue.kind for issue in again_issues],
            [issue.kind for issue in issues],
        )
        self.assertEqual(
            again.commander[0].card_id, self.ids["Atraxa, Praetors' Voice"]
        )
        self.assertEqual(again.mainboard[2].card_id, self.ids["Fire // Ice"])
        self.assertIsNone(again.mainboard[4].card_id)

    def test_round_trip_of_an_edited_working_deck(self):
        self.source.write_text(FULL_DECK, encoding="utf-8")
        working = working_deck.import_working_deck(self.db, self.source)
        fire = self.ids["Fire // Ice"]
        delver = self.ids["Delver of Secrets // Insectile Aberration"]

        working.remove_card(fire, 1, "mainboard")
        working.add_card(fire, 1, "sideboard")
        working.move_card(delver, 1, "mainboard", "sideboard")
        working.replace_card("Mystery Card", self.ids["Forest"], 3, "mainboard")
        working.move_card(self.ids["Llanowar Elves"], 1, "mainboard", "sideboard")

        path = working.export_deck(directory=self.out)
        self.assertEqual(path, self.out / "Example Deck.txt")
        self.assertEqual(self.read(path), EDITED_DECK)

        again, issues = decks.import_deck(self.db, path)
        current = working.get_current_deck()
        self.assertEqual(issues, [])
        self.assertEqual(dataclasses.replace(again, source=current.source), current)
        self.assertEqual(self.read(self.source), FULL_DECK)

    # ----------------------------------------------------------------------
    # Files
    # ----------------------------------------------------------------------

    def test_existing_files_are_never_replaced(self):
        deck = self.import_text("Deck\n4 Llanowar Elves\n")
        self.out.mkdir()
        taken = self.out / "copy-2.txt"
        taken.write_text("not a deck\n", encoding="utf-8")

        first = decks.export_deck(deck, "copy.txt", self.out)
        deck.mainboard[0].quantity = 3
        second = decks.export_deck(deck, "copy.txt", self.out)
        third = decks.export_deck(deck, "copy", self.out)

        self.assertEqual(
            [first, second, third],
            [
                self.out / "copy.txt",
                self.out / "copy-3.txt",
                self.out / "copy-4.txt",
            ],
        )
        self.assertEqual(self.read(first), "Deck\n4 Llanowar Elves\n")
        self.assertEqual(self.read(taken), "not a deck\n")
        self.assertEqual(self.read(second), "Deck\n3 Llanowar Elves\n")
        self.assertEqual(second.read_bytes(), third.read_bytes())
        self.assertEqual(
            sorted(os.listdir(self.out)),
            ["copy-2.txt", "copy-3.txt", "copy-4.txt", "copy.txt"],
        )

    def test_source_file_is_not_changed(self):
        deck = self.import_text(FULL_DECK)

        def state():
            return self.source.read_bytes(), self.source.stat().st_mtime_ns

        before = state()
        # Asking for the source file itself gives a new file next to it.
        inside = decks.export_deck(deck, self.source.name, self.imports)
        given = decks.export_deck(deck, self.source)
        self.assertEqual(inside, self.imports / "deck-2.txt")
        self.assertEqual(given, self.imports / "deck-3.txt")
        self.assertEqual(state(), before)

    def test_file_names_and_folders(self):
        deck = self.one_card_deck()
        self.assertEqual(
            decks.export_deck(deck, "sub/My Deck v1.2", self.out),
            self.out / "sub" / "My Deck v1.2.txt",
        )
        self.assertEqual(
            decks.export_deck(deck, "notes.md", self.out), self.out / "notes.md.txt"
        )
        self.assertEqual(
            decks.export_deck(deck, "Loud.TXT", self.out), self.out / "Loud.TXT"
        )
        # Without a file name, the file is named after the deck.
        self.assertEqual(
            decks.export_deck(deck, directory=self.out), self.out / "deck.txt"
        )
        named = self.one_card_deck(name="Elves: v2/final")
        path = decks.export_deck(named, directory=self.out)
        self.assertEqual(path, self.out / "Elves_ v2_final.txt")
        self.assertEqual(
            self.read(path), "About\nName Elves: v2/final\n\nDeck\n1 Shock\n"
        )
        # Without a folder, the path is taken as the user gave it.
        elsewhere = self.folder / "elsewhere" / "mine.txt"
        self.assertEqual(decks.export_deck(deck, elsewhere), elsewhere)
        self.assertEqual(self.read(elsewhere), "Deck\n1 Shock\n")

    def test_export_folder_restriction(self):
        deck = self.one_card_deck()
        for name in (
            "../escape",
            "../escape.txt",
            "sub/../../escape",
            self.folder / "outside.txt",
            "",
            " ",
            "bad:name",
            "con",
            "NUL.txt",
            "two\nlines",
        ):
            with self.subTest(name=str(name)):
                with self.assertRaises(decks.DeckError):
                    decks.export_deck(deck, name, self.out)
        self.assertFalse(self.out.exists())
        self.assertFalse((self.folder / "escape.txt").exists())
        self.assertFalse((self.folder / "outside.txt").exists())

    def test_decks_that_cannot_be_written(self):
        card = decks.DeckCard
        for deck in (
            decks.Deck(),
            decks.Deck(name="No cards"),
            decks.Deck(mainboard=[card(None, 0, "Shock")]),
            decks.Deck(mainboard=[card(None, -1, "Shock")]),
            decks.Deck(mainboard=[card(None, "2", "Shock")]),
            decks.Deck(mainboard=[card(None, 1, "")]),
            decks.Deck(mainboard=[card(None, 1, "Two\nLines")]),
            decks.Deck(mainboard=[card(None, 1, "Shock (DOM)")]),
            decks.Deck(sideboard=[card(None, 1, "Shock", None, "141")]),
            decks.Deck(sideboard=[card(None, 1, "Shock", "D-M", "141")]),
            decks.Deck(sideboard=[card(None, 1, "Shock", "DOM", "14 1")]),
        ):
            with self.subTest(deck=deck):
                with self.assertRaises(decks.DeckError):
                    decks.serialize_deck(deck)
                with self.assertRaises(decks.DeckError):
                    decks.export_deck(deck, "bad", self.out)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
