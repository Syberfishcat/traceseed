"""Step 2: find out from the traces which request fields the system looks up, and where.

A *lookup* is a search that a service makes with the value of a request field, for
example a search for a station by its name. A black-box test generator cannot see lookups,
but the traces of its requests show them in two ways:

1. **Database spans.** The tracing agent records each SQL statement, without the
   parameter values. The statement still names the table and the columns it searches::

       select ... from station station0_ where station0_.id=?

   If a request field is called ``stationIdForName``, its words (station, id, name) match
   the table ``station`` and the column ``id``, so the field is looked up in ``station.id``.

2. **Calls to other services.** The service that received the request calls another
   service and the value of a request field appears in the URL of that call, e.g. the
   value of ``accountId`` in ``GET /securityConfigs/4d2a...``. The called route then
   checks the value.

The result is a *registry*: for every request field, the lookups found for it, and for
every database table, the GET operations whose traces read it. ``values.py`` uses the
registry to choose values.
"""
import collections
import json
import re
import urllib.parse

from . import spec as S
from . import traces as T


# --------------------------------------------------------------------------- names
# Words that say nothing about which resource a name refers to.
GENERIC = {"id", "api", "v1", "v2", "service"}


def tokens(name):
    """Lower-case words of a name: 'stationIdForName' -> {'station', 'id', 'for', 'name'}."""
    return {t.lower() for t in re.findall(r"[A-Za-z][a-z]*|[0-9]+", str(name)) if len(t) > 1}


def stem_tokens(name):
    """Like tokens(), with snake_case split and a plural 's' removed: 'stations' -> 'station'."""
    out = set()
    for t in tokens(str(name).replace("_", " ")):
        out.add(t[:-1] if t.endswith("s") and len(t) > 3 else t)
    return out


def camel(column):
    """Database column to JSON field name: 'station_name' -> 'stationName'."""
    parts = column.split("_")
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])


def scalar_fields(request):
    """(where, field name, value) for path and query parameters and top-level body properties."""
    out = []
    for where in ("path", "query"):
        for name, value in request.get(where, {}).items():
            out.append((where, name, value))
    if isinstance(request.get("body"), dict):
        for name, value in request["body"].items():
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                out.append(("body", name, value))
    return out


# --------------------------------------------------------------------------- spans
def called_route(spans, exit_span):
    """(service, route template) of the entry span that an HTTP exit span led to, or None."""
    for s in spans:
        if s.get("type") != "Entry":
            continue
        for ref in s.get("refs") or []:
            if (ref.get("parentSegmentId") == exit_span.get("segmentId")
                    and ref.get("parentSpanId") == exit_span.get("spanId")):
                return s.get("serviceCode"), (s.get("endpointName") or "").split("?")[0]
    return None


def url_values(exit_span):
    """Path segments and query values of the concrete URL that an exit span called."""
    url = exit_span.get("endpointName") or ""
    for tag in exit_span.get("tags") or []:
        if tag.get("key") == "url":
            url = tag.get("value") or url
    u = urllib.parse.urlsplit(url if "://" in url else "http://x" + url)
    segments = [urllib.parse.unquote(x) for x in u.path.strip("/").split("/")]
    query = {k: v for k, vs in urllib.parse.parse_qs(u.query).items() for v in vs}
    return segments, query


def receiving_service(spans):
    """The service that received the request: the earliest entry span without a parent in the trace."""
    span_ids = {(s.get("segmentId"), s.get("spanId")) for s in spans}
    for s in sorted(spans, key=lambda x: x.get("startTime", 0)):
        has_parent = any((r.get("parentSegmentId"), r.get("parentSpanId")) in span_ids for r in s.get("refs") or [])
        if s.get("type") == "Entry" and not has_parent:
            return s.get("serviceCode")
    return None


def _unique(lookups):
    """Remove duplicates, in a stable order."""
    return [json.loads(u) for u in sorted({json.dumps(d, sort_keys=True) for d in lookups})]


# --------------------------------------------------------------------------- lookups by HTTP calls
def lookups_in_calls(request, traces):
    """Fields whose value appears in the URL of a call that the receiving service makes."""
    found = []
    fields = [(where, name, str(value)) for where, name, value in scalar_fields(request) if len(str(value)) >= 3]
    for spans in traces:
        receiver = receiving_service(spans)
        for exit_span in spans:
            if (exit_span.get("type") != "Exit" or exit_span.get("layer") != "Http"
                    or exit_span.get("serviceCode") != receiver):
                continue
            called = called_route(spans, exit_span)
            if not called:
                continue
            callee, route = called
            route_segments = route.split(":", 1)[-1].strip("/").split("/")
            segments, query = url_values(exit_span)
            for where, name, value in fields:
                param = None
                if value in segments:
                    # The value is a path segment: name it after the route's parameter, if any.
                    k = segments.index(value)
                    if k < len(route_segments) and route_segments[k].startswith("{"):
                        param = route_segments[k][1:-1]
                    else:
                        param = name
                else:
                    for key, query_value in query.items():
                        if query_value == value:
                            param = key
                if param:
                    found.append({"where": where, "field": name, "callee": callee, "route": route, "param": param})
    return _unique(found)


