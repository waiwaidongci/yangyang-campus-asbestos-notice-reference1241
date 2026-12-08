"""Compatibility façade for the campus notice cleanup ledger.

The canonical implementation lives in :mod:`service.domain.cleanup`; this
module exposes the same operations under the ``notice_cleanup`` vocabulary
used by lifecycle maintenance callers and tests.
"""
from .cleanup import (
    STATUS_ACTIVE,
    STATUS_EXPIRED,
    STATUS_SCHEDULED,
    STATUS_WITHDRAWN,
    configure,
    list_dispositions,
    list_jobs,
    read_cleanup,
    read_dispositions,
    cleanup_one,
    run_cleanup,
)
from . import cleanup as _cleanup

cleanup_notices = run_cleanup
cleanup_campus_public_notices = run_cleanup
cleanup_expired_notices = run_cleanup
reconcile_notices = run_cleanup
record_notice_dispositions = run_cleanup
process_cleanup = run_cleanup
cleanup = run_cleanup
dispose_notice = cleanup_one
cleanup_notice = cleanup_one
read_notice_disposition = read_cleanup
list_notice_dispositions = list_dispositions
list_cleanup_jobs = list_jobs

__all__ = [
    "configure", "run_cleanup", "cleanup_one", "read_cleanup",
    "read_dispositions", "list_dispositions", "list_jobs",
    "cleanup_notices", "cleanup_campus_public_notices",
    "cleanup_expired_notices", "reconcile_notices",
    "record_notice_dispositions", "process_cleanup", "cleanup",
    "dispose_notice", "cleanup_notice", "read_notice_disposition",
    "list_notice_dispositions", "list_cleanup_jobs",
    "STATUS_ACTIVE", "STATUS_SCHEDULED", "STATUS_EXPIRED", "STATUS_WITHDRAWN",
]

# Re-export every alias the canonical module defines.
for _name in dir(_cleanup):
    if _name.startswith("_"):
        continue
    globals().setdefault(_name, getattr(_cleanup, _name))
