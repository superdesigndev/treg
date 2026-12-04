"""treg SDK: call the tool catalog and your own tools, and let your customers connect their own
accounts through treg's apps, then call tools as one of them."""

from ._client import (
    DEFAULT_BASE_URL,
    AsyncTreg,
    CallResult,
    ConnectReturn,
    Treg,
    TregError,
    parse_connect_return,
)
from ._version import __version__

__all__ = [
    "DEFAULT_BASE_URL",
    "AsyncTreg",
    "CallResult",
    "ConnectReturn",
    "Treg",
    "TregError",
    "parse_connect_return",
    "__version__",
]
