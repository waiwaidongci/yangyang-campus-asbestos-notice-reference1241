"""Use structured domain evidence and preserve exact quoted provenance."""
from . import releases


def common_record(raw, required):
    releases.fields(raw, ("heading", "quotation", *required))
    return {"heading": releases.text(raw["heading"], 150), "quotation": releases.text(raw["quotation"], 1800)}


def common_query(raw, required):
    releases.fields(raw, ("words", *required))
    value = raw["words"]
    if not isinstance(value, str) or len(value) > 160:
        raise ValueError("words must be a string up to 160 characters")
    return {"words": releases.text(value, 160) if value.strip() else ""}


def choice(raw, choices):
    if raw not in choices:
        raise ValueError("Unknown value. Expected one of " + ", ".join(choices))
    return raw


def keys(raw, parser=releases.key, minimum=1, maximum=20):
    if not isinstance(raw, list) or not minimum <= len(raw) <= maximum:
        raise ValueError(f"Use between {minimum} and {maximum} list entries")
    normalized = [parser(item) for item in raw]
    if len(set(normalized)) != len(normalized):
        raise ValueError("Duplicate list entry")
    return sorted(normalized)


def interval(raw, low=0, high=3600):
    if not isinstance(raw, list) or len(raw) != 2:
        raise ValueError("Use a two-endpoint interval")
    left = releases.integer(raw[0], low, high - 1)
    return [left, releases.integer(raw[1], left + 1, high)]


def result(status, issuable, **details):
    return {"state": status, "issuable": issuable} | details


def unverified():
    return result("evidence_unavailable", False), []


def compile_answer(query, ranked, reader, channel, hidden, clock, lineage=None):
    decision, citations = decide(query, ranked, reader, channel, hidden, clock, lineage)
    eligible = {row["document"]: row for _, row in ranked}
    distinct = {row["document"]: row for row in citations}
    if any(eligible.get(name) != row for name, row in distinct.items()):
        raise RuntimeError("Citation must come from the visible evidence set")
    if len(distinct) > 64:
        return result("refinement_required", False), []
    if decision["issuable"] and not distinct:
        raise RuntimeError("An issuable decision requires at least one citation")
    return decision, list(distinct.values())

import re
import unicodedata

KINDS = ("announcement", "schedule-correction", "reopened")
CHANNELS = ("public-notice", "campus-desk")


def _alias(value):
    label = unicodedata.normalize("NFKC", releases.text(value, 90)).casefold()
    normalized = re.sub(r"[^\w]+", " ", label).strip()
    if not normalized:
        raise ValueError("Alias cannot be punctuation only")
    return normalized


def _tokens(value):
    return set(re.findall(r"[\u3400-\u9fff]|[^\W\u3400-\u9fff_]+", value))


def validate(raw):
    base = common_record(raw, ("campus", "building", "aliases", "zone_id", "zones", "window", "kind", "notice_number"))
    return base | {"campus": releases.key(raw["campus"]), "building": releases.key(raw["building"]),
                   "aliases": keys(raw["aliases"], _alias), "zone_id": releases.key(raw["zone_id"]),
                   "zones": keys(raw["zones"], _alias),
                   "window": interval(raw["window"], 0, 8760), "kind": choice(raw["kind"], KINDS),
                   "notice_number": releases.integer(raw["notice_number"], 1, 1_000_000)}


def query(raw):
    base = common_query(raw, ("campus", "building_hint", "zone_hint", "visit_hour"))
    building, zone = _alias(raw["building_hint"]), _alias(raw["zone_hint"])
    if not building or not zone:
        raise ValueError("Building and zone hints require letters or numbers")
    return base | {"campus": releases.key(raw["campus"]), "building_hint": building,
                   "zone_hint": zone, "visit_hour": releases.integer(raw["visit_hour"], 0, 8759)}


def search_fields(record):
    return [(record["building"], 5), (" ".join(record["aliases"]), 4), (" ".join(record["zones"]), 6),
            (record["campus"], 3)]


def _match_hint(hint, offered):
    if hint == offered:
        return 100
    want, got = _tokens(hint), _tokens(offered)
    overlap, union = len(want & got), len(want | got)
    if not overlap or any(token.isdigit() and token not in got for token in want):
        return 0
    return 100 * overlap // union


def relevance(question, record, clock):
    if question["campus"] != record["campus"]:
        return None
    building = max(_match_hint(question["building_hint"], alias) for alias in [*record["aliases"], _alias(record["building"])])
    area = max(_match_hint(question["zone_hint"], zone) for zone in record["zones"])
    if building < 50 or area < 60:
        return 1
    return (building + 2 * area) // 3