def lookups_at_last_call(request, traces, known_fields=()):
    """Fallback for values that traces do not show (e.g. in a POST body): the last call that
    the receiving service made is where the request stopped. Fields whose name shares a word
    with that route or its service are taken to be looked up there."""
    found = []
    for spans in traces:
        receiver = receiving_service(spans)
        calls = [e for e in spans if e.get("type") == "Exit" and e.get("layer") == "Http"
                 and e.get("serviceCode") == receiver]
        if not calls:
            continue
        last = max(calls, key=lambda e: e.get("startTime", 0))
        called = called_route(spans, last)
        if not called:
            continue
        callee, route = called
        route_words = (tokens(route.split(":", 1)[-1].replace("/", " ").replace("_", " "))
                       | tokens(callee.replace("-", " "))) - GENERIC
        for where, name, value in scalar_fields(request):
            if name in known_fields:
                continue
            if (tokens(name) - GENERIC) & route_words:
                found.append({"where": where, "field": name, "callee": callee, "route": route, "param": name,
                              "kind": "blocked"})
    return _unique(found)


def field_names_route(lookup):
    """True if the field name shares a word with the called route (e.g. accountId and
    /securityConfigs/{accountId}). Lookups through HTTP calls are kept only then."""
    route_words = tokens(lookup["route"].split(":", 1)[-1].replace("/", " ")) - GENERIC
    return bool((tokens(lookup["field"]) - GENERIC) & route_words)


def producers_of_route(operations, route):
    """Operations of the called service's API that can return values for a route: GET or
    POST operations under the same API prefix, and the parent collection of the route
    (/contacts/{id} -> /contacts). GET first, fewer path parameters first."""
    path = route.split(":", 1)[-1]
    prefix = "/" + "/".join(path.strip("/").split("/")[:3])
    candidates = set()
    for key in operations:
        method, op_path = key.split(" ", 1)
        if method in ("GET", "POST") and op_path.startswith(prefix) and "welcome" not in op_path and op_path != path:
            candidates.add(key)
    segments = path.rstrip("/").split("/")
    if segments and segments[-1].startswith("{"):
        candidates.add("GET " + "/".join(segments[:-1]))
    return sorted(candidates, key=lambda k: (not k.startswith("GET"), k.count("{"), k))


# --------------------------------------------------------------------------- lookups in the database
_TABLE = re.compile(r"\b(?:from|join|update|into)\s+(\w+)", re.I)
_WHERE = re.compile(r"\bwhere\b(.*)$", re.I | re.S)

# Trace detail level (thesis Section 5.3.3). With TABLE_ONLY = True, the traces are assumed
# to carry only the operation and the table name of a statement (as in the OpenTelemetry
# attribute db.collection.name), not its columns.
TABLE_ONLY = False


def sql_statements(spans):
    """(service, statement) for every database span with a recorded statement."""
    for s in spans:
        if s.get("layer") != "Database":
            continue
        for tag in s.get("tags") or []:
            if tag.get("key") == "db.statement" and tag.get("value"):
                yield s.get("serviceCode"), tag["value"]


def parse_statement(statement):
    """Tables, columns of the where clause, number of '?' in an 'in (...)' clause (or None),
    and whether it is a SELECT."""
    tables = [m.group(1) for m in _TABLE.finditer(statement)]
    where = _WHERE.search(statement)
    columns, n_in = [], None
    if where:
        clause = where.group(1)
        for _alias, column in re.findall(r"(?:(\w+)\.)?(\w+)\s*(?:=|\bin\b|\bis\b)", clause, re.I):
            if column.lower() not in ("and", "or", "not", "null"):
                columns.append(column)
        composite = re.search(r"\(([\w.,\s]+)\)\s*=\s*\(", clause)    # (number, type) = (?, ?)
        if composite:
            columns += [x.strip().split(".")[-1] for x in composite.group(1).split(",")]
        in_clause = re.search(r"\bin\s*\(([?,\s]+)\)", clause, re.I)
        if in_clause:
            n_in = in_clause.group(1).count("?")
    return tables, columns, n_in, statement.lstrip().lower().startswith("select")


