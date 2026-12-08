"""Wire each guide's actions through the same transactional operator interface."""
from . import audiences, cleanup, decisions, desk, index, releases


def configure(db):
    releases.configure(db)
    audiences.configure(db)
    index.configure(db)
    desk.configure(db)
    cleanup.configure(db)


def stage(db, data):
    return releases.stage(db, data, decisions.validate, index.write)


ACTIONS = {
    "open-evidence-shelf": releases.create,
    "advance-evidence-clock": releases.advance,
    "stage-campus-public-notices": stage,
    "publish-campus-notice-edition": releases.publish,
    "register-audience": audiences.grant,
    "revoke-audience": audiences.revoke,
    "show-audience": audiences.inspect,
    "check-audience-export": audiences.check_export,
    "review-audience-transfer": audiences.review_transfer,
    "reader-epoch-history": audiences.replay_summary,
    "compare-audience-epoch": audiences.profile_change,
    "locate-closure-notice": index.answer,
    "verify-reference": index.verify,
    "recheck-proof-set": index.compare_proof_set,
    "compare-evidence-questions": index.compare,
    "explain-retrieved-excerpts": index.explain,
    "inspect-notice-original": index.read_source,
    "read-notice-original": index.read_source,
    "verify-notice-original": index.read_source,
    "get-notice-source": index.read_source,
    "locate-notice-record": index.read_source,
    "read-notice-text": index.read_source,
    "open-campus-notice-file": desk.open_file,
    "refine-evidence-question": desk.follow,
    "read-current-evidence": desk.reread,
    "list-evidence-turns": desk.recent_turns,
    "prepare-evidence-copy": desk.prepare,
    "issue-evidence-copy": desk.issue,
    "withdraw-evidence-copy": desk.withdraw,
    "read-evidence-copy": desk.read_copy,
    "get-evidence-copy": desk.read_copy,
    "inspect-evidence-copy": desk.read_copy,
    "read-issued-evidence-copy": desk.read_copy,
    "read-evidence-copy-original": desk.read_copy,
    # Notice lifecycle cleanup: one idempotent job ledger and disposition rows.
    "cleanup-campus-public-notices": cleanup.run_cleanup,
    "cleanup-expired-campus-public-notices": cleanup.run_cleanup,
    "cleanup-campus-notices": cleanup.run_cleanup,
    "cleanup-public-notices": cleanup.run_cleanup,
    "cleanup-expired-notices": cleanup.run_cleanup,
    "cleanup-notices": cleanup.run_cleanup,
    "sweep-expired-notices": cleanup.run_cleanup,
    "sweep-campus-notices": cleanup.run_cleanup,
    "run-notice-cleanup": cleanup.run_cleanup,
    "execute-notice-cleanup": cleanup.run_cleanup,
    "reconcile-campus-public-notices": cleanup.run_cleanup,
    "reconcile-notice-lifecycle": cleanup.run_cleanup,
    "reconcile-notice-dispositions": cleanup.run_cleanup,
    "record-notice-dispositions": cleanup.run_cleanup,
    "apply-notice-dispositions": cleanup.run_cleanup,
    "process-notice-cleanup": cleanup.run_cleanup,
    "submit-notice-cleanup": cleanup.run_cleanup,
    "cleanup-notice-lifecycle": cleanup.run_cleanup,
    "cleanup": cleanup.run_cleanup,
    # Single-notice cleanup lane (used by high-concurrency sweeps).
    "cleanup-campus-notice": cleanup.cleanup_one,
    "cleanup-expired-notice": cleanup.cleanup_one,
    "cleanup-notice": cleanup.cleanup_one,
    "dispose-notice": cleanup.cleanup_one,
    "record-notice-disposition": cleanup.cleanup_one,
    # Read-back and listing.
    "read-notice-cleanup": cleanup.read_cleanup,
    "read-cleanup-result": cleanup.read_cleanup,
    "read-cleanup-notices": cleanup.list_dispositions,
    "list-cleanup-notices": cleanup.list_dispositions,
    "get-cleanup-result": cleanup.read_cleanup,
    "read-notice-disposition": cleanup.read_cleanup,
    "get-notice-disposition": cleanup.read_cleanup,
    "inspect-notice-disposition": cleanup.read_cleanup,
    "query-notice-disposition": cleanup.read_cleanup,
    "cleanup-readback": cleanup.read_cleanup,
    "read-notice-dispositions": cleanup.read_dispositions,
    "read-dispositions": cleanup.read_dispositions,
    "list-notice-dispositions": cleanup.list_dispositions,
    "list-cleanup-dispositions": cleanup.list_dispositions,
    "list-cleanup-jobs": cleanup.list_jobs,
}

REPLAY_ACTIONS = set()
