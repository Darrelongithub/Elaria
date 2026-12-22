"""Elaria browser link: scoped designated-tab transport seam (#223).

Local prototype. The extension and host relay are runnable against
fake pages only; every real-Arena site fact (host pattern, selectors,
DOM identity/completion semantics, permissions) is UNVERIFIED until
the owner-supervised laptop pilot. See reports/RPT-Z-browser-link-
223-phase2-20261221.md and reports/RPT-Z-browser-pilot-readonly-
20261221.md (read-only survey + pilot gates).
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
    portion_plan,
    portion_size,
    split_portions,
)
from .pilot import PilotEvidence, authorize_long_send, next_authorized_step
from .survey import (
    SurveyError,
    assess_survey_report,
    compare_survey_reports,
    load_survey_report,
    scrub_survey_report,
)
from .transport import ScopedTabTransport

__all__ = [
    "AckLost",
    "BindOutcome",
    "BrowserHost",
    "DictStorage",
    "HostError",
    "PilotEvidence",
    "PreDispatchRefused",
    "ReadOutcome",
    "ScopedTabTransport",
    "SendOutcome",
    "SendState",
    "SurveyError",
    "TabBinding",
    "assess_survey_report",
    "authorize_long_send",
    "compare_survey_reports",
    "load_survey_report",
    "next_authorized_step",
    "portion_plan",
    "portion_size",
    "scrub_survey_report",
    "split_portions",
]
