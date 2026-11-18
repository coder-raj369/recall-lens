"""Node implementations for the recall-check graph (see agents.graph for the topology)."""

import re
from collections.abc import Callable
from dataclasses import dataclass

import psycopg
from langgraph.types import interrupt

from recall_lens.agents import verify as rules_verifier
from recall_lens.agents.state import (
    AFFECTED,
    NEEDS_INFO,
    NO_MATCH,
    NOT_AFFECTED,
    UNDETERMINED,
    CheckState,
)
from recall_lens.extract import rules
from recall_lens.perception import vin
from recall_lens.perception.read import Reading, normalize
from recall_lens.retrieval import search as retrieval


def _read_photo(photo: str) -> Reading | None:
    """What the models read in the photo, or None when the photo itself cannot be opened."""
    from recall_lens.perception.image import load
    from recall_lens.perception.read import read

    try:
        image = load(photo)
    except OSError:  # missing file, not an image, failed download
        return None
    return read(image)  # model errors propagate: a retake cannot fix them


@dataclass
class Services:
    """What the nodes need from the outside world; tests swap these for fakes."""

    conn: psycopg.Connection | None = None
    read_photo: Callable[[str], Reading | None] = _read_photo
    search: Callable[..., list[retrieval.Hit]] = retrieval.search
    lookups: bool = True  # resolve barcodes (Open Food Facts) and VINs (NHTSA vPIC)
    candidates: int = 5  # recalls checked per request
    threshold: float = 0.8  # LLM verdicts below this confidence abstain; tune on the dev split


def perceive(services: Services):
    def run(state: CheckState) -> dict:
        from recall_lens.perception import release_models
        from recall_lens.perception.recalls import build_query

        try:
            reading = services.read_photo(state["photo"])
        finally:
            release_models()  # retrieval loads bge-m3 next; together they overflow 8 GB
        if reading is None:
            return {"photo_error": "The photo could not be opened."}
        if not (reading.codes or re.search(r"[A-Za-z]{3}", reading.text)):  # "O" is not a reading
            return {"photo_error": "No text could be read from the photo."}
        return {
            "photo_text": normalize(reading.text),
            "photo_query": build_query(reading, lookups=services.lookups),
            "identifiers": sorted([k, v] for k, v in reading.identifiers),
            "codes": sorted(reading.codes),
            "photo_error": None,
        }

    return run


ASK = (
    "Retake it closer to the label, with any lot, model or date code in focus, "
    "or describe the product."
)


def retake(state: CheckState) -> dict:
    """Wait for a new photo or a description; resume with {"photo": ...} or {"query": ...}."""
    reply = interrupt({"question": ASK, "reason": state["photo_error"]}) or {}
    query = " ".join(filter(None, [state.get("query"), reply.get("query")]))
    return {"photo": reply.get("photo"), "query": query}


def identify(services: Services):
    def run(state: CheckState) -> dict:
        query = state.get("query", "")
        vins = vin.find(query)
        identifiers = {tuple(pair) for pair in state.get("identifiers", [])}
        identifiers |= rules.extract(query) | {("vin", v) for v in vins}
        search = [query, state.get("photo_query", "")]
        if services.lookups:
            for v in sorted(vins):
                vehicle = vin.decode(v)
                search.append(
                    " ".join(filter(None, [vehicle["year"], vehicle["make"], vehicle["model"]]))
                )
        return {
            "identifiers": sorted([k, v] for k, v in identifiers),
            "codes": sorted(set(state.get("codes", [])) | rules.codes(query) | vins),
            "search_text": " ".join(" ".join(filter(None, search)).split()),
            "text": "\n".join(filter(None, [query, state.get("photo_text", "")])),
        }

    return run


