"""Task completion metrics: what closed, and what the closing rests on.

FS-TASK-METRIC-03. The read half of the task vertical. Pure counting
over :class:`~omnigent.entities.task.TaskOutcome` rows supplied by the
store; nothing here opens a database or a socket.

``python -m omnigent.task_metrics`` is the CLI that pairs a store with
these functions, read-only.
"""

from omnigent.task_metrics.recovery import (
    RecoveryCandidate,
    build_recovery_queue,
    classify_recovery,
)
from omnigent.task_metrics.report import (
    UNRECORDED_PROVENANCE,
    TaskCompletionReport,
    build_report,
    render_text,
    to_dict,
)

__all__ = [
    "UNRECORDED_PROVENANCE",
    "RecoveryCandidate",
    "TaskCompletionReport",
    "build_recovery_queue",
    "build_report",
    "classify_recovery",
    "render_text",
    "to_dict",
]
