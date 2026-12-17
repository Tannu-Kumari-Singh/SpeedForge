import sys as _sys

from speedforge_core import streams as _impl
from speedforge_core.streams import *  # noqa: F401, F403

_sys.modules[__name__] = _impl
