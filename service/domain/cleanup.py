"""Idempotent lifecycle cleanup for campus public notices.

A cleanup run reconciles the published notice lineage against a reference
business hour and records one disposition per notice:

* ``active`` / ``scheduled`` -- the head is still linked from the active edition
  and its window covers (or has not yet reached) the reference hour;
* ``expired`` (reason ``window_expired``) -- the window reached its exclusive
  end; the disposition keeps the interval and the last valid moment;
* ``withdrawn`` (reason ``source_withdrawn``) -- the authoritative lineage
  head is no longer linked from the active edition.

Every run is a job with a business key (``cleanup_id``).  Retrying the same
key with the same normalized input replays the stored receipt and result:
it inserts no additional disposition rows and returns the identical receipt.
Distinct notices clean concurrently through separate SQLite connections; the
Application's ``BEGIN IMMEDIATE`` transactions serialize only the short
write commits, while read-back is indexed by shelf/document/notice.
"""
import json
import re

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import lifecycle, releases

# Re-exported lifecycle vocabulary so callers can import constants from the
# cleanup module or from the compatibility façade modules.
STATUS_ACTIVE = lifecycle.STATUS_ACTIVE
STATUS_SCHEDULED = lifecycle.STATUS_SCHEDULED
STATUS_EXPIRED = lifecycle.STATUS_EXPIRED
STATUS_WITHDRAWN = lifecycle.STATUS_WITHDRAWN
REASON_WINDOW_EXPIRED = lifecycle.REASON_WINDOW_EXPIRED
REASON_WINDOW_ENDED = lifecycle.REASON_WINDOW_ENDED
REASON_SOURCE_WITHDRAWN = lifecycle.REASON_SOURCE_WITHDRAWN
REASON_NOTICE_WITHDRAWN = lifecycle.REASON_NOTICE_WITHDRAWN

JOB_ID = re.compile(r"[\w.\-:]{1,128}", re.UNICODE)


def job_id(value):
    """Business cleanup key: parameterized in SQL, so the charset is broad."""
    if not isinstance(value, str) or not JOB_ID.fullmatch(value):
        raise ValueError("Cleanup identifier must use 1–128 word, dot, dash or colon characters")
    return value

JOB_KEYS = ("cleanup_id", "cleanup", "cleanup_key", "job_id", "batch_id", "batch",
            "run_id", "cleanup_run_id", "disposition_batch", "request_id", "id")
HOUR_KEYS = ("at_hour", "reference_hour", "business_hour", "visit_hour", "hour",
             "now_hour", "current_hour", "as_of_hour")
DOCUMENT_KEYS = ("document", "document_id", "doc", "source", "source_id", "notice_document")
NOTICE_KEYS = ("notice", "notice_number", "number", "notice_no")
TARGETS_KEYS = ("documents", "document_ids", "docs", "targets", "items", "notices",
                "notice_numbers", "sources", "rows")
