import sys as _sys

from speedforge_core import extractors as _impl
from speedforge_core.extractors import *  # noqa: F401, F403

_sys.modules[__name__] = _impl
