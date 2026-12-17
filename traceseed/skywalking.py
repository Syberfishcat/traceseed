"""`traceseed export`: download all SkyWalking traces that started in a time window.

Uses the GraphQL API of the SkyWalking OAP server. Each output line is
{"traceId": ..., "spans": [...]}.
"""
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import sys
import time
import urllib.request

# List the trace ids in a time window.
LIST_QUERY = """query($c: TraceQueryCondition) { queryBasicTraces(condition: $c) {
  traces { traceIds start endpointNames isError } } }"""

# Get all spans of one trace.
TRACE_QUERY = """query($id: ID!) { queryTrace(traceId: $id) { spans { traceId segmentId
  spanId parentSpanId serviceCode serviceInstanceName startTime endTime
  endpointName type peer component isError layer tags { key value }
  refs { traceId parentSegmentId parentSpanId type } } } }"""


def graphql(url, query, variables=None, timeout=60):
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read())
    if data.get("errors"):
        raise RuntimeError(json.dumps(data["errors"])[:2000])
    return data["data"]


def skywalking_time(t):
    """SkyWalking time with step SECOND: 'yyyy-MM-dd HHmmss' (in the OAP's time zone)."""
    return t.strftime("%Y-%m-%d %H%M%S")


def parse_time(s):
    """'2026-11-25T10:00:00Z' -> datetime."""
    return dt.datetime.strptime(s.replace("Z", ""), "%Y-%m-%dT%H:%M:%S")


def trace_ids(url, start, end, page_size=500, max_pages=19, slice_seconds=15):
    """All trace ids that started between start and end.

    Elasticsearch refuses to page past 10,000 results, so the window is cut
    into 15-second slices. A slice that is still too full is split in half,
    down to single seconds.
    """
    ids, seen = [], set()
    t = start
    while t <= end:
        slice_end = min(end, t + dt.timedelta(seconds=slice_seconds - 1))
        _collect(url, t, slice_end, page_size, max_pages, ids, seen)
        t = slice_end + dt.timedelta(seconds=1)
    return ids


def _collect(url, start, end, page_size, max_pages, ids, seen):
    """Add the ids of one slice to `ids`, splitting the slice if it is too full."""
    got = _slice_ids(url, start, end, page_size, max_pages)
    if got is None:
        if start >= end:
            raise RuntimeError("one second %s holds more than %d traces" % (start, page_size * max_pages))
        middle = (start + (end - start) / 2).replace(microsecond=0)
        _collect(url, start, middle, page_size, max_pages, ids, seen)
        _collect(url, middle + dt.timedelta(seconds=1), end, page_size, max_pages, ids, seen)
        return
    for trace_id in got:
        if trace_id not in seen:
            seen.add(trace_id)
            ids.append(trace_id)


def _slice_ids(url, start, end, page_size, max_pages):
    """The trace ids of one slice, or None if there are more than max_pages pages."""
    out, seen = [], set()
    for page in range(1, max_pages + 1):
        condition = {"queryDuration": {"start": skywalking_time(start), "end": skywalking_time(end), "step": "SECOND"},
                     "traceState": "ALL", "queryOrder": "BY_START_TIME",
                     "paging": {"pageNum": page, "pageSize": page_size}}
        rows = graphql(url, LIST_QUERY, {"c": condition})["queryBasicTraces"]["traces"]
        for row in rows:
            for trace_id in row.get("traceIds") or []:
                if trace_id not in seen:
                    seen.add(trace_id)
                    out.append(trace_id)
        # Rows are segments, not traces, so only a short page tells us we are done.
        if len(rows) < page_size:
            return out
    return None


def export(oap, start, end, out, settle=60, workers=8):
    """Write all traces of the window to `out`.

    Waits `settle` seconds first, so that spans that arrive late are included.
    """
    time.sleep(max(0, settle))
    ids = trace_ids(oap, parse_time(start), parse_time(end))

    def fetch(trace_id):
        for attempt in range(3):
            try:
                return graphql(oap, TRACE_QUERY, {"id": trace_id})["queryTrace"]["spans"]
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(2)

    n_spans = 0
    with open(out, "w") as fh, ThreadPoolExecutor(max_workers=workers) as pool:
        for i, (trace_id, spans) in enumerate(zip(ids, pool.map(fetch, ids)), 1):
            n_spans += len(spans)
            fh.write(json.dumps({"traceId": trace_id, "spans": spans}) + "\n")
            if i % 2000 == 0:
                print("exported %d/%d traces" % (i, len(ids)), file=sys.stderr)
    return {"traces": len(ids), "spans": n_spans, "out": out}
