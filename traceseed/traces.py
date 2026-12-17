"""Reading trace files and matching traces to recorded requests."""
import bisect
import json


def read_jsonl(path):
    """One JSON value per non-empty line."""
    with open(path) as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _spans(line):
    """The spans in one line of a trace file, or None.

    Three shapes are accepted:
      {"spans": [...]}                              (what `traceseed export` writes)
      [...]                                         (just the list of spans)
      {"data": {"queryTrace": {"spans": [...]}}}    (a raw SkyWalking GraphQL answer)
    """
    if isinstance(line, list):
        if line and all(isinstance(x, dict) and "spanId" in x for x in line[:5]):
            return line
        return None
    if isinstance(line, dict):
        if isinstance(line.get("data"), dict):
            query_trace = line["data"].get("queryTrace")
            if isinstance(query_trace, dict):
                return query_trace.get("spans") or []
        if "spans" in line:
            return line["spans"] or []
    return None


def read_traces(path):
    """Yield every trace in the file as a list of SkyWalking spans."""
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if line:
                spans = _spans(json.loads(line))
                if spans:
                    yield spans


def match_traces(requests_path, traces_path, gateway_service=None):
    """Find the traces that each recorded request caused.

    The learning run sends one request at a time, so a trace belongs to the
    last request that started before it, as long as that request had not yet
    ended (with 50 ms tolerance).

    Traces with only spans of `gateway_service` are skipped: they are requests
    that the gateway rejected.

    Returns (requests sorted by start time, list of traces for each request).
    """
    requests = read_jsonl(requests_path)
    requests.sort(key=lambda r: r["t0"])
    starts = [r["t0"] for r in requests]
    traces = [[] for _ in requests]
    for spans in read_traces(traces_path):
        if gateway_service and all(s.get("serviceCode") == gateway_service for s in spans):
            continue
        trace_start = min(s.get("startTime", 0) for s in spans)
        i = bisect.bisect_right(starts, trace_start) - 1   # last request that started before the trace
        if 0 <= i < len(requests) and trace_start <= requests[i]["t1"] + 50:
            traces[i].append(spans)
    return requests, traces
