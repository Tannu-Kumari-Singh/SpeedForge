import sys as _sys

from speedforge_core import interfaces as _impl
from speedforge_core.interfaces import *  # noqa: F401, F403

_sys.modules[__name__] = _impl
