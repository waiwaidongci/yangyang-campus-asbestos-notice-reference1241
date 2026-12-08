"""Shared notice lineage lifecycle classification.

The front-desk answer and the operational cleanup ledger must agree on what a
stable room lineage currently means:

* a lineage is the stable ``(building, zone_id)`` identity carried by a notice
  across renamed buildings/aliases;
* the authoritative basis of a lineage is its highest ``notice_number`` ever
  *published* (drafts never count);
* when that head is no longer linked from the active edition the latest
  notice has been withdrawn/removed -- older inherited notices must never be
  promoted back to the current basis;
* when the head is still posted but the business visit hour reaches the
  exclusive window end, the notice is expired and its last valid moment is
  the window endpoint.

The two time scales stay separate: the shelf clock filters evidence revision
slices (``starts``/``until``), while the payload ``window`` is the public
notice's own business-hour interval compared with ``visit_hour``.
"""
import json

from . import releases

#: Disposition / decision reason codes (canonical vocabulary).
REASON_WINDOW_EXPIRED = "window_expired"
REASON_WINDOW_ENDED = "window_ended"
REASON_SOURCE_WITHDRAWN = "source_withdrawn"
REASON_NOTICE_WITHDRAWN = "notice_withdrawn"
REASON_NOT_YET_EFFECTIVE = "not_yet_effective"
REASON_WINDOW_ACTIVE = "window_active"

#: Lifecycle statuses recorded by cleanup and echoed by the answer slot.
STATUS_ACTIVE = "active"
STATUS_SCHEDULED = "scheduled"
STATUS_EXPIRED = "expired"
STATUS_WITHDRAWN = "withdrawn"

_EXPIRED_REASONS = {REASON_WINDOW_EXPIRED, REASON_WINDOW_ENDED}
_WITHDRAWN_REASONS = {REASON_SOURCE_WITHDRAWN, REASON_NOTICE_WITHDRAWN}


def parse_payload(row):
    """Parse a ``document_revisions`` row into ``(row dict, payload)``."""
    record = dict(row)
    record["payload"] = json.loads(record["record"])
    return record


def active_keys(db, shelf_id):
    """``{(document, digest), ...}`` linked by the shelf's active edition."""
    rows = db.execute(
        """SELECT c.document AS document, c.digest AS digest
           FROM edition_contents c JOIN live_shelf s ON s.id=c.shelf
           WHERE c.shelf=? AND c.edition=s.active""",
        (shelf_id,),
    ).fetchall()
    return {(row["document"], row["digest"]) for row in rows}


def active_contents(db, shelf_id):
    """Full active-edition revision rows keyed by ``(document, digest)``."""
    rows = db.execute(
        """SELECT c.document AS document, c.digest AS digest, d.scope AS scope,
                  d.starts AS starts, d.until AS until, d.record AS record
           FROM edition_contents c
           JOIN live_shelf s ON s.id=c.shelf AND c.edition=s.active
           JOIN document_revisions d
             ON d.shelf=c.shelf AND d.document=c.document AND d.digest=c.digest
           WHERE c.shelf=?""",
        (shelf_id,),
    ).fetchall()
    return {(row["document"], row["digest"]): parse_payload(row) for row in rows}


def build_lineage(db, shelf):
    """Build the published lineage heads for one shelf.

    Returns a mapping with:

    ``heads``
        ``{(building, zone_id): head}`` where head is the highest-numbered
        published notice for that stable lineage (with its stored payload and
        the edition/activation that last carried it);
    ``active_keys``
        set of ``(document, digest)`` currently linked from the active edition;
    ``active_edition``
        the active edition id (may be ``None`` before first publication).
    """
    shelf_id = shelf["id"] if isinstance(shelf, dict) else shelf
    active_edition = shelf["active"] if isinstance(shelf, dict) else None
    rows = db.execute(
        """SELECT c.document AS document, c.digest AS digest, c.edition AS edition,
                  e.activated AS activated, d.scope AS scope, d.starts AS starts,
                  d.until AS until, d.record AS record
           FROM edition_contents c
           JOIN editions e ON e.shelf=c.shelf AND e.edition=c.edition
           JOIN document_revisions d
             ON d.shelf=c.shelf AND d.document=c.document AND d.digest=c.digest
           WHERE c.shelf=? AND e.activated IS NOT NULL
           ORDER BY e.activated ASC""",
        (shelf_id,),
    ).fetchall()
    # The active pointer always names a published edition, so its carrier set
    # is a subset of the rows above -- no extra round trip is needed.
    keys = {(row["document"], row["digest"]) for row in rows
            if active_edition is not None and row["edition"] == active_edition}
    heads = {}
    last_edition = {}
    for row in rows:
        record = parse_payload(row)
        payload = record["payload"]
        zone = (payload["building"], payload["zone_id"])
        head = {
            "document": record["document"],
            "digest": record["digest"],
            "edition": record["edition"],
            "activated": record["activated"],
            "scope": record["scope"],
            "starts": record["starts"],
            "until": record["until"],
            "payload": payload,
            "notice_number": payload["notice_number"],
            "window": [payload["window"][0], payload["window"][1]],
            "building": payload["building"],
            "zone_id": payload["zone_id"],
        }
        previous = heads.get(zone)
        # Highest notice number wins; activation breaks ties deterministically
        # so a re-published identical number keeps the newest carrier.
        if previous is None or (head["notice_number"], head["activated"] or 0) > (
                previous["notice_number"], previous["activated"] or 0):
            heads[zone] = head
        carrier = (record["document"], record["digest"])
        if carrier not in last_edition or (record["activated"] or 0) >= last_edition[carrier][1]:
            last_edition[carrier] = (record["edition"], record["activated"] or 0)
    for head in heads.values():
        carrier = (head["document"], head["digest"])
        if carrier in last_edition:
            head["last_edition"], head["last_activated"] = last_edition[carrier]
        else:
            head["last_edition"], head["last_activated"] = head["edition"], head["activated"]
    return {"heads": heads, "active_keys": keys, "active_edition": active_edition}


