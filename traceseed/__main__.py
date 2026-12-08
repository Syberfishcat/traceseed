"""Command line interface: python -m traceseed <command> ...  (see README.md)."""
import argparse
import json
import os
import sys

from . import lookups as L
from . import reads as R
from . import spec as S
from . import values as V


def load_spec(path):
    with open(path) as fh:
        spec = json.load(fh)
    if "swagger" not in spec:
        print("warning: TraceSeed has only been used with Swagger 2.0 specifications", file=sys.stderr)
    return spec, S.spec_ops(spec)


def read_jsonl(path):
    with open(path) as fh:
        return [json.loads(line) for line in fh if line.strip()]


def cmd_select(args):
    spec, ops = load_spec(args.spec)
    learning_run = read_jsonl(args.requests)
    fresh = []
    if args.reads:
        with open(args.reads) as fh:
            fresh = json.load(fh)
    pool = V.candidate_pool(ops, learning_run, fresh)

    if args.rule == "strong":
        bindings = V.select_values_strong(spec, ops, pool)
    elif args.rule == "http":
        bindings = V.select_values(spec, ops, pool)
    else:
        if not args.traces:
            sys.exit("--traces is required for the trace rule")
        found = L.find_lookups(args.requests, args.traces, spec, ops, args.gateway_service)
        bindings = V.select_values(spec, ops, pool, L.build_registry(found))

    n = V.write_overlay(args.out, bindings)
    if args.bindings:
        with open(args.bindings, "w") as fh:
            json.dump(bindings, fh, indent=1, sort_keys=True)
    supported = sum(b["rule"] == "trace" for b in bindings.values())
    print("%d examples written to %s (%s rule, %d supported by traces)" % (n, args.out, args.rule, supported))


def cmd_lookups(args):
    spec, ops = load_spec(args.spec)
    found = L.find_lookups(args.requests, args.traces, spec, ops, args.gateway_service)
    registry = L.build_registry(found)
    print("%d requests, %d with traces" % (found["requests"], found["attributed"]))
    for target in sorted(registry["targets"].values(), key=lambda t: (t["op"], t["field"])):
        for rule in sorted(target["rules"].values(), key=lambda r: -r["n"]):
            where = "%s.%s" % (rule["table"], rule["param"]) if rule["kind"] == "db" else rule["route"]
            print("%-55s %-22s -> %s  (seen %d times)" % (target["op"], target["field"], where, rule["n"]))
    print()
    for table, producers in sorted(registry["readers"].items()):
        print("table %-20s read by %s" % (table, ", ".join(sorted(producers))))


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="traceseed",
        description="Input values for black-box REST API test generation, chosen with the help of distributed traces.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("record", help="record requests and responses through a proxy")
    p.add_argument("--target", required=True, help="base URL of the system under test")
    p.add_argument("--port", type=int, default=8090, help="local port of the proxy (default 8090)")
    p.add_argument("--out", required=True, help="output file (JSONL)")

    p = sub.add_parser("export", help="export Apache SkyWalking traces of a time window")
    p.add_argument("--oap", required=True, help="OAP GraphQL URL, e.g. http://localhost:12800/graphql")
    p.add_argument("--start", required=True, help="start time in UTC, e.g. 2026-11-25T10:00:00Z")
    p.add_argument("--end", required=True, help="end time in UTC")
    p.add_argument("--settle", type=int, default=60, help="seconds to wait for late spans (default 60)")
    p.add_argument("--out", required=True, help="output file (JSONL)")

    p = sub.add_parser("reads", help="read current values with every parameterless GET operation")
    p.add_argument("--spec", required=True, help="API specification (Swagger 2.0 JSON)")
    p.add_argument("--base-url", required=True, help="base URL of the system under test")
    p.add_argument("--token", default=os.environ.get("TRACESEED_TOKEN"),
                   help="bearer token (default: environment variable TRACESEED_TOKEN)")
    p.add_argument("--out", required=True, help="output file (JSON)")

    for name, text in (("lookups", "show which request fields the traces show being looked up"),
                       ("select", "choose values and write an OpenAPI Overlay")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--spec", required=True, help="API specification (Swagger 2.0 JSON)")
        p.add_argument("--requests", required=True, help="recorded requests of the learning run (JSONL)")
        p.add_argument("--traces", required=(name == "lookups"), help="traces of the learning run (JSONL)")
        p.add_argument("--gateway-service", help="name of an API gateway service; traces with only its spans are ignored")
        if name == "select":
            p.add_argument("--reads", help="output of `traceseed reads`; these values win over the learning run")
            p.add_argument("--rule", choices=["trace", "http", "strong"], default="trace",
                           help="selection rule (default: trace)")
            p.add_argument("--out", required=True, help="output overlay (JSON)")
            p.add_argument("--bindings", help="also write each chosen value with its source (JSON)")

    args = parser.parse_args(argv)
    if args.command == "record":
        from . import record
        record.serve(args.target, args.out, args.port)
    elif args.command == "export":
        from . import skywalking
        result = skywalking.export(args.oap, args.start, args.end, args.out, args.settle)
        print("%d traces, %d spans written to %s" % (result["traces"], result["spans"], result["out"]))
    elif args.command == "reads":
        spec, ops = load_spec(args.spec)
        rows = R.fresh_reads(ops, args.base_url, args.token)
        R.save(rows, args.out)
        print("%d reads written to %s" % (len(rows), args.out))
    elif args.command == "lookups":
        cmd_lookups(args)
    else:
        cmd_select(args)


if __name__ == "__main__":
    main()
