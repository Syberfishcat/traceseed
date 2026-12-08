"""Step 3: choose one existing value for every request field, and write the overlay.

Candidate values come from the successful HTTP responses of the learning run and, if
given, from fresh reads made after the database restore (these win). A candidate is a
value together with the operation that returned it (the *producer*) and the JSON field it
was in, e.g. ``("GET /stations", "id", "shanghai")``.

A candidate fits a request field if their names share a word (``stationId`` and ``id``).
If several fit, a rule ranks them. There are three rules, one per arm of the thesis:

``http``   (simple HTTP)
    1. exact field name, 2. more shared words, 3. the producer's path names the field's
    resource (``/stations`` for ``stationId``), 4. ... the requesting operation's resource,
    5. same service, 6. GET producer, 7. no path parameters, 8. shorter path.
``strong`` (strong HTTP)
    GET producers only, and the path criteria (3, 4, 5) come before the name criteria (1, 2).
``trace``
    As ``http``, but first: producers whose traces read the table of a lookup of this
    field, and among them the response field named like the searched column. This is
    where traces help: for ``GET /stations/name/{stationIdForName}`` the name suggests both
    a station id and a station name, but the trace shows ``where id=?``.
"""
from dataclasses import dataclass
import json
import re

from . import lookups as L
from . import spec as S

PRIMITIVES = {"string", "integer", "number", "boolean"}
ENVELOPE = {"msg", "message", "status", "success", "error", "timestamp"}   # response wrapper fields
SECRETS = {"token", "password", "authorization", "secret", "bearer"}       # never used as values
ID_OR_NAME = {"id", "name"}


def words(name):
    """Words of a field name or path, without words that occur everywhere in API paths."""
    parts = L.stem_tokens(re.sub(r"service(?=/|$)", "", name, flags=re.I))
    if "ids" in parts:
        parts = (parts - {"ids"}) | {"id"}
    return parts - {"api", "service", "list", "by", "for", "get", "put", "post", "delete"}


# --------------------------------------------------------------------------- candidates
@dataclass
class Candidate:
    producer: str    # operation key, e.g. "GET /api/v1/stationservice/stations"
    field: str       # JSON field the value was in
    typ: str         # JSON type: string, integer, number or boolean
    first: object    # first value seen
    last: object     # last value seen (used for DELETE, so it does not remove the value others use)


def json_type(value):
    return {str: "string", bool: "boolean", int: "integer", float: "number"}[type(value)]


def response_values(obj, name=""):
    """(field name, value) for every scalar in a JSON response, at any depth."""
    if isinstance(obj, list):
        for item in obj[:50]:
            yield from response_values(item, name)
    elif isinstance(obj, dict):
        # An identifier may be split into a small object, e.g. {"type": "G", "number": "1234"}.
        safe = all(not (words(key) & SECRETS) and key.lower() not in ENVELOPE for key in obj)
        if name and safe and 1 < len(obj) <= 3 and all(type(v) in (str, int) for v in obj.values()):
            yield name, "".join(str(v) for v in obj.values())
        for key, value in obj.items():
            if not (words(key) & SECRETS) and key.lower() not in ENVELOPE:
                yield from response_values(value, key)
    elif name and obj is not None and (not isinstance(obj, str) or 0 < len(obj) <= 150):
        yield name, obj


def _candidates(ops, exchanges):
    found = {}
    for exchange in exchanges:
        if not L.is_success(exchange):
            continue
        op = S.match_op(ops, exchange["method"], exchange["path"])
        if op is None:
            continue
        try:
            body = json.loads(exchange["resp"])
        except ValueError:
            continue
        if isinstance(body, dict) and "data" in body and "status" in body:
            body = body["data"]    # unwrap {"status": 1, "msg": ..., "data": ...}
        # A bare value has no field name; name it after the last segment of the path.
        root_name = op["path"].rstrip("/").split("/")[-1].strip("{}") if not isinstance(body, dict) else ""
        for field, value in response_values(body, root_name):
            if isinstance(value, str) and (len(value) > 150 or value.startswith("eyJ")):
                continue           # long texts and JSON web tokens
            key = (op["key"], field, json_type(value))
            if key not in found:
                found[key] = Candidate(*key, first=value, last=value)
            else:
                found[key].last = value
    return list(found.values())


def candidate_pool(ops, learning_run, fresh_reads=()):
    """Candidates from the learning run, replaced by fresh reads where both have a value."""
    pool = {(c.producer, c.field, c.typ): c for c in _candidates(ops, learning_run)}
    pool.update({(c.producer, c.field, c.typ): c for c in _candidates(ops, fresh_reads)})
    return list(pool.values())


# --------------------------------------------------------------------------- request fields
def request_fields(spec, op):
    """Request fields of an operation that can get an example: scalar path and query
    parameters, a list body of scalars, and scalar properties of an object body."""
    for prm in op["op"].get("parameters", []):
        name, where = prm["name"], prm["in"]
        if where in ("path", "query") and prm.get("type") in PRIMITIVES:
            yield {"where": where, "field": name}, prm["type"]
        elif where == "body":
            body = prm.get("schema", {})
            if body.get("type") == "array" and body.get("items", {}).get("type") in PRIMITIVES:
                yield {"where": where, "field": name, "list": True}, body["items"]["type"]
            definition = body.get("$ref", "").split("/")[-1]
            for key, prop in spec.get("definitions", {}).get(definition, {}).get("properties", {}).items():
                if prop.get("type") in PRIMITIVES and not (words(key) & SECRETS):
                    yield {"where": where, "field": key}, prop["type"]


def _type_fits(candidate, typ):
    return candidate.typ == typ or (typ == "number" and candidate.typ == "integer")


