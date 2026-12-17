"""Step 2: use the traces to find which request fields the system looks up.

A "lookup" is when a service searches for something with a value from the
request, for example a station by its id. The test generator can't see this,
but the traces show it in two ways:

1. SQL statements. The trace keeps each statement (without the values):

       select ... from station station0_ where station0_.id=?

   A field called `stationIdForName` has the words station, id and name. They
   match table `station` and column `id`, so the field is looked up in
   `station.id`.

2. Calls to other services. The service passes the field's value on to
   another service, e.g. the value of `accountId` in
   `GET /securityConfigs/4d2a...`. That service then checks the value.

Each lookup found is a dict:
    where   "path", "query" or "body"
    field   name of the request field
    route   what was searched: the called route, or "DB:table(columns)"
    param   the value's name on the other side: the route parameter, or the
            column written as a JSON field name (station_name -> stationName)
    kind    "db" for SQL, "blocked" for the last-call guess, missing otherwise
SQL lookups also have service, table, cols, list and score.

find_lookups() collects the lookups of a whole learning run, and
build_registry() groups them by field. values.py uses the result.
"""
import collections
import json
import re
import urllib.parse

from . import spec as specs
from . import traces as tracefiles
from .names import GENERIC, camel, stem_tokens, tokens


# Trace detail level (thesis Section 5.3.3). With TABLE_ONLY = True, TraceSeed
# pretends the traces only name the table of a statement, not its columns (like
# the OpenTelemetry attribute db.collection.name).
TABLE_ONLY = False


def request_values(request):
    """(where, name, value) for each path and query value and each top-level body property."""
    out = []
    for where in ("path", "query"):
        for name, value in request.get(where, {}).items():
            out.append((where, name, value))
    if isinstance(request.get("body"), dict):
        for name, value in request["body"].items():
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                out.append(("body", name, value))
    return out


def unique(lookups):
    """Remove duplicate lookups and sort them, so the output does not depend on order."""
    return [json.loads(s) for s in sorted({json.dumps(d, sort_keys=True) for d in lookups})]


# ---------------------------------------------------------------- reading spans

def route_path(route):
    """SkyWalking endpoint name without the method: 'GET:/api/v1/x' -> '/api/v1/x'."""
    return route.split(":", 1)[-1]


def receiving_service(spans):
    """The service that received the request: the earliest entry span that has no parent in the trace."""
    span_ids = {(s.get("segmentId"), s.get("spanId")) for s in spans}
    for s in sorted(spans, key=lambda x: x.get("startTime", 0)):
        has_parent = any((ref.get("parentSegmentId"), ref.get("parentSpanId")) in span_ids
                         for ref in s.get("refs") or [])
        if s.get("type") == "Entry" and not has_parent:
            return s.get("serviceCode")
    return None


def outgoing_calls(spans, service):
    """HTTP calls that `service` made to other services (its HTTP exit spans)."""
    return [s for s in spans
            if s.get("type") == "Exit" and s.get("layer") == "Http" and s.get("serviceCode") == service]


def called_route(spans, call):
    """(service, route) that an HTTP exit span arrived at, or None if that side is not in the trace."""
    for s in spans:
        if s.get("type") != "Entry":
            continue
        for ref in s.get("refs") or []:
            if (ref.get("parentSegmentId") == call.get("segmentId")
                    and ref.get("parentSpanId") == call.get("spanId")):
                return s.get("serviceCode"), (s.get("endpointName") or "").split("?")[0]
    return None


def url_values(call):
    """Path segments and query values of the URL that an exit span called."""
    url = call.get("endpointName") or ""
    for tag in call.get("tags") or []:
        if tag.get("key") == "url":
            url = tag.get("value") or url
    parts = urllib.parse.urlsplit(url if "://" in url else "http://x" + url)
    segments = [urllib.parse.unquote(s) for s in parts.path.strip("/").split("/")]
    query = {k: v for k, vs in urllib.parse.parse_qs(parts.query).items() for v in vs}
    return segments, query


# ---------------------------------------------------------------- lookups through calls

def name_in_call(value, field, segments, route_segments, query):
    """If `value` was sent in the call, the name it had there, else None."""
    if value in segments:
        # A path segment: use the route's parameter name if there is one at that position.
        k = segments.index(value)
        if k < len(route_segments) and route_segments[k].startswith("{"):
            return route_segments[k][1:-1]
        return field
    name = None
    for key, query_value in query.items():
        if query_value == value:
            name = key
    return name


def lookups_in_calls(request, traces):
    """Fields whose value shows up in the URL of a call to another service."""
    found = []
    # Values shorter than 3 characters would match too many URLs by chance.
    fields = [(where, name, str(value)) for where, name, value in request_values(request)
              if len(str(value)) >= 3]
    for spans in traces:
        for call in outgoing_calls(spans, receiving_service(spans)):
            called = called_route(spans, call)
            if not called:
                continue
            callee, route = called
            route_segments = route_path(route).strip("/").split("/")
            segments, query = url_values(call)
            for where, name, value in fields:
                param = name_in_call(value, name, segments, route_segments, query)
                if param:
                    found.append({"where": where, "field": name, "callee": callee, "route": route, "param": param})
    return unique(found)


