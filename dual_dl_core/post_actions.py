import sys as _sys

from speedforge_core import post_actions as _impl
from speedforge_core.post_actions import *  # noqa: F401, F403

_sys.modules[__name__] = _impl
