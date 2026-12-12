# beck-duddy

An AI deck-building partner for your Magic: The Gathering Arena collection.
You chat with it in the terminal: it looks up the cards you own, finds cards
that work together, and imports, edits and exports MTG Arena deck files.

It is three programs, run in this order:

1. `bin/construct_knowledge` builds a card database (`knowledge.db`) from
   your collection and Scryfall's card data.
2. `bin/classify_cards` asks an AI model what each card does and stores the
   answers in that database.
3. `bin/chat` starts the chat.

## What you need

- **Python 3** (developed with Python 3.12).
- **A snapshot of your Arena collection**, made with
  [mtga-collection-reader](https://github.com/zetsumei8/mtga-collection-reader).
  The examples below call it `collection.db`.
- **Scryfall's "Oracle Cards" bulk data**, from the "Download" link on
  <https://scryfall.com/docs/api/bulk-data>. The download is a gzipped JSONL
  file (one card per line) with a date in its name, such as
  `oracle-cards-20261212100236.jsonl.gz`. It has to be decompressed before
  use. The examples below call the decompressed file `oracle-cards.jsonl`.

  macOS / Linux (use the name of the file you downloaded):

  ```
  gunzip -c oracle-cards-20261212100236.jsonl.gz > oracle-cards.jsonl
  ```

  Any system, with Python:

  ```
  python -m gzip -d oracle-cards-20261212100236.jsonl.gz
  ```

  The Python command creates `oracle-cards-20261212100236.jsonl` next to the
  download. Rename it to `oracle-cards.jsonl`, or use its name in the
  commands below.

- **An API key** for the AI model you want to use (see steps 2 and 3).

## Setup

Create a virtual environment and activate it.

macOS / Linux:

```
python3 -m venv .venv
source .venv/bin/activate
```

Windows, Command Prompt (these are the commands in `bin/setup_cmd.bat`):

```
python -m venv .venv
.venv\Scripts\activate.bat
```

Windows, PowerShell (these are the commands in `bin/setup_powershell.bat`):

```
python -m venv .venv
.venv\Scripts\Activate.ps1
```

Then install the dependencies (these are the commands in `bin/setup`):

```
python -m pip install --upgrade pip
pip install -r requirements.txt
```

## Running

The short version:

```
./bin/construct_knowledge collection.db oracle-cards.jsonl
./bin/classify_cards run --model=openai/gpt-oss-120b
./bin/chat --model=openai/gpt-oss-120b
```

On Windows, put `python` in front: `python bin/chat --model=...`.

All three programs use `knowledge.db` in the current folder unless told
otherwise, so run them from the same folder.

### 1. Build the card database

```
./bin/construct_knowledge collection.db oracle-cards.jsonl
```

This creates `knowledge.db`, or updates it when it already exists. It is
safe to run again after your collection changes: cards and copies are added,
and nothing is ever deleted.

To try things out with a small sample first:

```
./bin/construct_knowledge collection.db oracle-cards.jsonl --limit=200
```

Other options:

- `-o FILE` writes to a different database file.
- `--table`, `--name-column`, `--arena-id-column` and `--quantity-column`
  name the table and columns of the collection database when they are not
  detected automatically.

### 2. Classify the cards

`classify_cards` sends the cards to an AI model in batches and stores what
each card does as (action, object, detail) records. The chat uses these
records to find cards that work together. Without them the chat still
works, but can only search the card text.

The model is reached through an OpenAI-compatible endpoint, configured with
environment variables:

```
export OPENAI_API_KEY=your-key
export OPENAI_BASE_URL=https://your-provider.example/v1   # only when not using OpenAI
export CLASSIFY_MODEL=openai/gpt-oss-120b                 # or use --model
```

On Windows use `set NAME=value` (Command Prompt) or `$env:NAME = "value"`
(PowerShell).

Classify every card that is not classified yet:

```
./bin/classify_cards run --model=openai/gpt-oss-120b
```

The database is saved after every batch, so an interrupted run can simply be
started again. Some cards may fail (for example when the model's reply is
not usable). Retry those with:

```
./bin/classify_cards run --model=openai/gpt-oss-120b --retry-errors
```

Other commands:

| Command | What it does |
| --- | --- |
| `./bin/classify_cards status` | counts of classified, failed and pending cards |
| `./bin/classify_cards errors` | lists the cards that failed, and why |
| `./bin/classify_cards show` | shows stored classifications (`--card`, `--action`, `--object` to filter) |
| `./bin/classify_cards sample -n 40 --model=MODEL` | classifies a varied sample and shows the result |
| `./bin/classify_cards run --redo --model=MODEL` | classifies the already classified cards again |
| `./bin/classify_cards run --card "NAME" --model=MODEL` | classifies one card (again) |

The allowed actions and objects, the rules and the examples given to the
model are in `vocabulary.json`. After editing that file, use `run --redo`
to regenerate the classifications.

To use a database other than `knowledge.db`, put `-d FILE` before the
command: `./bin/classify_cards -d other.db status`.

### 3. Chat

```
./bin/chat --model=openai/gpt-oss-120b
```

The chat calls the model through [LiteLLM](https://docs.litellm.ai/), so:

- The model name is a LiteLLM name, which starts with the provider, for
  example `openrouter/<vendor>/<model>`. It can also be set in the
  `CHAT_MODEL` environment variable instead of `--model`.
- LiteLLM reads the provider's API key from the environment, for example
  `OPENROUTER_API_KEY` for `openrouter/...` models.
- The model must support tool calling.

Commands inside the chat:

| Command | What it does |
| --- | --- |
| `/import PATH` | imports an MTG Arena deck file as the working deck |
| `/deck` | shows the working deck |
| `/export [NAME]` | writes the working deck to a new MTG Arena deck file |
| `/reset` | forgets the conversation so far (the working deck is kept) |
| `/quit` | leaves |

Folders the chat uses:

- `decks/` is the only folder the assistant itself may read deck files
  (`.txt`) from. Change it with `--decks-dir`. The `/import` command can
  read a file from anywhere.
- `decks/exports/` is where exported deck files are created. Change it with
  `--export-dir`.
- `decks/saved/` is where saved working copies are created.

Deck files you import are only read, never changed. Exporting and saving
always create a new file and never replace an existing one.

Other options: `-d FILE` for a different database and `--vocabulary FILE`
for a different vocabulary file.

## Development

### Layout

| Path | Contents |
| --- | --- |
| `bin/` | the programs (`construct_knowledge`, `classify_cards`, `chat`) and the setup scripts |
| `lib/` | the modules the chat is built from; they do not depend on the terminal, so another front end can use them |
| `tests/` | the automated tests |
| `vocabulary.json` | the actions, objects, rules and examples for classifying cards |

The modules in `lib/`:

- `card_tools.py`: read-only lookups in the card database, and the card
  tools offered to the model.
- `decks.py`: reading and writing MTG Arena deck files.
- `working_deck.py`: the editable copy of an imported deck, and the
  ownership rules for changing it.
- `deck_tools.py`: the deck tools offered to the model, and the session
  that holds the working deck.

The system prompt and the conversation loop are in `bin/chat`.

### Running the tests

From the repository root:

```
python -m unittest discover -s tests
```

The tests need no AI model, no network and no real card database: the model
is replaced by a scripted stand-in, and everything is written to temporary
folders.

Add `-v` to see each test's name. To run one file, or one test:

```
python tests/test_deck_tools.py
python tests/test_deck_tools.py DeckToolsTest.test_export_deck
```

### Linting

No linter is configured in the repository. flake8 works; install it with
`pip install flake8` if you do not have it. The programs in `bin/` have no
`.py` extension, so they have to be named.

A quick check for syntax errors and undefined names:

```
python -m flake8 --select=E9,F63,F7,F82 --show-source lib tests bin/chat bin/classify_cards bin/construct_knowledge
```

For style warnings as well, leave out `--select`. The code is written to 88
columns:

```
python -m flake8 --max-line-length=88 lib tests bin/chat bin/classify_cards bin/construct_knowledge
```

### Trying changes on a small sample

- `./bin/construct_knowledge collection.db oracle-cards.jsonl --limit=200 -o sample.db`
  builds a small database without touching `knowledge.db`.
- `./bin/classify_cards -d sample.db sample -n 20 --model=MODEL` classifies
  a few cards and prints the result, which is the quickest way to judge a
  change to `vocabulary.json`.
- `./bin/chat -d sample.db --model=MODEL` chats against that database.