# Vehicle recalls of the makes a text names: their vehicle lists are what `covering` parses.
# Going recall by recall keeps the make comparison to the vehicle recalls' few thousand makes.
OF_NAMED_MAKES = """
SELECT r.id, r.raw->'affected', m.makes
FROM (SELECT ' ' || regexp_replace(upper(%s), '[^A-Z0-9]+', ' ', 'g') || ' ' AS text) q,
     recalls r,
     LATERAL (
       SELECT array_agg(i.value) AS makes FROM recall_identifiers i
       WHERE i.recall_id = r.id AND i.kind = 'brand'
         AND q.text LIKE '%% ' || trim(regexp_replace(i.value, '[^A-Z0-9]+', ' ', 'g')) || ' %%'
     ) m
WHERE r.agency = 'nhtsa' AND m.makes IS NOT NULL
ORDER BY r.recall_date DESC
"""


def covering(conn: psycopg.Connection, known: rules_verifier.Facts) -> list[int]:
    """Recalls that list the make, model and model year the person named, newest first.

    A popular model has dozens of recalls, more than one check compares, and "not your model
    year" from the few that search ranked first is no answer while another recall covers that
    year. So these are looked up exactly, with the verifier's own matching (about 10 ms).
    """
    scopes = {
        recall_id: rules_verifier.parse_scope("", "", [("brand", m) for m in makes], affected or ())
        for recall_id, affected, makes in conn.execute(OF_NAMED_MAKES, (known.text,))
    }
    named = rules_verifier.named_models(scopes.values(), known)
    return [r for r, scope in scopes.items() if rules_verifier.covers_vehicle(scope, known, named)]


def retrieve(services: Services):
    def run(state: CheckState) -> dict:
        text, codes = state.get("search_text", ""), state.get("codes", [])
        if not text and not codes:
            return {"candidates": []}
        hits = services.search(services.conn, text, limit=services.candidates, extra_codes=codes)
        ranked = [h.recall_id for h in hits]
        exact = covering(services.conn, facts(state))
        if exact:  # first, in search order where search found them too
            exact.sort(key=lambda r: ranked.index(r) if r in ranked else len(ranked))
            ranked = exact + [r for r in ranked if r not in exact]
            hits = retrieval.hits(services.conn, ranked[: services.candidates])
        candidates = [
            {"recall_id": h.recall_id, "agency": h.agency, "source_id": h.source_id,
             "title": h.title, "source_url": h.source_url}
            for h in hits
        ]  # fmt: skip
        return {"candidates": candidates}

    return run


SCOPE_CHARS = 20_000  # scope wording is near the start; some FDA reports run to megabytes


def scope_inputs(conn: psycopg.Connection, recall_id: int) -> tuple[str, str, list, list]:
    """What a recall's scope is parsed from: title, scope text, identifiers, affected vehicles."""
    title, text, affected = conn.execute(
        "SELECT title, concat_ws(E'\\n', title, left(description, %s)), raw->'affected'"
        " FROM recalls WHERE id = %s",
        (SCOPE_CHARS, recall_id),
    ).fetchone()
    identifiers = conn.execute(
        "SELECT kind, value FROM recall_identifiers WHERE recall_id = %s", (recall_id,)
    ).fetchall()
    return title, text, [list(pair) for pair in identifiers], affected or []


def load_scope(conn: psycopg.Connection, recall_id: int) -> rules_verifier.Scope:
    return rules_verifier.parse_scope(*scope_inputs(conn, recall_id))


def facts(state: CheckState) -> rules_verifier.Facts:
    pairs = [tuple(pair) for pair in state.get("identifiers", [])]
    typed: dict[str, set[str]] = {}
    for kind, value in pairs:
        if kind != "brand":
            typed.setdefault(kind, set()).add(value)
    return rules_verifier.Facts(
        codes=frozenset(state.get("codes", [])) | {v for k, v in pairs if k != "brand"},
        typed={kind: frozenset(values) for kind, values in typed.items()},
        text=rules_verifier.with_makes(state.get("text", "")),
        brands=frozenset(v for k, v in pairs if k == "brand"),
    )


POSSIBLE = (
    "Your description matches this recall's product but names no brand, model or code; "
    "is this your product?"
)


