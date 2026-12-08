"""Fresh reads: call every GET operation without parameters once, e.g. right after a
database restore, so that the selected values exist in the state the final run starts from."""
import json
import urllib.error
import urllib.request


def get(base_url, path, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(base_url.rstrip("/") + path, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def fresh_reads(ops, base_url, token=None):
    rows = []
    for op in sorted(ops, key=lambda o: o["key"]):
        if (op["method"] != "GET" or op["names"] or
                any(p.get("required") for p in op["op"].get("parameters", []))):
            continue
        status, resp = get(base_url, op["path"], token)
        rows.append({"method": "GET", "path": op["path"], "resp": resp, "status": status})
    return rows


def save(rows, path):
    with open(path, "w") as fh:
        json.dump(rows, fh, indent=1)
