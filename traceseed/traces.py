"""Reading traces and attributing them to recorded requests."""
import bisect
import json


def _spans_of(obj):
    if obj is None:
        return None
    if isinstance(obj, list):
        if obj and all(isinstance(x, dict) and "spanId" in x for x in obj[:5]):
            return obj
        return None
    if isinstance(obj, dict):
        if "data" in obj and isinstance(obj["data"], dict):
            qt = obj["data"].get("queryTrace")
            if isinstance(qt, dict):
                return qt.get("spans") or []
        if "spans" in obj:
            return obj["spans"] or []
    return None


def iter_file(path):
    """Traces (lists of SkyWalking spans) from a .jsonl file with one trace per line.
    A line may be {"spans": [...]}, a list of spans, or a SkyWalking queryTrace response."""
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if line:
                spans = _spans_of(json.loads(line))
                if spans:
                    yield spans


def read_requests(path):
    with open(path) as fh:
        return [json.loads(line) for line in fh if line.strip()]


def attribute(requests_path, traces_path, gateway_service=None):
    """Assign every trace to the recorded request during which it started.
    Requests run one at a time, so a trace belongs to the last request that started before
    it, if it started before that request ended (50 ms tolerance). Traces that contain only
    spans of `gateway_service` (requests rejected at the gateway) are skipped."""
    reqs = read_requests(requests_path)
    reqs.sort(key=lambda r: r["t0"])
    starts = [r["t0"] for r in reqs]
    per = [[] for _ in reqs]
    for spans in iter_file(traces_path):
        if gateway_service and all(s.get("serviceCode") == gateway_service for s in spans):
            continue
        ts = min(s.get("startTime", 0) for s in spans)
        i = bisect.bisect_right(starts, ts) - 1
        if 0 <= i < len(reqs) and ts <= reqs[i]["t1"] + 50:
            per[i].append(spans)
    return reqs, per
