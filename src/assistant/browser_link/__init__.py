"""Elaria browser link: scoped designated-tab transport seam (#223).

Local prototype. The extension and host relay are runnable against
fake pages only; every real-Arena site fact (host pattern, selectors,
DOM identity/completion semantics, permissions) is UNVERIFIED until
the owner-supervised laptop pilot. See reports/RPT-Z-browser-link-
223-phase2-20261221.md.
"""

from .contract import (
    AckLost,
    BindOutcome,
    BrowserHost,
    DictStorage,
    HostError,
    PreDispatchRefused,
    ReadOutcome,
    SendOutcome,
    SendState,
    TabBinding,
    split_portions,
)
from .transport import ScopedTabTransport

__all__ = [
    "AckLost",
    "BindOutcome",
    "BrowserHost",
    "DictStorage",
    "HostError",
    "PreDispatchRefused",
    "ReadOutcome",
    "ScopedTabTransport",
    "SendOutcome",
    "SendState",
    "TabBinding",
    "split_portions",
]
