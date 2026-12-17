import sys as _sys

from speedforge_core import resolver as _impl
from speedforge_core.resolver import *  # noqa: F401, F403

_sys.modules[__name__] = _impl
