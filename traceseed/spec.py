"""Reading the API specification (Swagger 2.0).

An operation is a dict:
    key          "GET /api/v1/stationservice/stations/{id}"
    method       "GET"
    path         "/api/v1/stationservice/stations/{id}"
    regex        matches concrete paths of this operation
    path_params  names of the path parameters, e.g. ["id"]
    spec         the operation's part of the specification (parameters, ...)
"""
import json
import re
import urllib.parse


def operations(spec):
    """All operations in the specification."""
    ops = []
    for path, methods in spec["paths"].items():
        # "/stations/{id}" -> "^/stations/[^/]+$"
        regex = re.compile("^" + re.sub(r"\\{[^}]+\\}", "[^/]+", re.escape(path)) + "$")
        path_params = re.findall(r"{([^}]+)}", path)
        for method, details in methods.items():
            ops.append({"key": "%s %s" % (method.upper(), path), "method": method.upper(), "path": path,
                        "regex": regex, "path_params": path_params, "spec": details})
    return ops


def find_operation(ops, method, path):
    """The operation that a recorded request belongs to, or None."""
    path = path.split("?")[0]
    best = None
    for op in ops:
        if op["method"] != method or not op["regex"].match(path):
            continue
        # Kept exactly as in the thesis experiment. In practice: a path without
        # parameters wins, otherwise the last matching operation does.
        if (best is None or path.count("{") < best["path"].count("{")
                or len(op["path_params"]) < len(best["path_params"])):
            best = op
    return best


def recorded_values(op, exchange):
    """The values a recorded request sent, named as in the specification.

    Returns {"path": {...}, "query": {...}, "body": parsed JSON or None}, plus
    "body_name" (the name of the body parameter) if the operation has a body.
    """
    url = urllib.parse.urlsplit(exchange["path"])
    template = op["path"].strip("/").split("/")
    segments = [urllib.parse.unquote(s) for s in url.path.strip("/").split("/")]
    path = {t[1:-1]: s for t, s in zip(template, segments) if t.startswith("{")}
    query = {k: v for k, vs in urllib.parse.parse_qs(url.query).items() for v in vs}
    try:
        body = json.loads(exchange["req"]) if exchange["req"] else None
    except ValueError:
        body = None
    out = {"path": path, "query": query, "body": body}
    for param in op["spec"].get("parameters", []):
        if param.get("in") == "body":
            out["body_name"] = param.get("name")
    return out


def overlay_target(spec, op, field):
    """Where in the specification an example for a request field goes.

    `field` is a dict with "where" ("path", "query" or "body"), "field" (the
    name) and, for a body that is a list, "list": True.

    Returns (JSONPath of the target, key to set) or None. Only top-level fields
    can get an example:
      path/query parameter -> the parameter,               key "x-example"
      list body            -> the item schema of the body, key "example"
      object body          -> the property in definitions, key "example"
    """
    params = op["spec"].get("parameters", [])
    base = "$.paths['%s'].%s.parameters" % (op["path"], op["method"].lower())
    if field["where"] in ("path", "query"):
        for i, param in enumerate(params):
            if param.get("in") == field["where"] and param.get("name") == field["field"]:
                return "%s[%d]" % (base, i), "x-example"
        return None
    for i, param in enumerate(params):
        if param.get("in") != "body":
            continue
        schema = param.get("schema", {})
        if field.get("list"):
            if schema.get("type") == "array" and schema.get("items", {}).get("type") in ("string", "integer"):
                return "%s[%d].schema.items" % (base, i), "example"
            return None
        definition = schema.get("$ref", "").split("/")[-1]
        if definition and field["field"] in spec.get("definitions", {}).get(definition, {}).get("properties", {}):
            return "$.definitions.%s.properties.%s" % (definition, field["field"]), "example"
    return None