def lookups_at_last_call(request, traces, skip_fields=()):
    """A guess for values the traces don't show, such as fields in a POST body.

    The last call the receiving service made is probably where the request
    was stopped. Fields whose name shares a word with that route or its
    service are taken to be looked up there.
    """
    found = []
    for spans in traces:
        calls = outgoing_calls(spans, receiving_service(spans))
        if not calls:
            continue
        last = max(calls, key=lambda s: s.get("startTime", 0))
        called = called_route(spans, last)
        if not called:
            continue
        callee, route = called
        route_words = (tokens(route_path(route).replace("/", " ").replace("_", " "))
                       | tokens(callee.replace("-", " "))) - GENERIC
        for where, name, value in request_values(request):
            if name in skip_fields:
                continue
            if (tokens(name) - GENERIC) & route_words:
                found.append({"where": where, "field": name, "callee": callee, "route": route, "param": name,
                              "kind": "blocked"})
    return unique(found)


def field_matches_route(lookup):
    """True if the field name shares a word with the called route
    (accountId and /securityConfigs/{accountId}). Call lookups are only kept then."""
    route_words = tokens(route_path(lookup["route"]).replace("/", " ")) - GENERIC
    return bool((tokens(lookup["field"]) - GENERIC) & route_words)


def producers_of_route(operations, route):
    """Operations that may return values for a called route.

    These are GET and POST operations under the same API prefix
    (/api/v1/<service>), plus the parent list of the route
    (/contacts/{id} -> GET /contacts). GET first, then fewer path parameters.
    """
    path = route_path(route)
    prefix = "/" + "/".join(path.strip("/").split("/")[:3])
    candidates = set()
    for key in operations:
        method, op_path = key.split(" ", 1)
        # Train Ticket's "welcome" endpoints only return a greeting.
        if method in ("GET", "POST") and op_path.startswith(prefix) and "welcome" not in op_path and op_path != path:
            candidates.add(key)
    segments = path.rstrip("/").split("/")
    if segments and segments[-1].startswith("{"):
        candidates.add("GET " + "/".join(segments[:-1]))
    return sorted(candidates, key=lambda k: (not k.startswith("GET"), k.count("{"), k))


# ---------------------------------------------------------------- lookups in the database

Statement = collections.namedtuple("Statement", "tables columns n_in is_select")

TABLE_RE = re.compile(r"\b(?:from|join|update|into)\s+(\w+)", re.I)
WHERE_RE = re.compile(r"\bwhere\b(.*)$", re.I | re.S)
# "t.station_id =", "id in", "deleted is"
CONDITION_RE = re.compile(r"(?:(\w+)\.)?(\w+)\s*(?:=|\bin\b|\bis\b)", re.I)
# "(number, type) = (?, ?)"
COMPOSITE_RE = re.compile(r"\(([\w.,\s]+)\)\s*=\s*\(")
# "in (?, ?, ?)"
IN_LIST_RE = re.compile(r"\bin\s*\(([?,\s]+)\)", re.I)


def sql_statements(spans):
    """(service, SQL) for every database span that recorded its statement."""
    for s in spans:
        if s.get("layer") != "Database":
            continue
        for tag in s.get("tags") or []:
            if tag.get("key") == "db.statement" and tag.get("value"):
                yield s.get("serviceCode"), tag["value"]


def parse_statement(sql):
    """The tables, the columns in the where clause, the number of '?' in an
    'in (...)' list (None if there is none) and whether it is a SELECT."""
    tables = [m.group(1) for m in TABLE_RE.finditer(sql)]
    columns, n_in = [], None
    where = WHERE_RE.search(sql)
    if where:
        clause = where.group(1)
        for _alias, column in CONDITION_RE.findall(clause):
            if column.lower() not in ("and", "or", "not", "null"):
                columns.append(column)
        composite = COMPOSITE_RE.search(clause)
        if composite:
            columns += [c.strip().split(".")[-1] for c in composite.group(1).split(",")]
        in_list = IN_LIST_RE.search(clause)
        if in_list:
            n_in = in_list.group(1).count("?")
    return Statement(tables, columns, n_in, sql.lstrip().lower().startswith("select"))


def database_searches(spans):
    """(service, table, columns, n_in) for every statement that searches a table."""
    out = set()
    for service, sql in sql_statements(spans):
        st = parse_statement(sql)
        if TABLE_ONLY and st.tables and st.is_select:
            out.add((service, st.tables[0], (), None))
        elif st.tables and st.columns:
            out.add((service, st.tables[0], tuple(sorted(set(st.columns))), st.n_in))
    return out