def judge(candidates: list, scopes: list, known: rules_verifier.Facts) -> list[dict]:
    """The rules' verdict on each candidate recall, given its scope (ADR-0003)."""
    verdicts = []
    named = rules_verifier.named_models(scopes, known)
    for candidate, scope in zip(candidates, scopes, strict=True):
        verdict, reason, evidence = rules_verifier.verify(scope, known, named)
        verdicts.append(
            {"source_id": candidate["source_id"], "agency": candidate["agency"],
             "verdict": verdict, "reason": reason, "evidence": evidence, "method": "rules",
             "confidence": None}
        )  # fmt: skip
    # A bare description ("space heater") ties to no recall, yet "no match" would be a guess:
    # ask about the closest recall of that kind of product (ADR-0003). A code the person gave
    # was already checked, so a description with a code does not ask.
    if not known.codes and all(v["verdict"] == UNDETERMINED for v in verdicts):
        for verdict, scope in zip(verdicts, scopes, strict=True):
            if rules_verifier.possible_match(scope, known):
                verdict.update(verdict=NEEDS_INFO, reason=POSSIBLE)
                break
    return verdicts


def verify(services: Services):
    def run(state: CheckState) -> dict:
        candidates = state.get("candidates", [])
        scopes = [load_scope(services.conn, c["recall_id"]) for c in candidates]
        return {"verdicts": judge(candidates, scopes, facts(state))}

    return run


# A missed recall is the costliest error, so any sign of one outranks a clean result.
PRIORITY = (AFFECTED, NEEDS_INFO, NOT_AFFECTED)
HEADLINES = {
    AFFECTED: "Your product is covered by a recall.",
    NEEDS_INFO: "A recall may cover your product; one more detail would settle it.",
    NOT_AFFECTED: "A recall covers this product, but not your unit.",
    NO_MATCH: "No recall we found matches your product.",
}


def decide(
    candidates: list, verdicts: list, threshold: float, photo_error: str | None = None
) -> tuple[str, list[dict]]:
    """The final verdict and the recalls behind it, in search rank (ADR-0003).

    LLM verdicts below the confidence threshold become requests for more information, and a
    photo nobody could read never yields "no match": the product itself was never checked.
    """
    cited = []
    for candidate, v in zip(candidates, verdicts, strict=True):
        if v["confidence"] is not None and v["confidence"] < threshold:
            reason = f"Not sure enough to decide ({v['confidence']:.0%}). {v['reason']}"
            v = {**v, "verdict": NEEDS_INFO, "reason": reason}
        cited.append({**candidate, **v})
    for verdict in PRIORITY:
        if recalls := [c for c in cited if c["verdict"] == verdict]:
            return verdict, recalls
    return (NEEDS_INFO if photo_error else NO_MATCH), []


def advise(services: Services):
    def run(state: CheckState) -> dict:
        candidates = state.get("candidates", [])
        photo_error = state.get("photo_error")
        verdict, recalls = decide(
            candidates, state.get("verdicts", []), services.threshold, photo_error
        )
        if verdict == NEEDS_INFO and not recalls:  # the photo could not be read
            message = f"{photo_error} {ASK}"
            return {"answer": {"verdict": NEEDS_INFO, "message": message, "recalls": []}}
        lines = [HEADLINES[verdict]]
        if recalls:
            top = recalls[0]
            lines += [f"{top['agency'].upper()} recall {top['source_id']}: {top['title']}"]
            lines += [top["reason"], top["evidence"] and f'The notice says: "{top["evidence"]}"']
            if verdict == AFFECTED:
                hazard, remedy = services.conn.execute(
                    "SELECT hazard, remedy FROM recalls WHERE id = %s", (top["recall_id"],)
                ).fetchone()
                lines += [hazard and f"Hazard: {hazard}", remedy and f"Remedy: {remedy}"]
            lines += [top["source_url"]]
        if state.get("photo_error"):
            lines += [f"{state['photo_error']} This answer uses your description only."]
        if candidates and verdict in (NOT_AFFECTED, NO_MATCH):
            n = len(candidates)
            closest = f"the {n} closest recalls" if n > 1 else "the closest recall"
            lines += [f"Compared with {closest}; others are not ruled out."]
        message = "\n".join(filter(None, lines))
        return {"answer": {"verdict": verdict, "message": message, "recalls": recalls}}

    return run