def _resource(producer, static_only=False):
    path = producer.split(" ", 1)[1]
    if static_only:
        path = re.sub(r"\{[^}]*\}", "", path)
    return words(path)


def _same_service(producer, op_path):
    # Paths look like /api/v1/<service>/...; compare the <service> segment.
    return producer.split("/")[3:4] == op_path.split("/")[3:4]


# --------------------------------------------------------------------------- trace support
def trace_support(registry, target, operations):
    """For one overlay target: {producer: {column: votes}} from the lookups of the field.
    A producer gets votes if it is a GET without path parameters that can return values
    for a lookup (for a database lookup: its traces read the table)."""
    votes = {}
    if not registry or target not in registry["targets"]:
        return votes
    for rule in registry["targets"][target]["rules"].values():
        if rule["kind"] == "db":
            producers = registry["readers"].get(rule["table"], {})
        else:
            producers = L.producers_of_route(operations, rule["route"])
        for producer in producers:
            if producer in operations and producer.startswith("GET ") and "{" not in producer:
                column = rule["param"].lower()
                votes.setdefault(producer, {})
                votes[producer][column] = votes[producer].get(column, 0) + rule["n"]
    return votes


# --------------------------------------------------------------------------- selection
def select_values(spec, ops, pool, registry=None):
    """The ``http`` rule, or with a registry of lookups the ``trace`` rule.

    Returns {overlay target: binding}. A target can belong to several operations (object
    bodies share one definition), so the best candidate is kept across all of them."""
    operations = {o["key"] for o in ops}
    best = {}
    for op in ops:
        op_words = words(op["path"].split("{")[0])
        for field_ref, typ in request_fields(spec, op):
            target = S.target_of(spec, op, field_ref)
            if target is None:
                continue
            address, mode = target
            field = field_ref["field"]
            field_words = words(field)
            support = trace_support(registry, address, operations)
            for c in pool:
                if not _type_fits(c, typ):
                    continue
                shared = field_words & words(c.field)
                producer_support = support.get(c.producer, {})
                column_match = producer_support.get(c.field.lower(), 0)
                # In a trace-supported producer, a field that shares a word with the request
                # field is also accepted when no response field is named like the column.
                supported = column_match or (max(producer_support.values(), default=0) if shared else 0)
                if not shared and not supported:
                    continue
                resource = _resource(c.producer)
                rank = (
                    bool(column_match),                          # trace: producer reads the table, field named like the column
                    bool(supported),                             # trace: producer reads the table
                    supported,                                   # trace: how often the lookup was seen
                    c.field.lower() == field.lower(),            # 1. exact field name
                    len(shared - ID_OR_NAME), len(shared),       # 2. more shared words
                    len((field_words - ID_OR_NAME) & resource),  # 3. path names the field's resource
                    len(op_words & resource),                    # 4. path names the operation's resource
                    _same_service(c.producer, op["path"]),       # 5. same service
                    c.producer.startswith("GET "),               # 6. GET producer
                    "{" not in c.producer,                       # 7. no path parameters
                    -len(c.producer),                            # 8. shorter path
                    c.producer, c.field)                         # stable tie-break
                if address not in best or rank > best[address][0]:
                    best[address] = (rank, _binding(c, op, field, mode, "trace" if supported else "http"))
    return {address: binding for address, (_rank, binding) in best.items()}


def select_values_strong(spec, ops, pool):
    """The ``strong`` rule: GET producers only, path criteria before name criteria."""
    pool = [c for c in pool if c.producer.startswith("GET ")]
    best = {}
    for op in ops:
        op_words = words(op["path"].split("{")[0])
        for field_ref, typ in request_fields(spec, op):
            target = S.target_of(spec, op, field_ref)
            if target is None:
                continue
            address, mode = target
            field = field_ref["field"]
            field_words = words(field)
            for c in pool:
                if not _type_fits(c, typ):
                    continue
                shared = field_words & words(c.field)
                if not shared:
                    continue
                resource = _resource(c.producer, static_only=True)
                rank = (
                    len((field_words - ID_OR_NAME) & resource),  # 3. path names the field's resource
                    len(op_words & resource),                    # 4. path names the operation's resource
                    _same_service(c.producer, op["path"]),       # 5. same service
                    c.field.lower() == field.lower(),            # 1. exact field name
                    len(shared - ID_OR_NAME), len(shared),       # 2. more shared words
                    "{" not in c.producer,                       # 7. no path parameters
                    -len(c.producer),                            # 8. shorter path
                    c.producer, c.field)                         # stable tie-break
                if address not in best or rank > best[address][0]:
                    best[address] = (rank, _binding(c, op, field, mode, "http-strong"))
    return {address: binding for address, (_rank, binding) in best.items()}


def _binding(candidate, op, field, mode, rule):
    value = candidate.last if op["method"] == "DELETE" else candidate.first
    return {"mode": mode, "value": value, "producer": candidate.producer, "field": field,
            "source_field": candidate.field, "op": op["key"], "rule": rule}


# --------------------------------------------------------------------------- output
def write_overlay(path, bindings):
    """Write the chosen values as an OpenAPI Overlay 1.0.0 document. Path and query
    parameters get ``x-example`` (Swagger 2.0), body properties get ``example``."""
    actions = [{"target": target, "update": {b["mode"]: b["value"]},
                "description": "%s of %s: value of '%s' from %s (%s rule)" % (
                    b["field"], b["op"], b["source_field"], b["producer"], b["rule"])}
               for target, b in sorted(bindings.items())]
    with open(path, "w") as fh:
        json.dump({"overlay": "1.0.0", "info": {"title": "trace-derived examples", "version": "1"},
                   "actions": actions}, fh, indent=1)
    return len(actions)
