import sys as _sys

from speedforge_bridge import server as _impl
from speedforge_bridge.server import *  # noqa: F401, F403

_sys.modules[__name__] = _impl
