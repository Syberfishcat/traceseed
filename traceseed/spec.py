"""Helpers for a Swagger 2.0 / OpenAPI specification: operations, matching and overlay targets."""
import json
import re
import urllib.parse


def spec_ops(spec):
    """All operations of the specification, with a regular expression for their path."""
    ops = []
    for p, it in spec["paths"].items():
        rx = re.compile("^" + re.sub(r"\\{[^}]+\\}", "[^/]+", re.escape(p)) + "$")
        names = re.findall(r"{([^}]+)}", p)
        for m, op in it.items():
            ops.append({"key": "%s %s" % (m.upper(), p), "method": m.upper(), "path": p, "rx": rx,
                        "names": names, "op": op})
    return ops


def match_op(ops, method, path):
    """The specified operation that a concrete request belongs to, or None."""
    p = path.split("?")[0]
    best = None
    for o in ops:
        if o["method"] == method and o["rx"].match(p):
            if best is None or p.count("{") < best["path"].count("{") or len(o["names"]) < len(best["names"]):
                best = o
    return best


def request_fields(o, r):
    """Path, query and body values of a recorded request, named by the specification."""
    u = urllib.parse.urlsplit(r["path"])
    tpl = o["path"].strip("/").split("/")
    segs = [urllib.parse.unquote(x) for x in u.path.strip("/").split("/")]
    path = {t[1:-1]: x for t, x in zip(tpl, segs) if t.startswith("{")}
    query = {k: v for k, vs in urllib.parse.parse_qs(u.query).items() for v in vs}
    try:
        body = json.loads(r["req"]) if r["req"] else None
    except ValueError:
        body = None
    out = {"path": path, "query": query, "body": body}
    for prm in o["op"].get("parameters", []):
        if prm.get("in") == "body":
            out["body_name"] = prm.get("name")
    return out


def target_of(spec, o, dep):
    """Overlay target for a request field, or None (only top-level fields are addressed).
    Swagger 2.0: path/query parameters take `x-example`, list bodies take an `example` on
    the item schema, object bodies on the definition's property."""
    params = o["op"].get("parameters", [])
    base = "$.paths['%s'].%s.parameters" % (o["path"], o["method"].lower())
    if dep["where"] in ("path", "query"):
        for i, prm in enumerate(params):
            if prm.get("in") == dep["where"] and prm.get("name") == dep["field"]:
                return "%s[%d]" % (base, i), "x-example"
        return None
    for i, prm in enumerate(params):
        if prm.get("in") != "body":
            continue
        sch = prm.get("schema", {})
        if dep.get("list"):
            if sch.get("type") == "array" and sch.get("items", {}).get("type") in ("string", "integer"):
                return "%s[%d].schema.items" % (base, i), "example"
            return None
        defn = sch.get("$ref", "").split("/")[-1]
        if defn and dep["field"] in spec.get("definitions", {}).get(defn, {}).get("properties", {}):
            return "$.definitions.%s.properties.%s" % (defn, dep["field"]), "example"
    return None
