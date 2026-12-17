import sys as _sys

from speedforge_desktop import tray as _impl
from speedforge_desktop.tray import *  # noqa: F401, F403

_sys.modules[__name__] = _impl
