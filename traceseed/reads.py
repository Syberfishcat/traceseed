"""`traceseed reads`: call every GET operation that needs no parameters, once.

Run it right after restoring the database. The values it sees really exist
when the final run starts, so `select --reads` prefers them.
"""
import json
import urllib.error
import urllib.request


def get(base_url, path, token=None):
    """(status, body) of a GET request."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(base_url.rstrip("/") + path, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def fresh_reads(ops, base_url, token=None):
    """Call each GET operation without path parameters or required parameters."""
    rows = []
    for op in sorted(ops, key=lambda o: o["key"]):
        needs_params = op["path_params"] or any(p.get("required") for p in op["spec"].get("parameters", []))
        if op["method"] != "GET" or needs_params:
            continue
        status, body = get(base_url, op["path"], token)
        rows.append({"method": "GET", "path": op["path"], "resp": body, "status": status})
    return rows


def save(rows, path):
    with open(path, "w") as fh:
        json.dump(rows, fh, indent=1)
