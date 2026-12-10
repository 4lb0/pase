"""PASE test package.

Test modules import their fixtures with ``from helpers import ...`` so they work
under ``python3 -m unittest discover -s pase/tests``. Making the directory a
package lets ``python3 -m unittest pase.tests.test_llm`` work too: importing the
package puts this directory on ``sys.path`` before the test modules load.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
