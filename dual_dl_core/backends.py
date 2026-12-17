import sys as _sys

from speedforge_core import backends as _impl
from speedforge_core.backends import *  # noqa: F401, F403

_sys.modules[__name__] = _impl