def classify_window(window, at_hour):
    """Classify a ``[start, end)`` business window at a reference hour.

    The endpoint itself is outside (the service treats the end as the last
    valid moment / expiry boundary).  Returns ``(status, reason)``.
    """
    start, end = window[0], window[1]
    if at_hour is None:
        return STATUS_ACTIVE, REASON_WINDOW_ACTIVE
    if at_hour >= end:
        return STATUS_EXPIRED, REASON_WINDOW_EXPIRED
    if at_hour < start:
        return STATUS_SCHEDULED, REASON_NOT_YET_EFFECTIVE
    return STATUS_ACTIVE, REASON_WINDOW_ACTIVE


def classify_head(head, lineage, at_hour=None):
    """Classify one lineage head against the active edition and reference hour."""
    active = (head["document"], head["digest"]) in lineage["active_keys"]
    if not active:
        return STATUS_WITHDRAWN, REASON_SOURCE_WITHDRAWN
    status, reason = classify_window(head["window"], at_hour)
    return status, reason


def last_valid_fields(window):
    """Fields describing the final valid moment of a half-open window."""
    start, end = window[0], window[1]
    return {
        "window": [start, end],
        "last_valid_at": end,
        "last_valid_hour": end - 1,
        "valid_until": end,
        "expires_at": end,
        "expired_at": end,
    }


def disposition_view(head, status, reason, *, present_active, cleanup_id=None, receipt=None, at_hour=None):
    """Build the canonical per-notice disposition payload."""
    window = head["window"]
    view = {
        "document": head["document"],
        "digest": head["digest"],
        "shelf": None,
        "notice": head["notice_number"],
        "notice_number": head["notice_number"],
        "building": head["building"],
        "zone": head["zone_id"],
        "zone_id": head["zone_id"],
        "status": status,
        "state": status,
        "lifecycle": status,
        "reason": reason,
        "reason_code": reason,
        "window_start": window[0],
        "window_end": window[1],
        "window": [window[0], window[1]],
        "at_hour": at_hour,
        "present_in_active_edition": bool(present_active),
        "original_edition": head.get("last_edition") or head.get("edition"),
        "last_published_edition": head.get("last_edition") or head.get("edition"),
        "cleanup_id": cleanup_id,
        "receipt": receipt,
    }
    view.update(last_valid_fields(window))
    return view


def match_hint_head(lineage, query):
    """Resolve a query's building/zone hints to a withdrawn lineage head.

    Used when the active edition has no visible row for the requested lineage
    at all, so the desk still receives the definitive withdrawal reason
    instead of a generic ``evidence_unavailable``.

    Returns ``(head, score)`` or ``None``.
    """
    from . import decisions  # local import keeps the module dependency one-way at call time

    best = None
    best_key = None
    best_score = 0
    for zone, head in lineage["heads"].items():
        if (head["document"], head["digest"]) in lineage["active_keys"]:
            continue
        score = decisions.relevance(query, head["payload"], None)
        if score is None or score <= 1:
            continue
        key = (score, -head["notice_number"], head["document"])
        if best is None or key > best_key:
            best, best_key, best_score = head, key, score
    if best is None:
        return None
    return best, best_score


def normalize_shelf(value):
    return releases.key(value)
