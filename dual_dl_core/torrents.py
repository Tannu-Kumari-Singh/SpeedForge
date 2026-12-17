import sys as _sys

from speedforge_core import torrents as _impl
from speedforge_core.torrents import *  # noqa: F401, F403

_sys.modules[__name__] = _impl
