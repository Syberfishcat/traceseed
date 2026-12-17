"""Step 3: pick one existing value for each request field, and write the overlay.

Where values come from: every scalar in a successful response of the learning
run, and of `traceseed reads` if given (those win). Each such value is a
*candidate*. It remembers which operation returned it and in which JSON
field, for example: GET /stations, field "id", value "st-001".

A candidate can fill a request field if their names share a word
(`stationId` and `id`). Usually several candidates fit, and a rule picks one.
The three rules are the three versions compared in the thesis:

  http    compare names only (HTTP_ORDER below)
  strong  only values from GET responses, and the path counts before the
          field name (STRONG_ORDER below)
  trace   like http, but first prefer candidates that the traces support
          (see trace_votes)
"""
from dataclasses import dataclass
import json
import re

from . import lookups
from . import spec as specs
from .names import words

PRIMITIVES = {"string", "integer", "number", "boolean"}
ENVELOPE = {"msg", "message", "status", "success", "error", "timestamp"}   # response wrapper fields
SECRETS = {"token", "password", "authorization", "secret", "bearer"}       # never used as values
ID_OR_NAME = {"id", "name"}   # too common to count as a real match on their own


# ---------------------------------------------------------------- candidates

@dataclass
class Candidate:
    source: str    # operation that returned the value, e.g. "GET /api/v1/stationservice/stations"
    field: str     # JSON field the value was in
    type: str      # "string", "integer", "number" or "boolean"
    first: object  # first value seen
    last: object   # last value seen (used for DELETE, so it doesn't remove the value other requests use)


def json_type(value):
    return {str: "string", bool: "boolean", int: "integer", float: "number"}[type(value)]


def is_skipped(key):
    """Response keys we don't take values from: wrapper fields and secrets."""
    return bool(words(key) & SECRETS) or key.lower() in ENVELOPE


def response_values(obj, name=""):
    """(field name, value) for every scalar in a JSON response, at any depth.

    Only the first 50 items of a list are used. Strings longer than 150
    characters are skipped.
    """
    if isinstance(obj, list):
        for item in obj[:50]:
            yield from response_values(item, name)
    elif isinstance(obj, dict):
        # Some ids are split into a small object, e.g. {"type": "G", "number": "1234"} -> "G1234".
        small = 1 < len(obj) <= 3 and all(type(v) in (str, int) for v in obj.values())
        if name and small and not any(is_skipped(k) for k in obj):
            yield name, "".join(str(v) for v in obj.values())
        for key, value in obj.items():
            if not is_skipped(key):
                yield from response_values(value, key)
    elif name and obj is not None and (not isinstance(obj, str) or 0 < len(obj) <= 150):
        yield name, obj


def collect_candidates(ops, exchanges):
    """Candidates from the successful responses of a list of recorded exchanges."""
    found = {}   # (source, field, type) -> Candidate
    for exchange in exchanges:
        if not lookups.is_success(exchange):
            continue
        op = specs.find_operation(ops, exchange["method"], exchange["path"])
        if op is None:
            continue
        try:
            body = json.loads(exchange["resp"])
        except ValueError:
            continue
        if isinstance(body, dict) and "data" in body and "status" in body:
            body = body["data"]    # unwrap {"status": 1, "msg": ..., "data": ...}
        # A bare value has no field name, so name it after the last part of the path.
        root_name = "" if isinstance(body, dict) else op["path"].rstrip("/").split("/")[-1].strip("{}")
        for field, value in response_values(body, root_name):
            if isinstance(value, str) and (len(value) > 150 or value.startswith("eyJ")):
                continue           # long texts and JSON web tokens
            key = (op["key"], field, json_type(value))
            if key in found:
                found[key].last = value
            else:
                found[key] = Candidate(*key, first=value, last=value)
    return list(found.values())


def candidate_pool(ops, learning_run, fresh_reads=()):
    """Candidates from the learning run. Fresh reads replace them where both have one."""
    pool = {}
    for c in collect_candidates(ops, learning_run) + collect_candidates(ops, fresh_reads):
        pool[(c.source, c.field, c.type)] = c
    return list(pool.values())


# ---------------------------------------------------------------- request fields

def fillable_fields(spec, op):
    """Request fields of an operation that can get an example, with their type:
    scalar path and query parameters, a body that is a list of scalars, and
    scalar properties of an object body."""
    for param in op["spec"].get("parameters", []):
        name, where = param["name"], param["in"]
        if where in ("path", "query") and param.get("type") in PRIMITIVES:
            yield {"where": where, "field": name}, param["type"]
        elif where == "body":
            body = param.get("schema", {})
            if body.get("type") == "array" and body.get("items", {}).get("type") in PRIMITIVES:
                yield {"where": where, "field": name, "list": True}, body["items"]["type"]
            definition = body.get("$ref", "").split("/")[-1]
            for key, prop in spec.get("definitions", {}).get(definition, {}).get("properties", {}).items():
                if prop.get("type") in PRIMITIVES and not (words(key) & SECRETS):
                    yield {"where": where, "field": key}, prop["type"]


def fields_to_fill(spec, ops):
    """(op, overlay target, key to set, field name, type) for every field that can get an example."""
    for op in ops:
        for field, typ in fillable_fields(spec, op):
            target = specs.overlay_target(spec, op, field)
            if target is not None:
                address, mode = target
                yield op, address, mode, field["field"], typ


# ---------------------------------------------------------------- ranking

