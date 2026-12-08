"""Compatibility façade for notice disposition recording and read-back."""
from .cleanup import (
    configure,
    list_dispositions,
    read_cleanup,
    read_dispositions,
    cleanup_one,
    run_cleanup,
)

record_disposition = cleanup_one
record_notice_disposition = cleanup_one
record_notice_dispositions = run_cleanup
apply_dispositions = run_cleanup
save_dispositions = run_cleanup
get_disposition = read_cleanup
read_disposition = read_cleanup
query_dispositions = list_dispositions

__all__ = [
    "configure", "run_cleanup", "cleanup_one", "read_cleanup",
    "read_dispositions", "list_dispositions",
    "record_disposition", "record_notice_disposition",
    "record_notice_dispositions", "apply_dispositions", "save_dispositions",
    "get_disposition", "read_disposition", "query_dispositions",
]
