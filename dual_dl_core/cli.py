import sys as _sys

from speedforge_cli import main as _impl
from speedforge_cli.main import *  # noqa: F401, F403

_sys.modules[__name__] = _impl
