"""Facade for the notice lifecycle repair (expiry, withdrawal, cleanup ledger).

The implementation is split between :mod:`service.domain.lifecycle`
(classification and lineage heads) and :mod:`service.domain.cleanup`
(idempotent cleanup jobs and dispositions).  This module re-exports the
public operations under the ``notice_lifecycle`` vocabulary.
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
from .lifecycle import (
    REASON_SOURCE_WITHDRAWN,
    REASON_WINDOW_EXPIRED,
    build_lineage,
    classify_window,
    match_hint_head,
)

cleanup_notices = run_cleanup
cleanup_expired_notices = run_cleanup
cleanup_campus_public_notices = run_cleanup
reconcile_notice_lifecycle = run_cleanup
record_dispositions = run_cleanup
dispose_notice = cleanup_one
read_notice_lifecycle = read_cleanup
read_disposition = read_cleanup
list_notice_dispositions = list_dispositions

__all__ = [
    "configure", "run_cleanup", "cleanup_one", "read_cleanup", "read_dispositions",
    "list_dispositions", "list_jobs", "build_lineage", "classify_window",
    "match_hint_head", "cleanup_notices", "cleanup_expired_notices",
    "cleanup_campus_public_notices", "reconcile_notice_lifecycle",
    "record_dispositions", "dispose_notice", "read_notice_lifecycle",
    "read_disposition", "list_notice_dispositions",
    "STATUS_ACTIVE", "STATUS_SCHEDULED", "STATUS_EXPIRED", "STATUS_WITHDRAWN",
    "REASON_WINDOW_EXPIRED", "REASON_SOURCE_WITHDRAWN",
]
