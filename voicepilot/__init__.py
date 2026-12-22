"""Freefall: say its name and what you want, and Claude does it on your PC.

(The package and its folders keep the project's first name, Voice Pilot.)"""

import os as _os

# Before anything imports numpy: its maths library otherwise sets aside buffers for
# every processor thread (about 350 MB of memory on a 12-thread PC) that this app,
# which does no heavy arithmetic with it, never uses.
_os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

__version__ = "0.6.0"
APP_NAME = "Freefall"
