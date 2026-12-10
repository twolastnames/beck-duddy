"""Temporary stand-in: this module has moved to lib/card_tools.py.

The tests still look for card_tools in bin. Until they are pointed at lib,
importing this file loads lib/card_tools.py in its place, so there is only
one copy of the code. Delete this file once nothing imports card_tools from
bin any more.
"""

import importlib.util
import sys
from pathlib import Path

_MOVED_TO = Path(__file__).resolve().parent.parent / "lib" / "card_tools.py"

# Load lib/card_tools.py under this module's name and put it in this module's
# place: "import card_tools" then gives the module from lib.
_spec = importlib.util.spec_from_file_location(__name__, _MOVED_TO)
_module = importlib.util.module_from_spec(_spec)
sys.modules[__name__] = _module
_spec.loader.exec_module(_module)
