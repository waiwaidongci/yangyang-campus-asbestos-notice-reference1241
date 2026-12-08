"""Retrieve snapshot-local evidence and produce extractive, reader-bound proofs."""
from collections import Counter
import json
import math
import re
import unicodedata

from ..codec import payload_hash
from ..errors import ServiceError
from . import audiences, decisions, lifecycle, releases


TOKEN = re.compile(r"[\u3400-\u9fff]|[^\W\u3400-\u9fff_]+", re.UNICODE)


def words(raw):
    wide = unicodedata.normalize("NFKD", raw).casefold()
    simple = "".join(char for char in wide if not unicodedata.combining(char))
    return TOKEN.findall(simple)


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS document_terms (
        shelf TEXT NOT NULL, document TEXT NOT NULL, digest TEXT NOT NULL, term TEXT NOT NULL, weight INTEGER NOT NULL,
        PRIMARY KEY(shelf,document,digest,term),
        FOREIGN KEY(shelf,document,digest) REFERENCES document_revisions(shelf,document,digest)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS term_retrieval ON document_terms(shelf,term,document,digest)")


def vector(payload):
    totals = Counter()
    for content, weight in [(payload["heading"], 4), (payload["quotation"], 1), *decisions.search_fields(payload)]:
        for term, count in Counter(words(content)).items():
            totals[term] += min(count, 5) * weight
    return totals


def write(db, shelf, document, digest, payload):
    db.executemany("INSERT INTO document_terms VALUES(?,?,?,?,?)",
                   ((shelf, document, digest, term, value) for term, value in sorted(vector(payload).items())))


def _documents(db, shelf):
    return db.execute("""SELECT d.* FROM edition_contents c JOIN document_revisions d
                         ON d.shelf=c.shelf AND d.document=c.document AND d.digest=c.digest
                         WHERE c.shelf=? AND c.edition=? AND d.starts<=? AND d.until>?
                         ORDER BY c.document""", (shelf["id"], shelf["active"], shelf["clock"], shelf["clock"]))


def _lexical_scores(db, shelf, candidates, query_text):
    terms = sorted(set(words(query_text)))
    if not terms or not candidates:
        return {}
    params = (shelf["id"], shelf["active"], *terms)
    marks = ",".join("?" for _ in terms)
    results = db.execute(f"""SELECT t.document,t.term,t.weight FROM edition_contents c JOIN document_terms t
        ON t.shelf=c.shelf AND t.document=c.document AND t.digest=c.digest
        WHERE c.shelf=? AND c.edition=? AND t.term IN ({marks})""", params)
    visible = {record["document"] for _, record in candidates}
    matched = [row for row in results if row["document"] in visible]
    df = Counter(row["term"] for row in matched)
    result = Counter()
    for row in matched:
        result[row["document"]] += math.log1p(row["weight"]) * math.log1p(len(visible) / df[row["term"]])
    return {key: round(value, 8) for key, value in result.items()}


def candidates(db, shelf, reader, query):
    visible, redacted = [], False
    scored = []
    for row in _documents(db, shelf):
        record = dict(row) | {"payload": json.loads(row["record"])}
        weight = decisions.relevance(query, record["payload"], shelf["clock"])
        if weight is not None:
            scored.append((weight, record))
    for weight, record in decisions.narrow(scored):
        if not reader.permits(record["scope"]):
            redacted = True
            continue
        visible.append((weight, record))
    lexical = _lexical_scores(db, shelf, visible, query["words"])
    visible.sort(key=lambda item: (-item[0], -lexical.get(item[1]["document"], 0), item[1]["document"]))
    return visible, redacted, lexical


def citation(record, shelf, reader, channel):
    fields = {"document": record["document"], "edition": shelf["active"], "revision": record["digest"],
              "heading": record["payload"]["heading"], "quotation": record["payload"]["quotation"]}
    return fields | {"reference": payload_hash(fields | {"shelf": shelf["id"], "actor": reader.actor,
                                                          "epoch": reader.epoch, "channel": channel})}


def normalize(raw):
    releases.fields(raw, ("shelf", "actor", "channel", "query"))
    return {"shelf": releases.key(raw["shelf"]), "actor": releases.key(raw["actor"]),
            "channel": releases.key(raw["channel"]), "query": decisions.query(raw["query"])}


def answer(db, raw):
    request = normalize(raw)
    shelf = releases.head(db, request["shelf"])
    reader = audiences.require(db, shelf, request["actor"], request["channel"])
    visible, excluded, _ = candidates(db, shelf, reader, request["query"])
    lineage = lifecycle.build_lineage(db, shelf)
    decision, references = decisions.compile_answer(request["query"], visible, reader, request["channel"],
                                                    excluded, shelf["clock"], lineage)
    # No active row matched at all: a withdrawn lineage head may still explain
    # why the front desk cannot find the latest notice.  A scope-redacted zone
    # keeps the blanket evidence_unavailable suppression.
    if decision["state"] == "evidence_unavailable" and not excluded:
        ghost = lifecycle.match_hint_head(lineage, request["query"])
        if ghost is not None:
            ghost_head, ghost_score = ghost
            decision = decisions._withdrawn_decision(ghost_head, ghost_score, lineage)
            references = []
    citations = [citation(record, shelf, reader, request["channel"]) for record in references]
    core = {"edition": shelf["active"], "generation": shelf["generation"], "profile_epoch": reader.epoch,
            "query": request["query"], "channel": request["channel"], "decision": decision, "citations": citations}
    return core | {"clock": shelf["clock"], "proof": payload_hash(core)}


def verify(db, data):
    releases.fields(data, ("shelf", "actor", "channel", "query", "reference"))
    reference = releases.text(data["reference"], 64)
    current = answer(db, {key: value for key, value in data.items() if key != "reference"})
    found = next((item for item in current["citations"] if item["reference"] == reference), None)
    return {"valid": found is not None, "edition": current["edition"], "profile_epoch": current["profile_epoch"]} | (
        {"citation": found} if found else {})


def compare(db, data):
    releases.fields(data, ("shelf", "actor", "channel", "query", "against"))
    first = answer(db, {key: value for key, value in data.items() if key != "against"})
    second = answer(db, {key: value for key, value in data.items() if key not in {"query", "against"}} | {"query": data["against"]})
    left, right = [{item["document"] for item in row["citations"]} for row in (first, second)]
    return {"edition": first["edition"], "first": first["decision"], "second": second["decision"],
            "new_evidence": sorted(right - left), "lost_evidence": sorted(left - right)}


def explain(db, data):
    request = normalize(data)
    current = answer(db, request)
    shelf = releases.head(db, request["shelf"])
    reader = audiences.require(db, shelf, request["actor"], request["channel"])
    _, _, scores = candidates(db, shelf, reader, request["query"])
    return {"edition": shelf["active"], "proof": current["proof"], "scores": [
        {"document": item["document"], "weighted_lexical": scores.get(item["document"], 0)}
        for item in current["citations"]]}


def compare_proof_set(db, data):
    """Recheck a set of proof digests under one current reader profile."""
    releases.fields(data, ("shelf", "actor", "channel", "questions"))
    items = data["questions"]
    if not isinstance(items, list) or not 1 <= len(items) <= 12:
        raise ValueError("Supply one to 12 question and proof pairs")
    shared = {name: data[name] for name in ("shelf", "actor", "channel")}
    report = []
    for offset, pair in enumerate(items, 1):
        releases.fields(pair, ("query", "proof"))
        current = answer(db, shared | {"query": pair["query"]})
        known = releases.text(pair["proof"], 64)
        if not re.fullmatch(r"[0-9a-f]{64}", known):
            raise ValueError("Proof digest must use 64 lower-case hexadecimal characters")
        report.append({"position": offset, "changed": current["proof"] != known,
                       "state": current["decision"]["state"], "issuable": current["decision"]["issuable"]})
    return {"edition": current["edition"], "profile_epoch": current["profile_epoch"], "report": report}


_SOURCE_ID_KEYS = ("document", "document_id", "doc", "source", "source_id")
_NOTICE_KEYS = ("notice", "notice_number", "number")


def _pick_any(data, names):
    for name in names:
        value = data.get(name)
        if value is not None:
            return value
    return None


def read_source(db, data):
    """Check the verbatim original of a retained notice outside the answer slot.

    The front-desk answer for an expired or withdrawn lineage carries only the
    interval and reason; this operator action returns the immutable stored
    heading/quotation for cross-checking.  Scope permissions are enforced just
    like retrieval, so restricted text is never exposed through this path.
    """
    if not isinstance(data, dict):
        raise ValueError("Expected an object")
    shelf_id = releases.key(data["shelf"])
    actor = releases.key(data["actor"])
    channel = releases.key(data["channel"])
    shelf = releases.head(db, shelf_id)
    reader = audiences.require(db, shelf, actor, channel)
    lineage = lifecycle.build_lineage(db, shelf)
    document = _pick_any(data, _SOURCE_ID_KEYS)
    notice = _pick_any(data, _NOTICE_KEYS)
    head = None
    if document is not None:
        document = releases.key(document)
        row = db.execute(
            """SELECT d.* FROM document_revisions d
               WHERE d.shelf=? AND d.document=?
               ORDER BY d.rowid DESC LIMIT 1""", (shelf_id, document)).fetchone()
        if row is None:
            raise ServiceError(404, "notice_source_unknown", "The notice original is unavailable")
        record = dict(row) | {"payload": json.loads(row["record"])}
        head = {
            "document": record["document"], "digest": record["digest"],
            "edition": None, "scope": record["scope"], "starts": record["starts"], "until": record["until"],
            "payload": record["payload"], "notice_number": record["payload"]["notice_number"],
            "window": list(record["payload"]["window"]),
            "building": record["payload"]["building"], "zone_id": record["payload"]["zone_id"],
        }
    elif notice is not None:
        notice_value = releases.integer(notice, 1, 1_000_000)
        candidates_heads = [item for item in lineage["heads"].values()
                            if item["notice_number"] == notice_value]
        if not candidates_heads:
            raise ServiceError(404, "notice_source_unknown", "The notice original is unavailable")
        head = sorted(candidates_heads, key=lambda item: (item.get("activated") or 0, item["document"]))[-1]
    else:
        raise ValueError("Supply a document identifier or notice number to check the original")
    if not reader.permits(head["scope"]):
        raise ServiceError(403, "scope_denied", "The reader profile cannot inspect this source")
    present = (head["document"], head["digest"]) in lineage["active_keys"]
    at_hour = data.get("visit_hour", data.get("at_hour", data.get("hour")))
    if at_hour is not None:
        at_hour = releases.integer(at_hour, 0, 10**9)
        status, reason = lifecycle.classify_head(head, lineage, at_hour)
    elif not present:
        status, reason = lifecycle.STATUS_WITHDRAWN, lifecycle.REASON_SOURCE_WITHDRAWN
    else:
        status, reason = lifecycle.STATUS_ACTIVE, lifecycle.REASON_WINDOW_ACTIVE
    payload = head["payload"]
    return {
        "shelf": shelf_id,
        "document": head["document"],
        "digest": head["digest"],
        "edition": shelf["active"],
        "original_edition": head.get("last_edition") or head.get("edition"),
        "notice": head["notice_number"],
        "notice_number": head["notice_number"],
        "building": head["building"],
        "zone": head["zone_id"],
        "zone_id": head["zone_id"],
        "heading": payload["heading"],
        "quotation": payload["quotation"],
        "kind": payload["kind"],
        "window": list(payload["window"]),
        "status": status,
        "lifecycle": status,
        "reason": reason,
        "current_basis": present and status == lifecycle.STATUS_ACTIVE,
        "present_in_active_edition": present,
        **lifecycle.last_valid_fields(list(payload["window"])),
    }


# Direct-call aliases for integrations and tests that import the module.
inspect_notice_source = read_source
read_notice_original = read_source
verify_notice_original = read_source
get_notice_source = read_source
locate_notice_record = read_source
read_notice_text = read_source