def database_searches(spans):
    """(service, table, columns, n_in) for every statement that searches a table."""
    out = set()
    for service, statement in sql_statements(spans):
        tables, columns, n_in, is_select = parse_statement(statement)
        if TABLE_ONLY and tables and is_select:
            out.add((service, tables[0], (), None))
        elif tables and columns:
            out.add((service, tables[0], tuple(sorted(set(columns))), n_in))
    return out


def tables_read(spans):
    """Tables that SELECT statements in the trace read."""
    out = set()
    for _service, statement in sql_statements(spans):
        tables, _, _, is_select = parse_statement(statement)
        if is_select and tables:
            out.add(tables[0])
    return out


def lookups_in_database(request, traces):
    """Fields whose name matches a table that the request's traces searched.

    The match is scored by words: +2 if the field names the table (stationId, station),
    +1 if it names a searched column (or both have 'id'), +1 if a list body has as many
    items as an 'in (...)' clause has placeholders. A score of 2 or more is a lookup."""
    found = []
    fields = [(where, name) for where, name, _value in scalar_fields(request)]
    list_body = isinstance(request.get("body"), list) and request.get("body_name")
    for spans in traces:
        for service, table, columns, n_in in database_searches(spans):
            table_words = stem_tokens(table) - GENERIC
            column_words = set().union(*[stem_tokens(c) for c in columns])
            candidates = list(fields) + ([("body", request["body_name"])] if list_body else [])
            for where, name in candidates:
                name_words = stem_tokens(name)
                resource_words = name_words - GENERIC - {"list"}
                is_list = list_body and name == request["body_name"]
                if not resource_words:
                    continue
                score = 0
                if resource_words & table_words:
                    score += 2
                if resource_words & column_words or (name_words & {"id"} and "id" in column_words):
                    score += 1
                if is_list and n_in is not None and n_in == len(request["body"]):
                    score += 1
                if score >= 2 and resource_words & (table_words | column_words):
                    if not columns:
                        param = name                # column unknown: use the field's own name
                    elif len(columns) > 1 and not is_list:
                        param = name                # composite key, e.g. (number, type) for tripId
                    else:
                        param = camel(columns[0])   # the response field named like the column
                    found.append({"where": where, "field": name, "kind": "db", "service": service, "table": table,
                                  "cols": list(columns), "param": param, "list": bool(is_list), "score": score,
                                  "route": "DB:%s(%s)" % (table, ",".join(columns))})
    return _unique(found)


# --------------------------------------------------------------------------- the learning run
def is_success(exchange):
    """HTTP 2xx and no failure value in a 'status' field of the JSON body."""
    if not (200 <= exchange["status"] < 300):
        return False
    try:
        body = json.loads(exchange["resp"])
    except ValueError:
        return True
    return not (isinstance(body, dict) and "status" in body and body["status"] not in (1, True, 200))


def find_lookups(requests_path, traces_path, spec, ops, gateway_service=None):
    """Lookups of all recorded requests, and which GET operations read which table."""
    requests, traces_per_request = T.attribute(requests_path, traces_path, gateway_service)
    lookups, readers = [], collections.Counter()
    for exchange, traces in zip(requests, traces_per_request):
        op = S.match_op(ops, exchange["method"], exchange["path"])
        if not op or not traces:
            continue
        # A successful GET without path parameters that reads a table can supply values for it.
        if exchange["method"] == "GET" and "{" not in op["path"] and is_success(exchange):
            for spans in traces:
                for table in tables_read(spans):
                    readers[(table, op["key"])] += 1
        request = S.request_fields(op, exchange)
        found = [d for d in lookups_in_calls(request, traces) if field_names_route(d)]
        found += [d for d in lookups_at_last_call(request, traces, {d["field"] for d in found})
                  if d["where"] == "body" and field_names_route(d)]
        found += lookups_in_database(request, traces)
        for lookup in found:
            target = S.target_of(spec, op, lookup)
            if target:
                lookups.append(dict(lookup, op=op["key"], target=target[0], mode=target[1]))
    return {"requests": len(requests), "attributed": sum(1 for t in traces_per_request if t),
            "lookups": lookups, "readers": readers}


def build_registry(found):
    """Group the lookups by overlay target, counting how often each was seen."""
    registry = {"targets": {}, "readers": {}}
    for d in found["lookups"]:
        target = registry["targets"].setdefault(
            d["target"], {"mode": d["mode"], "op": d["op"], "field": d["field"], "rules": {}})
        rule = target["rules"].setdefault(
            "%s|%s" % (d["route"], d["param"]), {k: d.get(k) for k in ("kind", "route", "param", "table", "list", "where")})
        rule["n"] = rule.get("n", 0) + 1
    for (table, op_key), n in found["readers"].items():
        registry["readers"].setdefault(table, {})
        registry["readers"][table][op_key] = registry["readers"][table].get(op_key, 0) + n
    return registry
