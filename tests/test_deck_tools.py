"""Tests for the deck tools of the chat (lib/deck_tools.py, bin/chat).

The chat is driven by a scripted stand-in for the model; no AI is called.

Run from the repository root:
  python -m unittest discover -s tests
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"  # the programs; bin/chat is loaded from here
LIB = ROOT / "lib"  # the modules that are tested
sys.path.insert(0, str(LIB))

import card_tools  # noqa: E402
import deck_tools  # noqa: E402
import decks  # noqa: E402
import test_working_deck  # noqa: E402  (the sample card database)


def load_chat():
    """The bin/chat script as a module."""
    loader = importlib.machinery.SourceFileLoader("chat", str(BIN / "chat"))
    spec = importlib.util.spec_from_loader("chat", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


chat = load_chat()

# Owned in the sample cards: 4 Llanowar Elves, 2 Shock, 1 Forest (basic land),
# 1 Fire // Ice, 1 Delver of Secrets, 1 Lurrus, 1 Atraxa, no Lost Relic;
# Mystery Card is not in the database. The text is written the way the
# export writes a deck.
DECK = (
    "About\nName Test Deck\n\n"
    "Companion\n"
    "1 Lurrus of the Dream-Den\n\n"
    "Deck\n"
    "4 Llanowar Elves (DOM) 168\n"
    "3 Shock\n"
    "1 Fire /// Ice\n"
    "2 Mystery Card (XYZ) 7\n"
    "1 Lost Relic\n"
    "10 Forest\n\n"
    "Sideboard\n"
    "1 Lurrus of the Dream-Den\n"
    "1 Delver of Secrets\n"
)
# DECK after one Shock was removed from the mainboard.
DECK_WITH_2_SHOCKS = DECK.replace("3 Shock", "2 Shock")


def reply(text=None, calls=()):
    """A response of the model: a final text, or calls of (tool, arguments)."""
    tool_calls = [
        SimpleNamespace(
            id=f"call-{number}",
            function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
        )
        for number, (name, arguments) in enumerate(calls)
    ]
    message = SimpleNamespace(content=text, tool_calls=tool_calls or None)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message)],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )


class FakeModel:
    """Stands in for litellm: gives scripted replies and records requests."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []
        self.tools = None

    def completion(self, model, messages, tools):
        self.requests.append(json.loads(json.dumps(messages)))
        self.tools = tools
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def completion_cost(self, completion_response):
        raise ValueError("no price for this model")


class DeckToolsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

        database = self.folder / "knowledge.db"
        self.ids = test_working_deck.create_database(database)
        self.db = card_tools.open_database(database)
        self.addCleanup(self.db.close)

        self.elves = self.ids["Llanowar Elves"]
        self.shock = self.ids["Shock"]
        self.forest = self.ids["Forest"]
        self.fire = self.ids["Fire // Ice"]
        self.delver = self.ids["Delver of Secrets // Insectile Aberration"]
        self.lurrus = self.ids["Lurrus of the Dream-Den"]
        self.atraxa = self.ids["Atraxa, Praetors' Voice"]
        self.relic = self.ids["Lost Relic"]

        self.decks = self.folder / "decks"
        self.decks.mkdir()
        # The folders for saved copies and exported files; they do not exist
        # until a deck is saved or exported.
        self.saved = self.decks / "saved"
        self.exports = self.decks / "exports"
        self.source = self.write(DECK)
        self.session = deck_tools.DeckSession(self.db, self.decks)
        self.prompts = []

    # ----------------------------------------------------------------------

    def write(self, text, name="deck.txt", folder=None):
        path = (folder or self.decks) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    @staticmethod
    def read(path):
        return path.read_text(encoding="utf-8")

    def call(self, name, arguments=None):
        return self.session.call_tool(name, {} if arguments is None else arguments)

    def remove_a_shock(self):
        return self.call(
            "remove_card",
            {"card_id": self.shock, "quantity": 1, "section": "mainboard"},
        )

    def refused(self, name, arguments, text):
        """The call is refused with this text and leaves the deck as it was."""
        before = self.call("get_current_deck")
        revision = self.session.revision
        result = self.call(name, arguments)
        self.assertIn(text, result.get("error", ""))
        self.assertNotIn("done", result)
        self.assertNotIn("file", result)
        self.assertEqual(self.call("get_current_deck"), before)
        self.assertEqual(self.session.revision, revision)

    def source_state(self):
        return self.source.read_bytes(), self.source.stat().st_mtime_ns

    @staticmethod
    def kinds(result):
        return [issue["kind"] for issue in result["issues"]]

    @staticmethod
    def cards(result, section):
        return [(e["name"], e["quantity"]) for e in result["sections"][section]]

    def run_chat(self, model, lines):
        """Run the chat with these lines typed in. Returns (output, errors)."""
        typed = iter(lines)

        def fake_input(prompt=""):
            self.prompts.append(prompt)
            try:
                return next(typed)
            except StopIteration:
                raise EOFError from None

        out, err = io.StringIO(), io.StringIO()
        with mock.patch("builtins.input", fake_input), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            chat.chat(model, "test-model", self.session, "system prompt")
        return out.getvalue(), err.getvalue()

    # ----------------------------------------------------------------------
    # Importing and looking
    # ----------------------------------------------------------------------

    def test_tools_offered_to_the_model(self):
        names = [tool["function"]["name"] for tool in deck_tools.TOOL_SCHEMAS]
        self.assertEqual(
            names,
            [
                "search_cards", "search_relationships", "get_card_details",
                "get_collection",
                "import_deck", "get_current_deck", "get_deck_summary",
                "add_card", "remove_card", "move_card", "replace_card",
                "save_deck", "export_deck",
            ],
        )

    def test_import_deck(self):
        before = self.source_state()
        result = self.call("import_deck", {"file_path": "deck.txt"})

        self.assertNotIn("error", result)
        self.assertEqual(result["name"], "Test Deck")
        self.assertIsNone(result["format"])
        self.assertEqual(result["source_file"], str(self.source))
        self.assertEqual(result["sections"]["commander"], [])
        self.assertEqual(
            result["sections"]["mainboard"][0],
            {
                "card_id": self.elves,
                "name": "Llanowar Elves",
                "quantity": 4,
                "set_code": "DOM",
                "collector_number": "168",
                "type": "Creature — Elf Druid",
                "mana_cost": None,
                "owned": 4,
            },
        )
        self.assertEqual(
            result["sections"]["mainboard"][3],
            {
                "card_id": None,
                "name": "Mystery Card",
                "quantity": 2,
                "set_code": "XYZ",
                "collector_number": "7",
            },
        )
        self.assertEqual(
            self.cards(result, "sideboard"),
            [("Lurrus of the Dream-Den", 1), ("Delver of Secrets", 1)],
        )
        self.assertEqual(
            [
                (i["kind"], i["card_name"], i["quantity"], i.get("owned"))
                for i in result["issues"]
            ],
            [
                ("unknown", "Mystery Card", 2, None),
                ("unowned", "Shock", 3, 2),
                ("unowned", "Lost Relic", 1, 0),
            ],
        )
        self.assertEqual(self.source_state(), before)

    def test_import_deck_with_format(self):
        result = self.call(
            "import_deck", {"file_path": "deck.txt", "format": "Standard"}
        )
        self.assertEqual(result["format"], "Standard")
        self.assertEqual(self.call("get_deck_summary")["format"], "Standard")

    def test_get_current_deck(self):
        self.assertIn("no deck is loaded", self.call("get_current_deck")["error"])
        self.assertIn("no deck is loaded", self.call("get_deck_summary")["error"])

        imported = self.call("import_deck", {"file_path": "deck.txt"})
        self.assertEqual(self.call("get_current_deck"), imported)

    def test_get_deck_summary(self):
        self.call("import_deck", {"file_path": "deck.txt"})
        summary = self.call("get_deck_summary")
        self.assertEqual(summary["name"], "Test Deck")
        # The companion is also listed in the sideboard and counted once.
        self.assertEqual(summary["total_cards"], 23)
        self.assertEqual(
            summary["by_type"],
            {
                "Creature": 6, "Instant": 4, "Artifact": 1, "Land": 10,
                "unidentified": 2,
            },
        )
        self.assertEqual(
            summary["sections"],
            {
                "commander": {"cards": 0, "by_type": {}},
                "companion": {"cards": 1, "by_type": {"Creature": 1}},
                "mainboard": {
                    "cards": 21,
                    "by_type": {
                        "Creature": 4, "Instant": 4, "Artifact": 1, "Land": 10,
                        "unidentified": 2,
                    },
                },
                "sideboard": {"cards": 2, "by_type": {"Creature": 2}},
            },
        )

    def test_type_names(self):
        for type_line, expected in (
            ("Creature — Elf Druid", ["Creature"]),
            ("Artifact Creature — Golem", ["Creature", "Artifact"]),
            ("Instant // Instant", ["Instant"]),
            ("Sorcery // Land", ["Sorcery"]),
            ("Creature — Giant // Instant — Adventure", ["Creature"]),
            ("Basic Land — Forest", ["Land"]),
            (None, ["Other"]),
        ):
            with self.subTest(type_line=type_line):
                self.assertEqual(
                    deck_tools.type_names({"type": type_line}), expected
                )
        self.assertEqual(deck_tools.type_names(None), ["unidentified"])

    def test_lines_that_were_left_out_stay_reported(self):
        self.write("Deck\n2 Shock\nthis is not a card\n", "odd.txt")
        result = self.call("import_deck", {"file_path": "odd.txt"})
        self.assertEqual(self.kinds(result), ["unreadable"])
        self.assertEqual(self.kinds(self.call("get_current_deck")), ["unreadable"])

    def test_refused_imports(self):
        self.write("Deck\n2 Shock\n", "outside.txt", self.folder)
        self.write("Deck\n2 Shock\n", "notes.md")
        self.write("hello\n", "empty.txt")
        self.write("Deck\n2 Shock\n", "other.txt", self.decks / "sub")
        self.call("import_deck", {"file_path": "deck.txt"})
        loaded = self.call("get_current_deck")

        for path in (
            str(self.folder / "outside.txt"),
            "../outside.txt",
            "missing.txt",
            "notes.md",
            "empty.txt",
            "/etc/passwd",
        ):
            with self.subTest(path=path):
                result = self.call("import_deck", {"file_path": path})
                self.assertIn("error", result)
                self.assertEqual(
                    result["deck_files"],
                    ["deck.txt", "empty.txt", "sub/other.txt"],
                )
        for arguments in (
            {},
            {"file_path": ""},
            {"file_path": 7},
            {"file_path": "deck.txt", "format": 3},
            {"file_path": "deck.txt", "overwrite": True},
            "deck.txt",
        ):
            with self.subTest(arguments=arguments):
                self.assertIn(
                    "error", self.session.call_tool("import_deck", arguments)
                )
        self.assertIn("error", self.call("get_current_deck", {"section": "x"}))
        for name in ("delete_file", "write_file", "run_sql"):
            with self.subTest(tool=name):
                self.assertEqual(
                    self.call(name), {"error": f"unknown tool: {name}"}
                )

        # A refused import leaves the working deck as it was.
        self.assertEqual(self.call("get_current_deck"), loaded)

    def test_card_tools_still_work(self):
        result = self.call("get_card_details", {"name": "Shock"})
        self.assertEqual(result["cards"][0]["id"], self.shock)
        self.assertEqual(result["cards"][0]["owned"], 2)

    def test_user_can_import_from_anywhere(self):
        outside = self.write("Deck\n2 Shock\n", "outside.txt", self.folder)
        working = self.session.import_file(outside, restricted=False)
        self.assertEqual(working.get_current_deck().source, str(outside))

        self.write("Deck\n1 Forest\n", "only-in-the-deck-folder.txt")
        working = self.session.import_file(
            "only-in-the-deck-folder.txt", restricted=False
        )
        self.assertEqual(
            working.get_current_deck().source,
            str(self.decks / "only-in-the-deck-folder.txt"),
        )

    # ----------------------------------------------------------------------
    # Changing the deck
    # ----------------------------------------------------------------------

    def test_changes_need_a_deck(self):
        card = {"card_id": self.elves, "quantity": 1, "section": "mainboard"}
        for name, arguments in (
            ("add_card", card),
            ("remove_card", card),
            ("save_deck", {}),
            ("export_deck", {}),
        ):
            with self.subTest(tool=name):
                self.assertIn(
                    "no deck is loaded", self.call(name, arguments)["error"]
                )
        self.assertFalse(self.saved.exists())
        self.assertFalse(self.exports.exists())

    def test_add_card(self):
        self.call("import_deck", {"file_path": "deck.txt"})
        self.assertEqual(
            self.call(
                "add_card",
                {"card_id": self.atraxa, "quantity": 1, "section": "commander"},
            ),
            {
                "done": "added 1 x Atraxa, Praetors' Voice to the commander",
                "cards_per_section": {
                    "commander": 1, "companion": 1, "mainboard": 21,
                    "sideboard": 2,
                },
            },
        )
        # Basic lands have no limit; "2" and "deck" are understood.
        result = self.call(
            "add_card", {"card_id": self.forest, "quantity": "2", "section": "deck"}
        )
        self.assertEqual(result["done"], "added 2 x Forest to the mainboard")
        self.assertEqual(result["cards_per_section"]["mainboard"], 23)
        self.assertEqual(
            self.cards(self.call("get_current_deck"), "commander"),
            [("Atraxa, Praetors' Voice", 1)],
        )

        def card(card_id, quantity=1, section="sideboard", **more):
            return {
                "card_id": card_id, "quantity": quantity, "section": section,
                **more,
            }

        for arguments, text in (
            # All 4 Llanowar Elves owned are in the deck already.
            (card(self.elves), "you own only 4"),
            # The imported deck already uses more Shocks than are owned.
            (card(self.shock), "you own only 2"),
            (card(self.relic), "you own no copies"),
            (card(9999), "no card with id 9999"),
            (card(self.fire, section="graveyard"), "unknown deck section"),
            (card(self.forest, 0), "at least 1"),
            (card(self.forest, -2), "at least 1"),
            (card(self.forest, 1.5), "quantity must be a whole number"),
            (card(self.forest, True), "quantity must be a whole number"),
            (card("Shock"), "card_id must be a whole number"),
            ({"card_id": self.forest, "section": "mainboard"}, "missing argument"),
            (card(self.forest, force=True), "unknown argument"),
        ):
            with self.subTest(arguments=arguments):
                self.refused("add_card", arguments, text)

    def test_remove_move_and_replace_card(self):
        before = self.source_state()
        self.call("import_deck", {"file_path": "deck.txt"})

        result = self.call(
            "remove_card",
            {"card_id": self.shock, "quantity": 2, "section": "mainboard"},
        )
        self.assertEqual(result["done"], "removed 2 x Shock from the mainboard")
        self.assertEqual(result["cards_per_section"]["mainboard"], 19)

        result = self.call(
            "move_card",
            {
                "card_id": self.delver, "quantity": 1,
                "from_section": "sideboard", "to_section": "mainboard",
            },
        )
        self.assertEqual(
            result["done"],
            "moved 1 x Delver of Secrets // Insectile Aberration "
            "from the sideboard to the mainboard",
        )
        self.assertEqual(
            result["cards_per_section"],
            {"commander": 0, "companion": 1, "mainboard": 20, "sideboard": 1},
        )

        result = self.call(
            "replace_card",
            {
                "card_name": "Mystery Card", "replacement_card_id": self.atraxa,
                "quantity": 1, "section": "mainboard",
            },
        )
        self.assertEqual(
            result["done"],
            "replaced 1 x Mystery Card with Atraxa, Praetors' Voice "
            "in the mainboard",
        )
        result = self.call(
            "replace_card",
            {
                "card_id": self.relic, "replacement_card_id": self.shock,
                "quantity": 1, "section": "mainboard",
            },
        )
        self.assertEqual(
            result["done"], "replaced 1 x Lost Relic with Shock in the mainboard"
        )
        self.assertEqual(result["cards_per_section"]["mainboard"], 20)

        deck = self.call("get_current_deck")
        self.assertEqual(
            self.cards(deck, "mainboard"),
            [
                ("Llanowar Elves", 4), ("Shock", 2), ("Fire /// Ice", 1),
                ("Mystery Card", 1), ("Forest", 10), ("Delver of Secrets", 1),
                ("Atraxa, Praetors' Voice", 1),
            ],
        )
        self.assertEqual(
            self.cards(deck, "sideboard"), [("Lurrus of the Dream-Den", 1)]
        )
        # The Shocks and the Lost Relic are no longer beyond the copies owned.
        self.assertEqual(
            [(i["kind"], i["card_name"], i["quantity"]) for i in deck["issues"]],
            [("unknown", "Mystery Card", 1)],
        )
        summary = self.call("get_deck_summary")
        self.assertEqual(summary["sections"]["mainboard"]["cards"], 20)
        self.assertEqual(summary["sections"]["sideboard"]["cards"], 1)

        def move(card_id, source, destination):
            return {
                "card_id": card_id, "quantity": 1,
                "from_section": source, "to_section": destination,
            }

        def replace(card_id, replacement):
            return {
                "card_id": card_id, "replacement_card_id": replacement,
                "quantity": 1, "section": "mainboard",
            }

        main = {"quantity": 1, "section": "mainboard"}
        for name, arguments, text in (
            ("remove_card", {**main, "card_id": self.shock, "quantity": 5},
             "only 2 there"),
            ("remove_card", {**main, "card_id": self.relic}, "it is not there"),
            ("remove_card", main, "give the card_id"),
            # A name only refers to an entry that has no card id.
            ("remove_card", {**main, "card_name": "Shock"}, "use the card id"),
            # A companion in the mainboard as well would be a second copy.
            ("move_card", move(self.lurrus, "sideboard", "mainboard"),
             "you own only 1"),
            ("move_card", move(self.elves, "mainboard", "mainboard"),
             "already in the mainboard"),
            ("move_card", move(self.elves, "mainboard", "library"),
             "unknown deck section"),
            ("replace_card", replace(self.elves, self.relic), "you own no copies"),
            ("replace_card", replace(self.elves, self.elves), "the same card"),
            # The only Delver of Secrets owned is in the deck already.
            ("replace_card", replace(self.fire, self.delver), "you own only 1"),
            ("replace_card", replace(self.elves, 9999), "no card with id 9999"),
        ):
            with self.subTest(tool=name, arguments=arguments):
                self.refused(name, arguments, text)
        self.assertEqual(self.source_state(), before)

    def test_save_deck(self):
        before = self.source_state()
        self.call("import_deck", {"file_path": "deck.txt"})
        self.assertFalse(self.session.has_unsaved_changes())
        self.call(
            "add_card",
            {"card_id": self.atraxa, "quantity": 1, "section": "commander"},
        )
        self.assertTrue(self.session.has_unsaved_changes())

        result = self.call("save_deck")
        self.assertEqual(result["done"], "saved a working copy of the deck")
        self.assertEqual(result["file"], str(self.saved / "Test Deck.json"))
        self.assertIn("note", result)
        self.assertFalse(self.session.has_unsaved_changes())
        first = (self.saved / "Test Deck.json").read_bytes()
        data = json.loads(first.decode("utf-8"))
        self.assertEqual(data["name"], "Test Deck")
        self.assertEqual(data["commander"][0]["card_id"], self.atraxa)
        self.assertEqual(data["mainboard"][3]["card_name"], "Mystery Card")

        # A new file every time, always inside the folder for saved copies.
        self.assertEqual(
            self.call("save_deck", {"name": "../../escape"})["file"],
            str(self.saved / "escape.json"),
        )
        self.assertEqual(
            self.call("save_deck")["file"], str(self.saved / "Test Deck-2.json")
        )
        self.assertIn("name must be text", self.call("save_deck", {"name": 5})["error"])
        self.assertEqual(
            sorted(os.listdir(self.saved)),
            ["Test Deck-2.json", "Test Deck.json", "escape.json"],
        )
        self.assertEqual((self.saved / "Test Deck.json").read_bytes(), first)
        self.assertFalse((self.folder / "escape.json").exists())
        self.assertEqual(self.session.deck_files(), ["deck.txt"])
        self.assertEqual(self.source_state(), before)

    def test_import_does_not_discard_unsaved_changes(self):
        first = self.call("import_deck", {"file_path": "deck.txt"})
        self.remove_a_shock()
        changed = self.call("get_current_deck")

        result = self.call("import_deck", {"file_path": "deck.txt"})
        self.assertIn("discard_changes", result["error"])
        self.assertEqual(self.call("get_current_deck"), changed)

        result = self.call(
            "import_deck", {"file_path": "deck.txt", "discard_changes": True}
        )
        self.assertEqual(result, first)
        self.assertFalse(self.session.has_unsaved_changes())

        # After saving, nothing would be lost.
        self.remove_a_shock()
        self.call("save_deck")
        self.assertEqual(self.call("import_deck", {"file_path": "deck.txt"}), first)

        # Nor after exporting.
        self.remove_a_shock()
        self.assertIn("file", self.call("export_deck"))
        self.assertEqual(self.call("import_deck", {"file_path": "deck.txt"}), first)

    # ----------------------------------------------------------------------
    # Starting a new deck
    # ----------------------------------------------------------------------

    def test_new_deck(self):
        before = self.source_state()
        working = self.session.new_deck()
        self.assertIs(self.session.working, working)
        self.assertEqual(self.session.revision, 1)
        self.assertFalse(self.session.has_unsaved_changes())

        # The deck has no name, no source file and no cards.
        self.assertEqual(
            self.call("get_current_deck"),
            {
                "name": None,
                "format": None,
                "source_file": None,
                "sections": {
                    "commander": [], "companion": [], "mainboard": [],
                    "sideboard": [],
                },
                "issues": [],
            },
        )
        summary = self.call("get_deck_summary")
        self.assertIsNone(summary["name"])
        self.assertEqual(summary["total_cards"], 0)
        self.assertEqual(summary["by_type"], {})
        self.assertEqual(
            summary["sections"]["mainboard"], {"cards": 0, "by_type": {}}
        )

        # A deck without cards cannot be exported, and starting one created
        # no file.
        self.refused("export_deck", {}, "no cards to export")
        self.assertEqual(os.listdir(self.decks), ["deck.txt"])

        # Only the user can start a deck: the assistant has no tool for it.
        self.assertEqual(
            self.call("new_deck"), {"error": "unknown tool: new_deck"}
        )

        # Cards are added under the same rules as for an imported deck.
        self.assertEqual(
            self.call(
                "add_card",
                {"card_id": self.elves, "quantity": 4, "section": "mainboard"},
            ),
            {
                "done": "added 4 x Llanowar Elves to the mainboard",
                "cards_per_section": {
                    "commander": 0, "companion": 0, "mainboard": 4,
                    "sideboard": 0,
                },
            },
        )
        self.assertTrue(self.session.has_unsaved_changes())
        result = self.call(
            "add_card",
            {"card_id": self.forest, "quantity": 2, "section": "mainboard"},
        )
        self.assertEqual(result["done"], "added 2 x Forest to the mainboard")
        for arguments, text in (
            ({"card_id": self.elves, "quantity": 1, "section": "sideboard"},
             "you own only 4"),
            ({"card_id": self.relic, "quantity": 1, "section": "mainboard"},
             "you own no copies"),
        ):
            with self.subTest(arguments=arguments):
                self.refused("add_card", arguments, text)

        # The cards that were added are not discarded by an import.
        self.refused("import_deck", {"file_path": "deck.txt"}, "discard_changes")

        # A deck without a name is exported to a file called "deck".
        result = self.call("export_deck")
        self.assertEqual(result["file"], str(self.exports / "deck.txt"))
        self.assertEqual(result["issues"], [])
        self.assertEqual(
            self.read(self.exports / "deck.txt"),
            "Deck\n4 Llanowar Elves\n2 Forest\n",
        )
        self.assertFalse(self.session.has_unsaved_changes())
        self.assertEqual(self.source_state(), before)

    def test_new_deck_names(self):
        for name, expected in (
            (None, None),
            ("", None),
            ("   ", None),
            ("My Elves", "My Elves"),
            ("  My \t Elves\n", "My Elves"),
            ("x" * 195, "x" * 195),
        ):
            with self.subTest(name=name):
                working = self.session.new_deck(name)
                self.assertEqual(working.get_current_deck().name, expected)
                self.assertFalse(self.session.has_unsaved_changes())

        # A name that a deck file cannot hold is refused, and the working
        # deck stays as it was.
        revision = self.session.revision
        with self.assertRaises(decks.DeckError):
            self.session.new_deck("x" * 196)
        self.assertIs(self.session.working, working)
        self.assertEqual(self.session.revision, revision)

        # The longest name allowed is read back from an exported file.
        forest = {"card_id": self.forest, "quantity": 1, "section": "mainboard"}
        self.call("add_card", forest)
        result = self.call("export_deck")
        self.assertIn("file", result)
        again = self.call(
            "import_deck", {"file_path": f"exports/{result['file_name']}"}
        )
        self.assertEqual(again["name"], "x" * 195)

        # A named deck is exported under its name, which is in the file.
        self.session.new_deck("My Elves")
        self.call("add_card", forest)
        result = self.call("export_deck")
        self.assertEqual(result["file"], str(self.exports / "My Elves.txt"))
        self.assertEqual(
            self.read(self.exports / "My Elves.txt"),
            "About\nName My Elves\n\nDeck\n1 Forest\n",
        )
        again = self.call("import_deck", {"file_path": "exports/My Elves.txt"})
        self.assertEqual(again["name"], "My Elves")
        self.assertEqual(self.cards(again, "mainboard"), [("Forest", 1)])
        self.assertEqual(again["issues"], [])

    # ----------------------------------------------------------------------
    # Exporting the deck
    # ----------------------------------------------------------------------

    def test_export_deck(self):
        before = self.source_state()
        self.call("import_deck", {"file_path": "deck.txt"})
        path = self.exports / "Test Deck.txt"

        # Without a name, the file is named after the deck.
        result = self.call("export_deck")
        self.assertEqual(
            result,
            {
                "done": "exported the working deck to a new MTG Arena deck file",
                "file": str(path),
                "file_name": "Test Deck.txt",
                "folder": str(self.exports),
                "issues": self.call("get_current_deck")["issues"],
            },
        )
        self.assertEqual(self.kinds(result), ["unknown", "unowned", "unowned"])
        self.assertEqual(self.read(path), DECK)

        # The file is written from the working deck as it is now.
        self.remove_a_shock()
        self.assertTrue(self.session.has_unsaved_changes())
        result = self.call("export_deck", {"file_name": "My Green Deck"})
        named = self.exports / "My Green Deck.txt"
        self.assertEqual(result["file"], str(named))
        self.assertEqual(result["file_name"], "My Green Deck.txt")
        self.assertEqual(result["folder"], str(self.exports))
        self.assertEqual(self.kinds(result), ["unknown", "unowned"])
        self.assertEqual(self.read(named), DECK_WITH_2_SHOCKS)
        self.assertFalse(self.session.has_unsaved_changes())

        # Exporting changes neither the working deck nor any other file.
        self.assertEqual(self.session.revision, 2)
        self.assertEqual(self.read(path), DECK)
        self.assertEqual(self.source_state(), before)

    def test_export_deck_names_and_existing_files(self):
        before = self.source_state()
        self.write("Deck\n2 Shock\n", "plain.txt")
        self.call("import_deck", {"file_path": "deck.txt"})

        names = [
            self.call("export_deck", arguments)["file_name"]
            for arguments in (
                {},
                {},
                {"file_name": "Test Deck"},
                {"file_name": "Test Deck.txt"},
                {"file_name": "deck"},
                {"file_name": " "},
                {"file_name": "sub/Other Name"},
            )
        ]
        self.assertEqual(
            names,
            [
                "Test Deck.txt", "Test Deck-2.txt", "Test Deck-3.txt",
                "Test Deck-4.txt", "deck.txt", "Test Deck-5.txt",
                "Other Name.txt",
            ],
        )
        self.assertTrue((self.exports / "sub" / "Other Name.txt").is_file())

        # A later export leaves the earlier files as they were.
        self.remove_a_shock()
        result = self.call("export_deck")
        self.assertEqual(result["file_name"], "Test Deck-6.txt")
        self.assertEqual(self.read(self.exports / "Test Deck.txt"), DECK)
        self.assertEqual(self.read(self.exports / "Test Deck-5.txt"), DECK)
        self.assertEqual(
            self.read(self.exports / "Test Deck-6.txt"), DECK_WITH_2_SHOCKS
        )

        # A deck without a name gives a file called "deck".
        self.call("import_deck", {"file_path": "plain.txt"})
        result = self.call("export_deck")
        self.assertEqual(result["file_name"], "deck-2.txt")
        self.assertEqual(self.read(self.exports / "deck-2.txt"), "Deck\n2 Shock\n")
        self.assertEqual(self.read(self.exports / "deck.txt"), DECK)

        # Even when the export folder is the deck folder and the imported
        # file itself is asked for, a new file is created next to it.
        session = deck_tools.DeckSession(self.db, self.decks, self.decks)
        session.call_tool("import_deck", {"file_path": "deck.txt"})
        result = session.call_tool("export_deck", {"file_name": "deck.txt"})
        self.assertEqual(result["file"], str(self.decks / "deck-2.txt"))
        self.assertEqual(self.read(self.decks / "deck-2.txt"), DECK)
        self.assertEqual(self.source_state(), before)

    def test_exported_file_can_be_imported_again(self):
        before = self.source_state()
        self.call("import_deck", {"file_path": "deck.txt"})
        self.call(
            "replace_card",
            {
                "card_name": "Mystery Card", "replacement_card_id": self.atraxa,
                "quantity": 1, "section": "mainboard",
            },
        )
        self.call(
            "move_card",
            {
                "card_id": self.delver, "quantity": 1,
                "from_section": "sideboard", "to_section": "mainboard",
            },
        )
        exported = self.call("get_current_deck")
        result = self.call("export_deck")
        self.assertEqual(
            self.session.deck_files(), ["deck.txt", "exports/Test Deck.txt"]
        )

        again = self.call("import_deck", {"file_path": "exports/Test Deck.txt"})
        self.assertEqual(again["source_file"], result["file"])
        for key in ("name", "format", "sections", "issues"):
            with self.subTest(key=key):
                self.assertEqual(again[key], exported[key])
        self.assertEqual(
            self.cards(again, "mainboard"),
            [
                ("Llanowar Elves", 4), ("Shock", 3), ("Fire /// Ice", 1),
                ("Mystery Card", 1), ("Lost Relic", 1), ("Forest", 10),
                ("Atraxa, Praetors' Voice", 1), ("Delver of Secrets", 1),
            ],
        )
        self.assertEqual(self.source_state(), before)

    def test_refused_exports(self):
        self.write("Deck\n1 Forest\n", "tiny.txt")
        self.call("import_deck", {"file_path": "deck.txt"})

        outside = "is not inside the export folder"
        for arguments, text in (
            ({"file_name": "../escape"}, outside),
            ({"file_name": "sub/../../escape"}, outside),
            ({"file_name": str(self.folder / "outside.txt")}, outside),
            ({"file_name": "bad:name"}, "not a usable file name"),
            ({"file_name": 5}, "file_name must be text"),
            ({"file_name": "copy", "overwrite": True}, "unknown argument"),
        ):
            with self.subTest(arguments=arguments):
                self.refused("export_deck", arguments, text)

        # A deck without cards cannot be exported.
        self.call("import_deck", {"file_path": "tiny.txt"})
        self.call(
            "remove_card",
            {"card_id": self.forest, "quantity": 1, "section": "mainboard"},
        )
        self.refused("export_deck", {}, "no cards to export")
        self.assertTrue(self.session.has_unsaved_changes())

        # No file was created anywhere.
        self.assertFalse(self.exports.exists())
        self.assertFalse((self.decks / "escape.txt").exists())
        self.assertFalse((self.folder / "escape.txt").exists())
        self.assertFalse((self.folder / "outside.txt").exists())

    def test_export_file_cannot_be_created(self):
        # The export folder cannot be used, because a file has its name.
        blocked = self.write("not a folder\n", "blocked", self.folder)
        session = deck_tools.DeckSession(self.db, self.decks, blocked)
        session.call_tool("import_deck", {"file_path": "deck.txt"})
        session.call_tool(
            "remove_card",
            {"card_id": self.shock, "quantity": 1, "section": "mainboard"},
        )

        result = session.call_tool("export_deck", {})
        self.assertIn("cannot create the deck file", result["error"])
        self.assertNotIn("done", result)
        self.assertNotIn("file", result)
        # The changes still count as not exported.
        self.assertTrue(session.has_unsaved_changes())
        self.assertEqual(self.read(blocked), "not a folder\n")

    # ----------------------------------------------------------------------
    # The chat
    # ----------------------------------------------------------------------

    def test_model_imports_and_inspects_a_deck(self):
        before = self.source_state()
        model = FakeModel([
            reply(calls=[("import_deck", {"file_path": "deck.txt"})]),
            reply(calls=[("get_deck_summary", {}), ("get_current_deck", {})]),
            reply("The mainboard has 4 creatures."),
        ])
        messages = [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "Import deck.txt. How many creatures?"},
        ]
        usage = chat.new_usage()
        with contextlib.redirect_stderr(io.StringIO()):
            text = chat.answer(model, "test-model", messages, self.session, (usage,))

        self.assertEqual(text, "The mainboard has 4 creatures.")
        self.assertEqual(messages[-1], {"role": "assistant", "content": text})
        results = [
            json.loads(message["content"])
            for message in messages if message["role"] == "tool"
        ]
        self.assertEqual(results[0]["name"], "Test Deck")
        self.assertEqual(
            results[1]["sections"]["mainboard"]["by_type"]["Creature"], 4
        )
        self.assertEqual(results[1]["sections"]["sideboard"]["cards"], 2)
        self.assertEqual(results[2], results[0])
        self.assertEqual(model.tools, deck_tools.TOOL_SCHEMAS)
        self.assertEqual((usage["in"], usage["out"]), (30, 15))
        self.assertEqual(self.source_state(), before)

    def test_model_changes_and_saves_the_deck(self):
        before = self.source_state()
        model = FakeModel([
            reply(calls=[("import_deck", {"file_path": "deck.txt"})]),
            reply(calls=[
                ("remove_card",
                 {"card_id": self.shock, "quantity": 1, "section": "mainboard"}),
                ("add_card",
                 {"card_id": self.relic, "quantity": 1, "section": "sideboard"}),
                ("move_card",
                 {"card_id": self.delver, "quantity": 1,
                  "from_section": "sideboard", "to_section": "mainboard"}),
            ]),
            reply(calls=[("save_deck", {}), ("get_current_deck", {})]),
            reply("Two changes were made and one was refused."),
        ])
        messages = [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "Import deck.txt and tidy it up."},
        ]
        usage = chat.new_usage()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            text = chat.answer(model, "test-model", messages, self.session, (usage,))

        self.assertEqual(text, "Two changes were made and one was refused.")
        results = [
            json.loads(message["content"])
            for message in messages if message["role"] == "tool"
        ]
        saved = str(self.saved / "Test Deck.json")
        self.assertEqual(results[1]["done"], "removed 1 x Shock from the mainboard")
        self.assertIn("you own no copies", results[2]["error"])
        self.assertNotIn("done", results[2])
        self.assertEqual(
            results[3]["cards_per_section"],
            {"commander": 0, "companion": 1, "mainboard": 21, "sideboard": 1},
        )
        self.assertEqual(results[4]["file"], saved)
        self.assertEqual(
            self.cards(results[5], "sideboard"), [("Lurrus of the Dream-Den", 1)]
        )
        self.assertEqual(self.kinds(results[5]), ["unknown", "unowned"])

        # The application shows the user what was and was not done.
        shown = err.getvalue()
        self.assertIn("    done: removed 1 x Shock from the mainboard", shown)
        self.assertIn("    error: Lost Relic cannot be added", shown)
        self.assertIn(f"    file: {saved}", shown)

        self.assertEqual(self.session.revision, 3)
        self.assertFalse(self.session.has_unsaved_changes())
        self.assertEqual((usage["in"], usage["out"]), (40, 20))
        self.assertEqual(self.source_state(), before)

    def test_model_exports_the_deck(self):
        before = self.source_state()
        exported = self.exports / "My Green Deck.txt"
        model = FakeModel([
            reply(calls=[("import_deck", {"file_path": "deck.txt"})]),
            reply(calls=[(
                "remove_card",
                {"card_id": self.shock, "quantity": 1, "section": "mainboard"},
            )]),
            reply(calls=[
                ("export_deck", {"file_name": "My Green Deck"}),
                ("export_deck", {"file_name": "../escape"}),
            ]),
            reply(calls=[
                ("import_deck", {"file_path": "exports/My Green Deck.txt"}),
            ]),
            reply("The deck was exported."),
        ])
        messages = [
            {"role": "system", "content": "system prompt"},
            {
                "role": "user",
                "content": "Import deck.txt, remove a Shock and export it as "
                "My Green Deck.",
            },
        ]
        usage = chat.new_usage()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            text = chat.answer(model, "test-model", messages, self.session, (usage,))

        self.assertEqual(text, "The deck was exported.")
        results = [
            json.loads(message["content"])
            for message in messages if message["role"] == "tool"
        ]
        self.assertEqual(
            results[2]["done"],
            "exported the working deck to a new MTG Arena deck file",
        )
        self.assertEqual(results[2]["file"], str(exported))
        self.assertEqual(results[2]["file_name"], "My Green Deck.txt")
        self.assertEqual(results[2]["folder"], str(self.exports))
        self.assertEqual(self.kinds(results[2]), ["unknown", "unowned"])
        self.assertIn("is not inside the export folder", results[3]["error"])
        self.assertNotIn("file", results[3])

        # Python wrote the file, from the working deck.
        self.assertEqual(self.read(exported), DECK_WITH_2_SHOCKS)
        self.assertEqual(os.listdir(self.exports), ["My Green Deck.txt"])
        self.assertFalse((self.decks / "escape.txt").exists())

        # The exported file was imported again as the same deck.
        self.assertEqual(results[4]["source_file"], str(exported))
        self.assertEqual(results[4]["name"], "Test Deck")
        self.assertEqual(
            self.cards(results[4], "mainboard"),
            [
                ("Llanowar Elves", 4), ("Shock", 2), ("Fire /// Ice", 1),
                ("Mystery Card", 2), ("Lost Relic", 1), ("Forest", 10),
            ],
        )
        self.assertEqual(
            self.cards(results[4], "sideboard"),
            [("Lurrus of the Dream-Den", 1), ("Delver of Secrets", 1)],
        )
        self.assertEqual(self.kinds(results[4]), ["unknown", "unowned"])

        # The application shows the user what was and was not done.
        shown = err.getvalue()
        self.assertIn(
            "    done: exported the working deck to a new MTG Arena deck file",
            shown,
        )
        self.assertIn(f"    file: {exported}", shown)
        self.assertIn("    error: ../escape is not inside the export folder", shown)

        self.assertEqual((usage["in"], usage["out"]), (50, 25))
        self.assertEqual(self.source_state(), before)

    def test_chat_commands(self):
        outside = self.write(DECK, "outside.txt", self.folder)
        content = outside.read_bytes()
        model = FakeModel([
            reply(calls=[("get_current_deck", {})]),
            reply("You are missing 2 Mystery Card."),
            reply("The deck is still loaded."),
        ])
        out, err = self.run_chat(model, [
            "/deck",
            f"/import {outside}",
            "Which cards do I not own?",
            "/deck",
            "/reset",
            "And now?",
            "/quit",
        ])

        self.assertIn("no deck is loaded", err)
        self.assertIn(f"Imported {outside}", out)
        self.assertIn("Mainboard: 21 card(s)", out)
        self.assertIn("Needs attention:", out)
        self.assertIn("Mystery Card", out)
        self.assertIn("  4 Llanowar Elves (DOM) 168", out)
        self.assertIn("You are missing 2 Mystery Card.", out)
        self.assertIn("The working deck is kept.", out)
        self.assertIn("[get_current_deck {}]", err)

        first, _, after_reset = model.requests
        self.assertEqual(
            first[-1],
            {
                "role": "user",
                "content": f"{chat.IMPORT_NOTE}\n\nWhich cards do I not own?",
            },
        )
        self.assertEqual(
            after_reset,
            [
                {"role": "system", "content": "system prompt"},
                {"role": "user", "content": f"{chat.DECK_NOTE}\n\nAnd now?"},
            ],
        )
        self.assertEqual(outside.read_bytes(), content)

    def test_chat_with_changes(self):
        before = self.source_state()

        def remove(card_id):
            return reply(calls=[(
                "remove_card",
                {"card_id": card_id, "quantity": 1, "section": "mainboard"},
            )])

        model = FakeModel([
            remove(self.shock),
            RuntimeError("no connection"),
            reply("One Shock was removed."),
            remove(self.forest),
            reply("One Forest was removed."),
        ])
        out, err = self.run_chat(model, [
            f"/import {self.source}",
            "Remove a Shock.",
            "What happened?",
            f"/import {self.source}",
            "n",
            "/export",
            "/export My Copy",
            f"/import {self.source}",
            "Remove a Forest.",
            "/quit",
            "n",
            "/quit",
            "y",
        ])

        # The change made before the request failed is kept and reported.
        self.assertIn("    done: removed 1 x Shock from the mainboard", err)
        self.assertIn("the AI request failed: no connection", err)
        self.assertIn("the working deck was changed", err)
        self.assertEqual(
            model.requests[2],
            [
                {"role": "system", "content": "system prompt"},
                {
                    "role": "user",
                    "content": f"{chat.IMPORT_NOTE}\n\n{chat.CHANGED_NOTE}"
                    "\n\nWhat happened?",
                },
            ],
        )
        self.assertIn("One Shock was removed.", out)

        # Changes that were not exported are not replaced or left without
        # asking. After the exports nothing would be lost, so the import that
        # follows them does not ask.
        self.assertEqual(
            [prompt for prompt in self.prompts if "[y/N]" in prompt],
            [
                f"{chat.UNSAVED} Replace it anyway? [y/N] ",
                f"{chat.UNSAVED} Leave anyway? [y/N] ",
                f"{chat.UNSAVED} Leave anyway? [y/N] ",
            ],
        )
        self.assertIn("Import cancelled.", out)
        self.assertIn(f"Exported to {self.exports / 'Test Deck.txt'}", out)
        self.assertIn(f"Exported to {self.exports / 'My Copy.txt'}", out)
        self.assertEqual(
            sorted(os.listdir(self.exports)), ["My Copy.txt", "Test Deck.txt"]
        )
        for name in ("Test Deck.txt", "My Copy.txt"):
            with self.subTest(file=name):
                self.assertEqual(
                    self.read(self.exports / name), DECK_WITH_2_SHOCKS
                )

        # The second import replaced the deck; then one Forest was removed.
        self.assertEqual(
            model.requests[3][-1]["content"],
            f"{chat.IMPORT_NOTE}\n\nRemove a Forest.",
        )
        self.assertEqual(model.replies, [])
        self.assertEqual(
            self.cards(self.call("get_current_deck"), "mainboard"),
            [
                ("Llanowar Elves", 4), ("Shock", 3), ("Fire /// Ice", 1),
                ("Mystery Card", 2), ("Lost Relic", 1), ("Forest", 9),
            ],
        )
        self.assertEqual(self.source_state(), before)

    def test_chat_with_exports(self):
        before = self.source_state()
        model = FakeModel([
            reply(calls=[(
                "remove_card",
                {"card_id": self.shock, "quantity": 1, "section": "mainboard"},
            )]),
            reply(calls=[("export_deck", {})]),
            reply("One Shock was removed and the deck was exported."),
        ])
        out, err = self.run_chat(model, [
            "/export",
            f"/import {self.source}",
            "/export",
            "/export My Green Deck",
            "/export \"My Green Deck\"",
            "/export ../escape",
            "Remove a Shock and export the deck.",
            "/quit",
        ])

        # The /export command, without the model.
        self.assertIn("error: no deck is loaded", err)
        self.assertIn(f"Exported to {self.exports / 'Test Deck.txt'}", out)
        self.assertIn(f"Exported to {self.exports / 'My Green Deck.txt'}", out)
        self.assertIn(f"Exported to {self.exports / 'My Green Deck-2.txt'}", out)
        self.assertIn("is not inside the export folder", err)

        # The export asked of the model.
        self.assertEqual(
            model.requests[0][-1]["content"],
            f"{chat.IMPORT_NOTE}\n\nRemove a Shock and export the deck.",
        )
        self.assertIn("[export_deck {}]", err)
        self.assertIn(f"    file: {self.exports / 'Test Deck-2.txt'}", err)
        self.assertIn("One Shock was removed and the deck was exported.", out)
        self.assertEqual(model.replies, [])

        # Every export is a new file, and no other file was created.
        self.assertEqual(
            sorted(os.listdir(self.exports)),
            [
                "My Green Deck-2.txt", "My Green Deck.txt",
                "Test Deck-2.txt", "Test Deck.txt",
            ],
        )
        for name in ("Test Deck.txt", "My Green Deck.txt", "My Green Deck-2.txt"):
            with self.subTest(file=name):
                self.assertEqual(self.read(self.exports / name), DECK)
        self.assertEqual(
            self.read(self.exports / "Test Deck-2.txt"), DECK_WITH_2_SHOCKS
        )
        self.assertFalse((self.decks / "escape.txt").exists())

        # The changes were exported, so leaving does not ask about them.
        self.assertEqual(
            [prompt for prompt in self.prompts if "[y/N]" in prompt], []
        )
        self.assertEqual(self.source_state(), before)

    def test_chat_with_a_new_deck(self):
        before = self.source_state()
        model = FakeModel([
            reply(calls=[(
                "add_card",
                {"card_id": self.elves, "quantity": 4, "section": "mainboard"},
            )]),
            reply("Four Llanowar Elves were added."),
            reply("The deck has no cards."),
        ])
        out, err = self.run_chat(model, [
            "/new",
            "/deck",
            "/export",
            "Add 4 Llanowar Elves.",
            "/new Second Deck",
            "n",
            "/deck",
            "/new \"Second Deck\"",
            "y",
            "/deck",
            "What is in the deck?",
            "/quit",
        ])

        # The command is listed, and a new deck needs no name.
        self.assertIn("  /new [NAME]", out)
        self.assertIn("Started a new deck without cards: (unnamed deck)", out)
        self.assertIn("No cards.", out)
        self.assertIn("error: the deck has no cards to export", err)

        # The model is told about the new deck and can add cards to it.
        self.assertEqual(
            model.requests[0][-1],
            {
                "role": "user",
                "content": f"{chat.NEW_NOTE}\n\nAdd 4 Llanowar Elves.",
            },
        )
        self.assertIn("    done: added 4 x Llanowar Elves to the mainboard", err)
        self.assertIn("Four Llanowar Elves were added.", out)

        # A deck with changes that were not exported is not replaced without
        # asking; when the user says no, it is kept.
        self.assertEqual(
            [prompt for prompt in self.prompts if "[y/N]" in prompt],
            [f"{chat.UNSAVED} Replace it anyway? [y/N] "] * 2,
        )
        self.assertIn("New deck cancelled.", out)
        self.assertIn("Mainboard: 4 card(s)", out)
        self.assertIn("  4 Llanowar Elves", out)

        # The second deck has a name and replaced the first one. Leaving it
        # unchanged does not ask anything.
        self.assertIn("Started a new deck without cards: Second Deck", out)
        self.assertEqual(
            model.requests[2][-1]["content"],
            f"{chat.NEW_NOTE}\n\nWhat is in the deck?",
        )
        self.assertIn("The deck has no cards.", out)
        self.assertEqual(model.replies, [])
        deck = self.call("get_current_deck")
        self.assertEqual(deck["name"], "Second Deck")
        self.assertIsNone(deck["source_file"])
        self.assertEqual(
            deck["sections"],
            {"commander": [], "companion": [], "mainboard": [], "sideboard": []},
        )

        # No file was read, changed or created.
        self.assertFalse(self.exports.exists())
        self.assertEqual(os.listdir(self.decks), ["deck.txt"])
        self.assertEqual(self.source_state(), before)

    def test_failed_request_does_not_stop_the_chat(self):
        model = FakeModel([RuntimeError("no connection"), reply("Here it is.")])
        out, err = self.run_chat(model, [
            f"/import {self.source}",
            "Show me the deck.",
            "Show me the deck again.",
        ])

        self.assertIn("the AI request failed: no connection", err)
        self.assertIn("Here it is.", out)
        # The dropped question is gone; the note about the import is not.
        self.assertEqual(
            model.requests[1],
            [
                {"role": "system", "content": "system prompt"},
                {
                    "role": "user",
                    "content": f"{chat.IMPORT_NOTE}\n\nShow me the deck again.",
                },
            ],
        )


if __name__ == "__main__":
    unittest.main()
