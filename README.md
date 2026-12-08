# TraceSeed

**TraceSeed helps a black-box REST API test generator send requests that the system under test accepts.** It reads the distributed traces of a first test run to find out which request fields the system looks up in its database. Then it picks existing values for those fields from the system's own responses, and gives them to the generator for a second run.

The generator is not changed. TraceSeed passes the values as examples in an [OpenAPI Overlay](https://spec.openapis.org/overlay/v1.0.0.html), a small file that patches the API specification.

TraceSeed was built for the master's thesis *Analyzing Traces for REST API Testing* (Qisheng Yuan, University of Helsinki, 2026), Chapter 5. There it was used with [EvoMaster](https://github.com/WebFuzzing/EvoMaster) 6.2.0 in black-box mode on the [Train Ticket](https://github.com/FudanSELab/train-ticket) benchmark, traced with [Apache SkyWalking](https://skywalking.apache.org/).

## The problem

A black-box generator only sees HTTP responses. Suppose it calls

```
GET /stations/name/{stationIdForName}
```

with a random value. The service searches its database, finds nothing and answers "Station not found". The generator cannot tell what value would have worked. The name of the parameter does not help much either: `stationIdForName` contains both *id* and *name*.

The trace of that request shows what the service searched for:

```sql
select ... from station station0_ where station0_.id=?
```

So the parameter needs a station **id**. A list of stations with their ids is available from `GET /stations`, and its traces show that it reads the same `station` table. TraceSeed puts one of those ids into the overlay as the example for `stationIdForName`.

## How it works

```mermaid
flowchart LR
    A["1. Learning run<br/>generator + recording proxy<br/>tracing on"] --> B["requests.jsonl<br/>traces.jsonl"]
    B --> C["2. Find lookups<br/>field → table.column"]
    B --> D["3. Collect values<br/>from successful responses"]
    C --> E["Choose one value<br/>per field"]
    D --> E
    E --> F["overlay.json"]
    F --> G["4. Final run<br/>same generator + overlay"]
```

1. **Learning run.** Run the generator once against the system, through TraceSeed's recording proxy, with tracing on. Export the traces of the run.
2. **Find lookups.** For every recorded request, TraceSeed looks at the traces it caused. A field is *looked up* if
   - a database statement searches a table and column whose names share words with the field name (`stationIdForName` → `station.id`), or
   - the value of the field appears in the URL of a call to another service.
3. **Choose values.** Every scalar value in a successful response is a candidate, together with the operation that returned it (its *producer*) and its JSON field. For each request field, TraceSeed chooses one candidate whose field name shares a word with it. With traces, it first prefers producers that read the looked-up table, and the response field named like the searched column.
4. **Final run.** Run the generator again with the overlay. EvoMaster reads it with `--overlay overlay.json` and uses an example with the probability given by `--probRestExamples`.

TraceSeed is a rule-based Python program. It uses no language model, no source code of the system and no direct database access. It needs Python 3.8 or newer and nothing outside the standard library.

## Try it without a running system

The `example/` folder holds a tiny recorded run of a station service: one list request and two failed lookups, with their traces.

```console
$ python -m traceseed lookups --spec example/spec.json \
      --requests example/requests.jsonl --traces example/traces.jsonl
3 requests, 3 with traces
GET /api/v1/stationservice/stations/id/{stationNameForId} stationNameForId       -> station.name  (seen 1 times)
GET /api/v1/stationservice/stations/name/{stationIdForName} stationIdForName       -> station.id  (seen 1 times)

table station              read by GET /api/v1/stationservice/stations
```

Now choose values once without traces (`--rule http`) and once with them (`--rule trace`, the default):

```console
$ python -m traceseed select --spec example/spec.json --requests example/requests.jsonl \
      --rule http --out overlay_http.json --bindings bindings_http.json
$ python -m traceseed select --spec example/spec.json --requests example/requests.jsonl \
      --traces example/traces.jsonl --out overlay.json --bindings bindings.json
```

| Request field | Without traces | With traces |
|---|---|---|
| `stationNameForId` | `Shanghai` (a name) | `Shanghai` (a name) ✓ |
| `stationIdForName` | `Shanghai` (a name) ✗ | `st-001` (an id) ✓ |

From the names alone, both fields look equally like a name and an id. The traces settle it.

## Using it with a real system

```sh
# 1. Learning run: record the requests through the proxy, one request at a time
python -m traceseed record --target http://localhost:8080 --port 8090 --out requests.jsonl &
java -jar evomaster.jar --blackBox true --problemType REST \
     --bbSwaggerUrl file:///path/to/spec.json --bbTargetUrl http://localhost:8090 \
     --maxTime 5m --outputFolder learning
# stop the proxy and note the start and end time of the run (UTC)

# 2. Export the traces of that time window from SkyWalking
python -m traceseed export --oap http://localhost:12800/graphql \
     --start 2026-11-25T10:00:00Z --end 2026-11-25T10:05:00Z --out traces.jsonl

# 3. Optional: restore the database, then read the values that exist now
python -m traceseed reads --spec spec.json --base-url http://localhost:8080 --out reads.json

# 4. Choose values and write the overlay
python -m traceseed select --spec spec.json --requests requests.jsonl --traces traces.jsonl \
     --reads reads.json --gateway-service ts-gateway-service --out overlay.json

# 5. Final run with the overlay
java -jar evomaster.jar --blackBox true --problemType REST \
     --bbSwaggerUrl file:///path/to/spec.json --bbTargetUrl http://localhost:8080 \
     --overlay overlay.json --probRestExamples 0.5 --maxTime 5m --outputFolder final
```

Notes:

- `reads` and `select --reads` matter if the learning run changed the data. Values read after a restore exist when the final run starts. A bearer token can be given with `--token` or the environment variable `TRACESEED_TOKEN`.
- `--gateway-service` names an API gateway. Requests rejected at the gateway produce traces with only gateway spans, and these are ignored.
- `--bindings bindings.json` also writes, for every chosen value, where it came from and whether traces supported it.

## Selection rules

`select --rule` chooses how candidates are ranked. The three rules are the three arms compared in the thesis.

| Rule | Uses traces | Ranking |
|---|---|---|
| `trace` (default) | yes | Trace support first (see step 3), then as `http`. |
| `http` | no | Exact field name, more shared words, producer path names the resource, same service, GET producer, shorter path. |
| `strong` | no | GET producers only. Producer path names the resource before the name criteria. |

## Input files

| File | Written by | Content |
|---|---|---|
| specification | you | Swagger 2.0 JSON. OpenAPI 3 has not been tested. |
| `requests.jsonl` | `record` | One exchange per line: `t0`, `t1` (epoch milliseconds), `method`, `path`, `req`, `status`, `resp`. |
| `traces.jsonl` | `export` | One trace per line: `{"traceId": ..., "spans": [...]}` with SkyWalking span fields. Database spans need the `db.statement` tag. |
| `reads.json` | `reads` | Responses of all GET operations without parameters. |

Traces are matched to requests by time, so the learning run must send one request at a time. Traces from another tracer, such as OpenTelemetry, can be used after converting them to this shape.

## Code

| File | What it does |
|---|---|
| `traceseed/lookups.py` | Step 2: finds lookups in the traces (database statements and calls to other services). |
| `traceseed/values.py` | Step 3: collects candidate values, ranks them with the three rules and writes the overlay. |
| `traceseed/spec.py` | Reads the specification, matches requests to operations, addresses overlay targets. |
| `traceseed/traces.py` | Reads trace files and matches traces to requests by time. |
| `traceseed/record.py` | The recording proxy (`record`). |
| `traceseed/skywalking.py` | Trace export from SkyWalking (`export`). |
| `traceseed/reads.py` | Fresh reads after a restore (`reads`). |
| `traceseed/__main__.py` | The command line. |

## Reproducing the thesis

In the thesis, the learning run and the final run each took five minutes with EvoMaster's SMARTS algorithm, and fresh reads were taken after the database restore before the final run. On the stored learning runs of all ten seeds, this code chooses exactly the same values as in the thesis experiment, for all three rules.

## Limitations

- TraceSeed only uses what the traces show about where a field is looked up. It does not change how the generator searches or which tests it keeps.
- Fields are matched to tables, columns and responses by the words in their names. Systems with unusual naming may need other rules.
- It has been used on one system (Train Ticket), with one tracer (SkyWalking 8) and one generator (EvoMaster 6.2.0).

## License

MIT, see [LICENSE](LICENSE).
