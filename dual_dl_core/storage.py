import sys as _sys

from speedforge_core import storage as _impl
from speedforge_core.storage import *  # noqa: F401, F403

_sys.modules[__name__] = _impl