def tables_read(spans):
    """Tables that SELECT statements in the trace read from."""
    out = set()
    for _service, sql in sql_statements(spans):
        st = parse_statement(sql)
        if st.is_select and st.tables:
            out.add(st.tables[0])
    return out


def lookups_in_database(request, traces):
    """Fields whose name matches a table (and column) that the request's SQL searched.

    Each field and statement get a score:
      +2  the field names the table     (stationId ~ station)
      +1  the field names a column      (stationId ~ id, or both contain "id")
      +1  a list body has as many items as the 'in (?, ?, ...)' has '?'
    A score of 2 or more is a lookup.
    """
    found = []
    fields = [(where, name) for where, name, _value in request_values(request)]
    body = request.get("body")
    list_name = request.get("body_name") if isinstance(body, list) else None
    if list_name:
        fields.append(("body", list_name))

    for spans in traces:
        for service, table, columns, n_in in database_searches(spans):
            table_words = stem_tokens(table) - GENERIC
            column_words = set().union(*[stem_tokens(c) for c in columns])
            for where, name in fields:
                name_words = stem_tokens(name)
                resource_words = name_words - GENERIC - {"list"}
                if not resource_words:
                    continue
                is_list = bool(list_name) and name == list_name

                score = 0
                if resource_words & table_words:
                    score += 2
                if resource_words & column_words or ("id" in name_words and "id" in column_words):
                    score += 1
                if is_list and n_in is not None and n_in == len(body):
                    score += 1
                if score < 2 or not resource_words & (table_words | column_words):
                    continue

                if not columns:
                    param = name                # column unknown: use the field's own name
                elif len(columns) > 1 and not is_list:
                    param = name                # composite key, e.g. (number, type) for tripId
                else:
                    param = camel(columns[0])   # the response field named like the column
                found.append({"where": where, "field": name, "kind": "db", "service": service, "table": table,
                              "cols": list(columns), "param": param, "list": is_list, "score": score,
                              "route": "DB:%s(%s)" % (table, ",".join(columns))})
    return unique(found)


# ---------------------------------------------------------------- the whole learning run

def is_success(exchange):
    """HTTP 2xx, and no failure in a "status" field of the JSON body.

    Train Ticket answers {"status": 1, ...} on success and 0 on failure, often with HTTP 200.
    """
    if not (200 <= exchange["status"] < 300):
        return False
    try:
        body = json.loads(exchange["resp"])
    except ValueError:
        return True
    return not (isinstance(body, dict) and "status" in body and body["status"] not in (1, True, 200))


def find_lookups(requests_path, traces_path, spec, ops, gateway_service=None):
    """All lookups in a learning run, and which GET operations read which table."""
    requests, traces_per_request = tracefiles.match_traces(requests_path, traces_path, gateway_service)
    lookups = []
    readers = collections.Counter()    # (table, GET operation) -> times seen
    for exchange, traces in zip(requests, traces_per_request):
        op = specs.find_operation(ops, exchange["method"], exchange["path"])
        if not op or not traces:
            continue

        # A successful GET without path parameters that reads a table can supply values from it.
        if exchange["method"] == "GET" and "{" not in op["path"] and is_success(exchange):
            for spans in traces:
                for table in tables_read(spans):
                    readers[(table, op["key"])] += 1

        request = specs.recorded_values(op, exchange)
        found = [d for d in lookups_in_calls(request, traces) if field_matches_route(d)]
        already = {d["field"] for d in found}
        found += [d for d in lookups_at_last_call(request, traces, already)
                  if d["where"] == "body" and field_matches_route(d)]
        found += lookups_in_database(request, traces)

        for lookup in found:
            target = specs.overlay_target(spec, op, lookup)
            if target:
                lookups.append(dict(lookup, op=op["key"], target=target[0], mode=target[1]))

    return {"requests": len(requests), "with_traces": sum(1 for t in traces_per_request if t),
            "lookups": lookups, "readers": readers}


def build_registry(found):
    """Group the lookups by overlay target.

    Returns
      {"targets": {target: {"mode", "op", "field",
                            "lookups": {"route|param": {kind, route, param, table, list, where, seen}}}},
       "readers": {table: {GET operation: times seen}}}
    """
    registry = {"targets": {}, "readers": {}}
    for d in found["lookups"]:
        target = registry["targets"].setdefault(
            d["target"], {"mode": d["mode"], "op": d["op"], "field": d["field"], "lookups": {}})
        key = "%s|%s" % (d["route"], d["param"])
        lookup = target["lookups"].setdefault(
            key, {k: d.get(k) for k in ("kind", "route", "param", "table", "list", "where")})
        lookup["seen"] = lookup.get("seen", 0) + 1
    for (table, op_key), n in found["readers"].items():
        tables = registry["readers"].setdefault(table, {})
        tables[op_key] = tables.get(op_key, 0) + n
    return registry