def _current(records):
    version = max(record["payload"]["notice_number"] for record in records)
    return [record for record in records if record["payload"]["notice_number"] == version]


def _expired_decision(record, start, end, confidence):
    """The one front-desk slot after expiry: interval and reason only.

    The expired original text is never carried as a current citation; the
    immutable revision and issued copies keep it available for checking.
    """
    payload = record["payload"]
    return result(
        "notice_expired", False,
        building=payload["building"], zone=payload["zone_id"], confidence=confidence,
        notice=payload["notice_number"], window=[start, end],
        reason="window_expired", reason_code="window_expired", lifecycle="expired",
        last_valid_at=end, last_valid_hour=end - 1, valid_until=end,
        expires_at=end, expired_at=end,
    )


def _withdrawn_decision(head, confidence, lineage):
    """The authoritative lineage head was removed from the active edition.

    Older inherited notices stay in storage but must not be re-issued as the
    current basis; the slot explains the withdrawal and its interval.
    """
    payload = head["payload"]
    start, end = payload["window"][0], payload["window"][1]
    return result(
        "notice_withdrawn", False,
        building=payload["building"], zone=payload["zone_id"], confidence=confidence,
        notice=payload["notice_number"], window=[start, end],
        reason="source_withdrawn", reason_code="source_withdrawn", lifecycle="withdrawn",
        document=head["document"], revision=head["digest"],
        original_edition=head.get("last_edition") or head.get("edition"),
        last_published_edition=head.get("last_published_edition") or head.get("last_edition"),
        withdrawn_edition=(lineage or {}).get("active_edition"),
        last_valid_at=end, last_valid_hour=end - 1, valid_until=end,
        expires_at=end, expired_at=end,
    )


def decide(question, ranked, reader, channel, hidden, clock, lineage=None):
    if channel not in CHANNELS or hidden or not ranked:
        return unverified()
    zone_scores = {}
    for score, row in ranked:
        record = row["payload"]
        identity = (record["building"], record["zone_id"])
        zone_scores[identity] = max(score, zone_scores.get(identity, 0))
    leading = sorted((zone for zone in zone_scores if zone_scores[zone] > 1),
                     key=lambda zone: (-zone_scores[zone], zone))
    if not leading:
        return unverified()
    zone = leading[0]
    building, zone_id = zone
    if len(leading) > 1 and zone_scores[zone] - zone_scores[leading[1]] < 12:
        return result("site_alias_ambiguous", False, zones=[item[1] for item in leading[:4]]), []
    choices = [row for _, row in ranked if (row["payload"]["building"], row["payload"]["zone_id"]) == zone]
    # Lineage guard: the highest-numbered notice ever published for this stable
    # room identity is the only legitimate current basis.  If that head has been
    # removed from the active edition it was withdrawn -- never let an older
    # inherited notice take its place as the current answer.
    heads = (lineage or {}).get("heads", {})
    active_keys = (lineage or {}).get("active_keys", set())
    head = heads.get(zone)
    if head is not None and (head["document"], head["digest"]) not in active_keys:
        return _withdrawn_decision(head, zone_scores[zone], lineage), []
    selected = _current(choices)
    facts = {(row["payload"]["kind"], tuple(row["payload"]["window"])) for row in selected}
    if len(facts) != 1:
        return result("notice_lineage_conflict", False, building=building), selected
    kind, (start, end) = next(iter(facts))
    visit = question["visit_hour"]
    if start <= visit < end and kind != "reopened":
        return result("closure_notice_found", True, building=building, zone=zone_id,
                      confidence=zone_scores[zone], notice=selected[0]["payload"]["notice_number"],
                      window=[start, end]), selected
    if visit >= end and kind != "reopened":
        # Expiry: report the last valid moment and the reason in the single
        # answer slot; do not project the expired original as a current reply.
        return _expired_decision(selected[0], start, end, zone_scores[zone]), []
    return result("outside_posted_window", True, building=building, zone=zone_id,
                  confidence=zone_scores[zone], notice=selected[0]["payload"]["notice_number"],
                  window=[start, end]), selected


def narrow(scored):
    """Recall renamed notices only on an already matched stable room lineage."""
    def lineage(row):
        payload = row["payload"]
        return payload["building"], payload["zone_id"]

    links = {lineage(row) for score, row in scored if score > 1}
    return [(score, row) for score, row in scored if lineage(row) in links]
