import sys as _sys

from speedforge_bridge import native_host as _impl
from speedforge_bridge.native_host import *  # noqa: F401, F403

_sys.modules[__name__] = _impl
