"""Temporary stand-in: this module has moved to lib/working_deck.py.

The tests still look for working_deck in bin. Until they are pointed at lib,
importing this file loads lib/working_deck.py in its place, so there is only
one copy of the code. Delete this file once nothing imports working_deck
from bin any more.
"""

import importlib.util
import sys
from pathlib import Path

_MOVED_TO = Path(__file__).resolve().parent.parent / "lib" / "working_deck.py"

# Load lib/working_deck.py under this module's name and put it in this
# module's place: "import working_deck" then gives the module from lib.
_spec = importlib.util.spec_from_file_location(__name__, _MOVED_TO)
_module = importlib.util.module_from_spec(_spec)
sys.modules[__name__] = _module
_spec.loader.exec_module(_module)
