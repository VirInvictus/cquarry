"""Read-only inspection of interrupted write transactions (issue #303).

The write-side half (:meth:`WritableCalibreDB.recovery_status` and
:meth:`WritableCalibreDB.recover_interrupted`) owns classification and
convergence. This module is the read-side view: what a reader or a
frontend can see about unresolved ``.cquarry-journal/`` records without
opening a write handle and without changing anything. Every journal is
classified the same way the writer would classify it, so an inspection
answer is the recovery plan.

Nothing here blocks a read, writes anything, or deletes a record.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from cquarry._write_recovery import (
    RecoveryOp,
    RecoveryPendingError,
    RecoveryReport,
    classify_journal,
    scan_journals,
)

if TYPE_CHECKING:
    from cquarry.db import CalibreDB

# RecoveryOp / RecoveryPendingError / RecoveryReport ride since 3.6.0
# (#354): the report types a frontend renders, re-exported beside the
# inspection verb that produces their data.
__all__ = [
    "RecoveryOp",
    "RecoveryPendingError",
    "RecoveryReport",
    "interrupted_transactions",
]


def interrupted_transactions(db: CalibreDB) -> tuple[dict[str, Any], ...]:
    """One JSON-ready record per unresolved journal, oldest first.

    Each record carries the transaction id, its creation handle, its
    serialized operations, the verdict recovery would apply
    (``converged_before`` / ``converged_after`` / ``held``), and the
    reasons. An unreadable or corrupt journal is reported as ``held``
    with the load failure: it is never deleted or guessed around
    (#303). An empty result means no interrupted transactions were
    recorded.
    """
    out: list[dict[str, Any]] = []
    for path, loaded in scan_journals(db.db_path):
        if isinstance(loaded, str):
            out.append(
                {
                    # The filename is the id a human needs to acknowledge.
                    "tx_id": os.path.basename(path)[: -len(".json")],
                    "verdict": "held",
                    "reasons": [loaded],
                    "ops": [],
                }
            )
            continue
        report: RecoveryReport = classify_journal(loaded, db)
        out.append(report.to_dict())
    return tuple(out)
