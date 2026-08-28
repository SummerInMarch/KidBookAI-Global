"""KidBookAI backend package.

The production entry points historically run from this directory and use
top-level imports such as ``from config import ...``.  Keep those imports
working when callers import modules through ``backend.*`` from the code root.
"""

import os
import sys


_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)
