"""Temporary stand-in: this module has moved to lib/deck_tools.py.

tests/test_deck_tools.py still looks for deck_tools in bin. Until it is
pointed at lib, importing this file loads lib/deck_tools.py in its place, so
there is only one copy of the code. Delete this file once nothing imports
deck_tools from bin any more.
"""

import importlib.util
import sys
from pathlib import Path

_MOVED_TO = Path(__file__).resolve().parent.parent / "lib" / "deck_tools.py"

# Load lib/deck_tools.py under this module's name and put it in this module's
# place: "import deck_tools" then gives the module from lib.
_spec = importlib.util.spec_from_file_location(__name__, _MOVED_TO)
_module = importlib.util.module_from_spec(_spec)
sys.modules[__name__] = _module
_spec.loader.exec_module(_module)
