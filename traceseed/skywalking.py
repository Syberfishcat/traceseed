"""Export all Apache SkyWalking traces that started in a time window (OAP GraphQL API).

Each output line is {"traceId": ..., "spans": [...]}. Wait a little after the run
(``settle``) so that late segments reach the OAP before the export.
"""
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import sys
import time
import urllib.request

BASIC = """query($c: TraceQueryCondition) { queryBasicTraces(condition: $c) {
  traces { traceIds start endpointNames isError } } }"""
FULL = """query($id: ID!) { queryTrace(traceId: $id) { spans { traceId segmentId
  spanId parentSpanId serviceCode serviceInstanceName startTime endTime
  endpointName type peer component isError layer tags { key value }
  refs { traceId parentSegmentId parentSpanId type } } } }"""


def gql(url, query, variables=None, timeout=60):
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read())
    if data.get("errors"):
        raise RuntimeError(json.dumps(data["errors"])[:2000])
    return data["data"]


def sw_time(t):
    # SkyWalking Duration with step SECOND: "yyyy-MM-dd HHmmss" (OAP time zone)
    return t.strftime("%Y-%m-%d %H%M%S")


def parse(s):
    return dt.datetime.strptime(s.replace("Z", ""), "%Y-%m-%dT%H:%M:%S")


def trace_ids(url, start, end, page_size=500, max_pages=19, slice_seconds=15):
    """All trace ids starting in [start, end]. The window is cut into short slices because
    Elasticsearch refuses pages beyond 10,000 results; a slice that is still too full is
    split in half recursively (down to one second)."""
    ids, seen = [], set()
    t = start
    while t <= end:
        u = min(end, t + dt.timedelta(seconds=slice_seconds - 1))
        _collect(url, t, u, page_size, max_pages, ids, seen)
        t = u + dt.timedelta(seconds=1)
    return ids


def _collect(url, start, end, page_size, max_pages, ids, seen):
    got = _slice_ids(url, start, end, page_size, max_pages)
    if got is None:
        if start >= end:
            raise RuntimeError("one second %s holds more than %d traces" % (start, page_size * max_pages))
        mid = (start + (end - start) / 2).replace(microsecond=0)
        _collect(url, start, mid, page_size, max_pages, ids, seen)
        _collect(url, mid + dt.timedelta(seconds=1), end, page_size, max_pages, ids, seen)
        return
    for tid in got:
        if tid not in seen:
            seen.add(tid)
            ids.append(tid)


def _slice_ids(url, start, end, page_size, max_pages):
    out, local = [], set()
    for page in range(1, max_pages + 1):
        cond = {"queryDuration": {"start": sw_time(start), "end": sw_time(end), "step": "SECOND"},
                "traceState": "ALL", "queryOrder": "BY_START_TIME",
                "paging": {"pageNum": page, "pageSize": page_size}}
        traces = gql(url, BASIC, {"c": cond})["queryBasicTraces"]["traces"]
        for t in traces:
            for tid in t.get("traceIds") or []:
                if tid not in local:
                    local.add(tid)
                    out.append(tid)
        # rows are segments, not traces: only a short page marks the end
        if len(traces) < page_size:
            return out
    return None


def export(oap, start, end, out, settle=60, workers=8):
    time.sleep(max(0, settle))
    ids = trace_ids(oap, parse(start), parse(end))

    def fetch(tid):
        for attempt in range(3):
            try:
                return gql(oap, FULL, {"id": tid})["queryTrace"]["spans"]
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(2)

    n_spans = 0
    with open(out, "w") as fh, ThreadPoolExecutor(max_workers=workers) as pool:
        for i, (tid, spans) in enumerate(zip(ids, pool.map(fetch, ids)), 1):
            n_spans += len(spans)
            fh.write(json.dumps({"traceId": tid, "spans": spans}) + "\n")
            if i % 2000 == 0:
                print("exported %d/%d traces" % (i, len(ids)), file=sys.stderr)
    return {"traces": len(ids), "spans": n_spans, "out": out}