# The criteria below are compared in this order, and larger wins.
HTTP_ORDER = [
    "exact_name",            # the response field has exactly the request field's name
    "shared_specific",       # more shared words, not counting "id" and "name"
    "shared",                # more shared words
    "path_names_field",      # the source's path names the field's resource (/stations for stationId)
    "path_names_request",    # the source's path names the requested operation's resource
    "same_service",          # the source is in the same service
    "is_get",                # the source is a GET
    "no_path_params",        # the source has no path parameters
    "short_path",            # the source has a shorter path
]
STRONG_ORDER = [
    "path_names_field", "path_names_request", "same_service",
    "exact_name", "shared_specific", "shared",
    "no_path_params", "short_path",
]


def same_service(source, op_path):
    """Paths look like /api/v1/<service>/...: compare the <service> part."""
    return source.split("/")[3:4] == op_path.split("/")[3:4]


def criteria(c, field, field_words, op, strip_path_params=False):
    """The name-based criteria of HTTP_ORDER for one candidate."""
    shared = field_words & words(c.field)
    source_path = c.source.split(" ", 1)[1]
    if strip_path_params:
        source_path = re.sub(r"\{[^}]*\}", "", source_path)
    resource = words(source_path)
    request_words = words(op["path"].split("{")[0])
    return {
        "exact_name": c.field.lower() == field.lower(),
        "shared_specific": len(shared - ID_OR_NAME),
        "shared": len(shared),
        "path_names_field": len((field_words - ID_OR_NAME) & resource),
        "path_names_request": len(request_words & resource),
        "same_service": same_service(c.source, op["path"]),
        "is_get": c.source.startswith("GET "),
        "no_path_params": "{" not in c.source,
        "short_path": -len(c.source),
    }


def type_fits(candidate, typ):
    return candidate.type == typ or (typ == "number" and candidate.type == "integer")


def trace_votes(registry, target, operations):
    """How strongly the traces support each source for one request field.

    Returns {source operation: {column: votes}}. A source gets votes for each
    lookup of the field it could answer: for an SQL lookup, its own traces read
    the same table; for a call lookup, it belongs to the called route
    (lookups.producers_of_route). Only GET operations without path parameters
    count. Votes are how often the lookup was seen.
    """
    votes = {}
    if not registry or target not in registry["targets"]:
        return votes
    for lookup in registry["targets"][target]["lookups"].values():
        if lookup["kind"] == "db":
            sources = registry["readers"].get(lookup["table"], {})
        else:
            sources = lookups.producers_of_route(operations, lookup["route"])
        for source in sources:
            if source in operations and source.startswith("GET ") and "{" not in source:
                column = lookup["param"].lower()
                votes.setdefault(source, {})
                votes[source][column] = votes[source].get(column, 0) + lookup["seen"]
    return votes


# ---------------------------------------------------------------- the three rules

def select_values(spec, ops, pool, registry=None):
    """The `http` rule, or the `trace` rule if a registry of lookups is given.

    Returns {overlay target: binding}. Object bodies share definitions, so one
    target can belong to several operations; the best candidate over all of
    them is kept.
    """
    operations = {o["key"] for o in ops}
    best = {}   # overlay target -> (rank, binding)
    for op, target, mode, field, typ in fields_to_fill(spec, ops):
        field_words = words(field)
        votes = trace_votes(registry, target, operations)
        for c in pool:
            if not type_fits(c, typ):
                continue
            shared = field_words & words(c.field)
            source_votes = votes.get(c.source, {})
            # Votes for the response field named like the searched column ...
            column_votes = source_votes.get(c.field.lower(), 0)
            # ... or, if the names share a word, any votes for this source.
            supported = column_votes or (max(source_votes.values(), default=0) if shared else 0)
            if not shared and not supported:
                continue
            k = criteria(c, field, field_words, op)
            rank = ((bool(column_votes), bool(supported), supported)
                    + tuple(k[name] for name in HTTP_ORDER)
                    + (c.source, c.field))      # stable tie-break
            if target not in best or rank > best[target][0]:
                best[target] = (rank, make_binding(c, op, field, mode, "trace" if supported else "http"))
    return {target: binding for target, (_rank, binding) in best.items()}


def select_values_strong(spec, ops, pool):
    """The `strong` rule: GET sources only, path criteria before name criteria."""
    pool = [c for c in pool if c.source.startswith("GET ")]
    best = {}
    for op, target, mode, field, typ in fields_to_fill(spec, ops):
        field_words = words(field)
        for c in pool:
            if not type_fits(c, typ) or not field_words & words(c.field):
                continue
            k = criteria(c, field, field_words, op, strip_path_params=True)
            rank = tuple(k[name] for name in STRONG_ORDER) + (c.source, c.field)
            if target not in best or rank > best[target][0]:
                best[target] = (rank, make_binding(c, op, field, mode, "http-strong"))
    return {target: binding for target, (_rank, binding) in best.items()}


def make_binding(c, op, field, mode, rule):
    """The chosen value for one field, and where it came from."""
    value = c.last if op["method"] == "DELETE" else c.first
    return {"mode": mode, "value": value, "producer": c.source, "field": field,
            "source_field": c.field, "op": op["key"], "rule": rule}


# ---------------------------------------------------------------- output

def write_overlay(path, bindings):
    """Write the chosen values as an OpenAPI Overlay 1.0.0 file.

    Path and query parameters get `x-example` (Swagger 2.0), body properties get `example`.
    """
    actions = []
    for target, b in sorted(bindings.items()):
        actions.append({
            "target": target,
            "update": {b["mode"]: b["value"]},
            "description": "%s of %s: value of '%s' from %s (%s rule)" % (
                b["field"], b["op"], b["source_field"], b["producer"], b["rule"]),
        })
    with open(path, "w") as fh:
        json.dump({"overlay": "1.0.0", "info": {"title": "trace-derived examples", "version": "1"},
                   "actions": actions}, fh, indent=1)
    return len(actions)