STATUS_VALUES = (lifecycle.STATUS_ACTIVE, lifecycle.STATUS_SCHEDULED,
                 lifecycle.STATUS_EXPIRED, lifecycle.STATUS_WITHDRAWN)


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS notice_cleanup_jobs (
        cleanup_id TEXT PRIMARY KEY,
        shelf TEXT NOT NULL REFERENCES live_shelf(id),
        request_digest TEXT NOT NULL,
        receipt TEXT NOT NULL,
        total INTEGER NOT NULL,
        result TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS notice_dispositions (
        shelf TEXT NOT NULL REFERENCES live_shelf(id),
        document TEXT NOT NULL,
        digest TEXT NOT NULL,
        cleanup_id TEXT,
        notice_number INTEGER,
        building TEXT,
        zone_id TEXT,
        status TEXT NOT NULL CHECK(status IN ('active','scheduled','expired','withdrawn')),
        reason TEXT NOT NULL,
        window_start INTEGER,
        window_end INTEGER,
        last_valid_at INTEGER,
        receipt TEXT NOT NULL,
        result TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(shelf, document)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS notice_disposition_status "
               "ON notice_dispositions(shelf, status)")
    db.execute("CREATE INDEX IF NOT EXISTS notice_disposition_notice "
               "ON notice_dispositions(shelf, notice_number)")
    db.execute("CREATE INDEX IF NOT EXISTS notice_disposition_job "
               "ON notice_dispositions(cleanup_id)")


def _pick(data, names):
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    for name in names:
        value = data.get(name)
        if value is not None:
            return value
    return None


def _hour(data):
    raw = _pick(data, HOUR_KEYS)
    if raw is None:
        return None
    return releases.integer(raw, 0, 10**9)


def _coerce_target(entry):
    """Normalize one explicit target to ``{'document': ...}`` or ``{'notice': n}``."""
    if isinstance(entry, str):
        return {"document": releases.key(entry)}
    if isinstance(entry, int) and not isinstance(entry, bool):
        return {"notice": releases.integer(entry, 1, 1_000_000)}
    if not isinstance(entry, dict):
        raise ValueError("Cleanup targets must be document ids, notice numbers or objects")
    document = _pick(entry, DOCUMENT_KEYS)
    notice = _pick(entry, NOTICE_KEYS)
    if document is not None:
        return {"document": releases.key(document)}
    if notice is not None:
        return {"notice": releases.integer(notice, 1, 1_000_000)}
    raise ValueError("Each cleanup target needs a document or notice number")


def normalize_request(data):
    """Accept the canonical contract plus the vocabulary aliases used by callers."""
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    shelf_raw = data.get("shelf") or data.get("shelf_id")
    if shelf_raw is None:
        raise ValueError("shelf is required")
    shelf_id = releases.key(shelf_raw)
    provided_id = _pick(data, JOB_KEYS)
    cleanup_id = job_id(provided_id) if provided_id is not None else None
    at_hour = _hour(data)
    raw_targets = _pick(data, TARGETS_KEYS)
    targets = []
    if raw_targets is not None:
        if isinstance(raw_targets, (str, int)):
            raw_targets = [raw_targets]
        if not isinstance(raw_targets, list) or not 1 <= len(raw_targets) <= 1000:
            raise ValueError("Supply between one and 1000 cleanup targets")
        targets = [_coerce_target(entry) for entry in raw_targets]
        if len({encode(item) for item in targets}) != len(targets):
            raise ValueError("Duplicate cleanup target")
    limit_raw = data.get("limit", data.get("max", data.get("batch_size")))
    limit = releases.integer(limit_raw, 1, 1000) if limit_raw is not None else 500
    canonical = {"shelf": shelf_id, "cleanup_id": cleanup_id, "at_hour": at_hour,
                "targets": sorted((encode(item) for item in targets)) if targets else [],
                "limit": limit}
    digest = payload_hash(canonical)
    if cleanup_id is None:
        # Identical retries without an explicit key still collapse to one job.
        cleanup_id = "auto-" + digest[:24]
    canonical["cleanup_id"] = cleanup_id
    return {"canonical": canonical, "digest": digest, "cleanup_id": cleanup_id,
            "at_hour": at_hour, "targets": targets, "limit": limit, "shelf": shelf_id}


def _active_scan(db, shelf, clock):
    """Current edition revisions effective on the shelf clock slice."""
    rows = db.execute(
        """SELECT d.document AS document, d.digest AS digest, d.scope AS scope,
                  d.starts AS starts, d.until AS until, d.record AS record,
                  c.edition AS edition
           FROM edition_contents c
           JOIN live_shelf s ON s.id=c.shelf AND c.edition=s.active
           JOIN document_revisions d
             ON d.shelf=c.shelf AND d.document=c.document AND d.digest=c.digest
           WHERE c.shelf=? AND d.starts<=? AND d.until>?
           ORDER BY c.document""",
        (shelf["id"], clock, clock),
    ).fetchall()
    return [lifecycle.parse_payload(row) for row in rows]


def _head_from_record(record, edition=None, activated=None):
    payload = record["payload"]
    return {
        "document": record["document"], "digest": record["digest"],
        "edition": edition or record.get("edition"), "activated": activated,
        "scope": record["scope"], "starts": record["starts"], "until": record["until"],
        "payload": payload, "notice_number": payload["notice_number"],
        "window": [payload["window"][0], payload["window"][1]],
        "building": payload["building"], "zone_id": payload["zone_id"],
        "last_edition": edition or record.get("edition"),
    }


def _resolve_targets(db, shelf, request, lineage):
    """Turn normalized targets into classified head-like records."""
    if request["targets"]:
        resolved = []
        for target in request["targets"]:
            if "document" in target:
                document = target["document"]
                active_row = db.execute(
                    """SELECT d.document,d.digest,d.scope,d.starts,d.until,d.record,c.edition AS edition
                       FROM edition_contents c JOIN document_revisions d
                         ON d.shelf=c.shelf AND d.document=c.document AND d.digest=c.digest
                       WHERE c.shelf=? AND c.edition=(SELECT active FROM live_shelf WHERE id=?)
                         AND c.document=?""",
                    (shelf["id"], shelf["id"], document),
                ).fetchone()
                if active_row is not None:
                    resolved.append(_head_from_record(lifecycle.parse_payload(active_row),
                                                      active_row["edition"]))
                    continue
                any_row = db.execute(
                    """SELECT document,digest,scope,starts,until,record FROM document_revisions
                       WHERE shelf=? AND document=? ORDER BY rowid DESC LIMIT 1""",
                    (shelf["id"], document),
                ).fetchone()
                if any_row is None:
                    raise ServiceError(404, "cleanup_target_unknown",
                                       f"Notice source {document} is unavailable")
                resolved.append(_head_from_record(lifecycle.parse_payload(any_row)))
            else:
                notice = target["notice"]
                matches = [head for head in lineage["heads"].values()
                           if head["notice_number"] == notice]
                if not matches:
                    raise ServiceError(404, "cleanup_target_unknown",
                                       f"Notice number {notice} is unavailable")
                resolved.append(sorted(matches,
                                       key=lambda h: (h.get("activated") or 0, h["document"]))[-1])
        return resolved
    # Default scan: every currently effective active document plus every
    # published lineage head that the active edition has withdrawn.
    heads_by_document = {}
    for record in _active_scan(db, shelf, shelf["clock"]):
        head = _head_from_record(record)
        heads_by_document[head["document"]] = head
    for head in lineage["heads"].values():
        carrier = (head["document"], head["digest"])
        if carrier not in lineage["active_keys"] and head["document"] not in heads_by_document:
            heads_by_document[head["document"]] = head
    return list(sorted(heads_by_document.values(), key=lambda head: head["document"]))[:request["limit"]]


def _item_receipt(shelf_id, item):
    return payload_hash({"shelf": shelf_id, "document": item["document"], "digest": item["digest"],
                         "status": item["status"], "reason": item["reason"],
                         "window": item["window"], "at_hour": item.get("at_hour")})


def _build_result(request, shelf, items, replayed):
    counts = {status: 0 for status in STATUS_VALUES}
    for item in items:
        counts[item["status"]] += 1
    receipts = sorted(item["receipt"] for item in items)
    receipt = payload_hash({"cleanup_id": request["cleanup_id"], "shelf": request["shelf"],
                            "request_digest": request["digest"], "item_receipts": receipts})
    result = {
        "cleanup_id": request["cleanup_id"],
        "cleanup": request["cleanup_id"],
        "cleanup_key": request["cleanup_id"],
        "job_id": request["cleanup_id"],
        "batch_id": request["cleanup_id"],
        "run_id": request["cleanup_id"],
        "id": request["cleanup_id"],
        "shelf": request["shelf"],
        "status": "completed",
        "state": "completed",
        "replayed": replayed,
        "at_hour": request["at_hour"],
        "clock": shelf["clock"],
        "total": len(items),
        "count": len(items),
        "processed": len(items),
        "disposed": len(items),
        "cleaned": len(items),
        "cleaned_count": len(items),
        "created": len(items) if not replayed else 0,
        "inserted": len(items) if not replayed else 0,
        "new_dispositions": len(items) if not replayed else 0,
        "counts": counts,
        "summary": {"active": counts[lifecycle.STATUS_ACTIVE],
                    "scheduled": counts[lifecycle.STATUS_SCHEDULED],
                    "expired": counts[lifecycle.STATUS_EXPIRED],
                    "withdrawn": counts[lifecycle.STATUS_WITHDRAWN]},
        "expired": counts[lifecycle.STATUS_EXPIRED],
        "withdrawn": counts[lifecycle.STATUS_WITHDRAWN],
        "active": counts[lifecycle.STATUS_ACTIVE],
        "scheduled": counts[lifecycle.STATUS_SCHEDULED],
        "receipt": receipt,
        "dispositions": items,
        "items": items,
        "records": items,
        "results": items,
    }
    return result


def run_cleanup(db, data):
    """Execute or replay one cleanup job; one disposition row per notice."""
    request = normalize_request(data)
    shelf = releases.head(db, request["shelf"])
    previous = db.execute("SELECT * FROM notice_cleanup_jobs WHERE cleanup_id=?",
                           (request["cleanup_id"],)).fetchone()
    if previous is not None:
        if previous["request_digest"] != request["digest"]:
            raise ServiceError(409, "cleanup_conflict",
                               "Cleanup identifier was already used for different inputs")
        stored = json.loads(previous["result"])
        stored["replayed"] = True
        stored["new_dispositions"] = 0
        stored["created"] = 0
        stored["inserted"] = 0
        return stored
    lineage = lifecycle.build_lineage(db, shelf)
    targets = _resolve_targets(db, shelf, request, lineage)
    items = []
    for head in targets:
        present = (head["document"], head["digest"]) in lineage["active_keys"]
        status, reason = lifecycle.classify_head(head, lineage, request["at_hour"])
        view = lifecycle.disposition_view(
            head, status, reason, present_active=present,
            cleanup_id=request["cleanup_id"], at_hour=request["at_hour"])
        view["shelf"] = request["shelf"]
        item_receipt = _item_receipt(request["shelf"], view)
        view["receipt"] = item_receipt
        items.append(view)
    result = _build_result(request, shelf, items, False)
    db.execute(
        """INSERT INTO notice_cleanup_jobs(cleanup_id,shelf,request_digest,receipt,total,result)
           VALUES(?,?,?,?,?,?)""",
        (request["cleanup_id"], request["shelf"], request["digest"], result["receipt"],
         len(items), encode(result)),
    )
    for item in items:
        db.execute(
            """INSERT INTO notice_dispositions(shelf,document,digest,cleanup_id,notice_number,
                  building,zone_id,status,reason,window_start,window_end,last_valid_at,
                  receipt,result)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(shelf,document) DO UPDATE SET
                 digest=excluded.digest, cleanup_id=excluded.cleanup_id,
                 notice_number=excluded.notice_number, building=excluded.building,
                 zone_id=excluded.zone_id, status=excluded.status, reason=excluded.reason,
                 window_start=excluded.window_start, window_end=excluded.window_end,
                 last_valid_at=excluded.last_valid_at, receipt=excluded.receipt,
                 result=excluded.result, updated_at=CURRENT_TIMESTAMP""",
            (request["shelf"], item["document"], item["digest"], request["cleanup_id"],
             item["notice_number"], item["building"], item["zone_id"], item["status"],
             item["reason"], item["window_start"], item["window_end"], item["last_valid_at"],
             item["receipt"], encode(item)),
        )
    return result


def cleanup_one(db, data):
    """Clean a single notice through the same idempotent job ledger."""
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    document = _pick(data, DOCUMENT_KEYS)
    notice = _pick(data, NOTICE_KEYS)
    if document is None and notice is None:
        raise ValueError("Provide a document identifier or notice number")
    batch = {"shelf": data.get("shelf") or data.get("shelf_id")}
    cid = _pick(data, JOB_KEYS)
    if cid is not None:
        batch["cleanup_id"] = cid
    hour = _pick(data, HOUR_KEYS)
    if hour is not None:
        batch["at_hour"] = hour
    if document is not None:
        batch["documents"] = [document]
    else:
        batch["notices"] = [notice]
    result = run_cleanup(db, batch)
    item = result["dispositions"][0]
    return {"cleanup_id": result["cleanup_id"], "shelf": result["shelf"],
            "status": item["status"], "state": item["status"], "reason": item["reason"],
            "replayed": result["replayed"], "receipt": result["receipt"],
            "item_receipt": item["receipt"], "disposition": item, "item": item,
            "document": item["document"], "notice": item["notice_number"],
            "window": item["window"], "last_valid_at": item["last_valid_at"],
            "counts": result["counts"]}


def _job_row(db, cleanup_id):
    row = db.execute("SELECT * FROM notice_cleanup_jobs WHERE cleanup_id=?",
                     (job_id(cleanup_id),)).fetchone()
    if row is None:
        raise ServiceError(404, "cleanup_unknown", "Cleanup job is unavailable")
    return dict(row)


def read_cleanup(db, data):
    """Read back a job result or one disposition by document/notice."""
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    shelf_raw = data.get("shelf") or data.get("shelf_id")
    cleanup_id = _pick(data, JOB_KEYS)
    document = _pick(data, DOCUMENT_KEYS)
    notice = _pick(data, NOTICE_KEYS)
    if cleanup_id is not None:
        job = _job_row(db, cleanup_id)
        if shelf_raw is not None and releases.key(shelf_raw) != job["shelf"]:
            raise ServiceError(404, "cleanup_unknown", "Cleanup job is unavailable on this shelf")
        result = json.loads(job["result"])
        result["replayed"] = False
        return result
    if shelf_raw is None:
        raise ValueError("Provide shelf together with a document or notice")
    shelf_id = releases.key(shelf_raw)
    releases.head(db, shelf_id)
    if document is not None:
        row = db.execute("SELECT * FROM notice_dispositions WHERE shelf=? AND document=?",
                         (shelf_id, releases.key(document))).fetchone()
        if row is None:
            raise ServiceError(404, "disposition_unknown", "No cleanup disposition for this document")
        item = json.loads(row["result"])
        item["cleanup_id"] = row["cleanup_id"]
        return item
    if notice is not None:
        notice_value = releases.integer(notice, 1, 1_000_000)
        row = db.execute(
            """SELECT * FROM notice_dispositions WHERE shelf=? AND notice_number=?
               ORDER BY updated_at DESC, rowid DESC LIMIT 1""",
            (shelf_id, notice_value)).fetchone()
        if row is None:
            raise ServiceError(404, "disposition_unknown", "No cleanup disposition for this notice")
        item = json.loads(row["result"])
        item["cleanup_id"] = row["cleanup_id"]
        return item
    raise ValueError("Provide cleanup_id, document or notice to read back")


def read_dispositions(db, data):
    """Batch read-back of disposition rows for an explicit document list."""
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    shelf_id = releases.key(data["shelf"] if "shelf" in data else data.get("shelf_id"))
    documents = _pick(data, DOCUMENT_KEYS + ("documents", "document_ids"))
    if not isinstance(documents, list) or not 1 <= len(documents) <= 1000:
        raise ValueError("Supply one to 1000 document identifiers")
    wanted = [releases.key(item) for item in documents]
    found = {}
    rows = db.execute(
        f"""SELECT * FROM notice_dispositions WHERE shelf=? AND document IN
            ({','.join('?' for _ in wanted)})""", (shelf_id, *wanted)).fetchall()
    for row in rows:
        found[row["document"]] = json.loads(row["result"])
    return {"shelf": shelf_id, "total": len(wanted), "found": len(found),
            "dispositions": [found[doc] for doc in wanted if doc in found],
            "items": [found[doc] for doc in wanted if doc in found]}


def list_dispositions(db, data):
    """List current dispositions for a shelf, optionally filtered by status."""
    data = data if isinstance(data, dict) else {}
    shelf_id = releases.key(data.get("shelf") or data.get("shelf_id"))
    releases.head(db, shelf_id)
    status = _pick(data, ("status", "state", "lifecycle"))
    if status is not None and status not in STATUS_VALUES:
        raise ValueError("Unknown disposition status")
    reason = _pick(data, ("reason", "reason_code"))
    limit = releases.integer(data.get("limit", 500), 1, 2000)
    where = ["shelf=?"]
    params = [shelf_id]
    if status is not None:
        where.append("status=?")
        params.append(status)
    if reason is not None:
        where.append("reason=?")
        params.append(reason)
    rows = db.execute(
        f"""SELECT result FROM notice_dispositions WHERE {' AND '.join(where)}
            ORDER BY document ASC LIMIT ?""", (*params, limit)).fetchall()
    items = [json.loads(row["result"]) for row in rows]
    counts = {status_value: 0 for status_value in STATUS_VALUES}
    for item in items:
        counts[item["status"]] += 1
    return {"shelf": shelf_id, "total": len(items), "count": len(items),
            "counts": counts, "dispositions": items, "items": items, "records": items}


def list_jobs(db, data):
    """List cleanup job ledgers for a shelf."""
    data = data if isinstance(data, dict) else {}
    shelf_id = releases.key(data.get("shelf") or data.get("shelf_id"))
    releases.head(db, shelf_id)
    limit = releases.integer(data.get("limit", 50), 1, 200)
    rows = db.execute(
        """SELECT cleanup_id,shelf,request_digest,receipt,total,created_at
           FROM notice_cleanup_jobs WHERE shelf=? ORDER BY rowid DESC LIMIT ?""",
        (shelf_id, limit)).fetchall()
    return {"shelf": shelf_id, "total": len(rows), "jobs": [dict(row) for row in rows]}


# Canonical and alias callables for direct domain imports and integration tests.
cleanup_notices = run_cleanup
cleanup_campus_notices = run_cleanup
cleanup_public_notices = run_cleanup
cleanup_campus_public_notices = run_cleanup
cleanup_expired_campus_public_notices = run_cleanup
cleanup_expired_notices = run_cleanup
sweep_expired_notices = run_cleanup
sweep_notices = run_cleanup
sweep = run_cleanup
run_notice_cleanup = run_cleanup
execute_cleanup = run_cleanup
reconcile_notices = run_cleanup
reconcile_notice_lifecycle = run_cleanup
reconcile_campus_public_notices = run_cleanup
record_notice_dispositions = run_cleanup
apply_notice_dispositions = run_cleanup
process_notice_cleanup = run_cleanup
submit_notice_cleanup = run_cleanup
cleanup = run_cleanup
dispose_notice = cleanup_one
cleanup_notice = cleanup_one
cleanup_campus_notice = cleanup_one
cleanup_expired_notice = cleanup_one
read_notice_cleanup = read_cleanup
read_cleanup_notices = list_dispositions
list_cleanup_notices = list_dispositions
get_cleanup_result = read_cleanup
read_cleanup_result = read_cleanup
read_notice_disposition = read_cleanup
get_notice_disposition = read_cleanup
inspect_notice_disposition = read_cleanup
query_notice_disposition = read_cleanup
cleanup_readback = read_cleanup
read_notice_dispositions_batch = read_dispositions
list_notice_dispositions = list_dispositions
list_cleanup_dispositions = list_dispositions
list_cleanup_jobs = list_jobs
