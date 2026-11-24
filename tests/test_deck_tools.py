"""Tests for the read-only deck tools of the chat (bin/deck_tools.py, bin/chat).

The chat is driven by a scripted stand-in for the model; no AI is called.

Run from the repository root:
  python -m unittest discover -s tests
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BIN = Path(__file__).resolve().parent.parent / "bin"
sys.path.insert(0, str(BIN))

import card_tools  # noqa: E402
import deck_tools  # noqa: E402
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
# 1 Fire // Ice, 1 Delver of Secrets, 1 Lurrus, no Lost Relic; Mystery Card
# is not in the database.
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

        self.decks = self.folder / "decks"
        self.decks.mkdir()
        self.source = self.write(DECK)
        self.session = deck_tools.DeckSession(self.db, self.decks)

    # ----------------------------------------------------------------------

    def write(self, text, name="deck.txt", folder=None):
        path = (folder or self.decks) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def call(self, name, arguments=None):
        return self.session.call_tool(name, {} if arguments is None else arguments)

    def source_state(self):
        return self.source.read_bytes(), self.source.stat().st_mtime_ns

    @staticmethod
    def kinds(result):
        return [issue["kind"] for issue in result["issues"]]

    def run_chat(self, model, lines):
        """Run the chat with these lines typed in. Returns (output, errors)."""
        typed = iter(lines)

        def fake_input(prompt=""):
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
    # The tools
    # ----------------------------------------------------------------------

    def test_tools_offered_to_the_model(self):
        names = [tool["function"]["name"] for tool in deck_tools.TOOL_SCHEMAS]
        self.assertEqual(
            names,
            [
                "search_cards", "search_relationships", "get_card_details",
                "get_collection",
                "import_deck", "get_current_deck", "get_deck_summary",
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
                "card_id": self.ids["Llanowar Elves"],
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
            [(e["name"], e["quantity"]) for e in result["sections"]["sideboard"]],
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
        for name in ("add_card", "export_deck", "save_deck", "delete_file"):
            with self.subTest(tool=name):
                self.assertEqual(
                    self.call(name), {"error": f"unknown tool: {name}"}
                )

        # A refused import leaves the working deck as it was.
        self.assertEqual(self.call("get_current_deck"), loaded)

    def test_card_tools_still_work(self):
        result = self.call("get_card_details", {"name": "Shock"})
        self.assertEqual(result["cards"][0]["id"], self.ids["Shock"])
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
