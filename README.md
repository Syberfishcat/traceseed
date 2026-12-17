# TraceSeed

TraceSeed picks input values for a black-box REST API test generator by looking at distributed traces.

I wrote it for my master's thesis, *Analyzing Traces for REST API Testing* (Qisheng Yuan, University of Helsinki, 2026, Chapter 5). So far it has only been used with [EvoMaster](https://github.com/WebFuzzing/EvoMaster) 6.2.0 in black-box mode, on the [Train Ticket](https://github.com/FudanSELab/train-ticket) system, with traces from [Apache SkyWalking](https://skywalking.apache.org/).

## Why

A black-box test generator does not know what is in the database of the system it tests. Take this endpoint from Train Ticket:

```
GET /stations/name/{stationIdForName}
```

The generator sends some random value, the service finds no such station and answers "Station not found". The generator learns nothing from that, and most of its requests to endpoints like this fail. The parameter name does not help much either, because `stationIdForName` contains both "id" and "name".

The trace of the request shows what the service actually searched for:

```sql
select ... from station station0_ where station0_.id=?
```

So the parameter is a station id. In the same run, `GET /stations` already returned a list of stations with their ids. TraceSeed takes one of those ids and tells the generator to try it.

## What it does

You run the generator twice.

1. **Learning run.** Run the generator as usual, but send its requests through TraceSeed's small proxy so they get saved, and keep tracing on. Afterwards, export the traces.
2. TraceSeed matches every saved request to its traces (by time) and checks two things:
   - Is there an SQL statement whose table and column look like the parameter name? (`stationIdForName` matches `station.id`)
   - Does the parameter's value show up in the URL of a call to another service?
3. It collects the values from all successful responses of the learning run and picks one for each parameter. When the traces showed a lookup in, say, `station.id`, it prefers values from an endpoint whose traces also read the `station` table, taken from the response field `id`.
4. It writes the chosen values into an [OpenAPI Overlay](https://spec.openapis.org/overlay/v1.0.0.html). That is a small JSON file that adds examples to the API spec without editing the spec itself.
5. **Final run.** Run the generator again with `--overlay overlay.json`. The generator itself is not modified.

It is plain rule-based Python. It does not use a language model, the system's source code or direct database access. It needs Python 3.8 or newer and nothing outside the standard library.

## Quick try

The `example/` folder contains a tiny saved run of a station service: one call to `GET /stations`, two failed lookups, and their traces. You don't need a running system for this.

First, see what the traces say about each parameter:

```console
$ python -m traceseed lookups --spec example/spec.json \
      --requests example/requests.jsonl --traces example/traces.jsonl
3 requests, 3 with traces
GET /api/v1/stationservice/stations/id/{stationNameForId} stationNameForId       -> station.name  (seen 1 times)
GET /api/v1/stationservice/stations/name/{stationIdForName} stationIdForName       -> station.id  (seen 1 times)

table station              read by GET /api/v1/stationservice/stations
```

Then pick values once without traces and once with them:

```console
$ python -m traceseed select --spec example/spec.json --requests example/requests.jsonl \
      --rule http --out overlay_http.json
$ python -m traceseed select --spec example/spec.json --requests example/requests.jsonl \
      --traces example/traces.jsonl --out overlay.json
```

What you get:

- `stationNameForId`: both versions pick `Shanghai`, a station name. That is right.
- `stationIdForName`: without traces it also gets `Shanghai`, which is wrong. With traces it gets `st-001`, a station id.

Open `overlay.json` to see exactly what EvoMaster will receive.

## Running it on a real system

```sh
# 1. Learning run: save the requests through the proxy
python -m traceseed record --target http://localhost:8080 --port 8090 --out requests.jsonl &
java -jar evomaster.jar --blackBox true --problemType REST \
     --bbSwaggerUrl file:///path/to/spec.json --bbTargetUrl http://localhost:8090 \
     --maxTime 5m --outputFolder learning
# stop the proxy and write down when the run started and ended (UTC)

# 2. Export the traces of that time window from SkyWalking
python -m traceseed export --oap http://localhost:12800/graphql \
     --start 2026-11-25T10:00:00Z --end 2026-11-25T10:05:00Z --out traces.jsonl

# 3. Optional: restore the database, then read the values that exist now
python -m traceseed reads --spec spec.json --base-url http://localhost:8080 --out reads.json

# 4. Pick values and write the overlay
python -m traceseed select --spec spec.json --requests requests.jsonl --traces traces.jsonl \
     --reads reads.json --gateway-service ts-gateway-service --out overlay.json

# 5. Final run with the overlay
java -jar evomaster.jar --blackBox true --problemType REST \
     --bbSwaggerUrl file:///path/to/spec.json --bbTargetUrl http://localhost:8080 \
     --overlay overlay.json --probRestExamples 0.5 --maxTime 5m --outputFolder final
```

A few things to know:

- **Send one request at a time in the learning run.** Traces are matched to requests by their timestamps, so overlapping requests get mixed up.
- **Step 3** is for when the learning run created or deleted data. `reads` calls every GET endpoint that has no parameters and saves the answers. If you pass that file to `select --reads`, those values are used first, because they really exist when the final run starts. If the API needs a login, give a bearer token with `--token` or the `TRACESEED_TOKEN` environment variable.
- **`--gateway-service`** is the name of the API gateway. Requests that the gateway rejects only produce gateway spans, and TraceSeed skips those traces.
- **`--probRestExamples`** is EvoMaster's setting for how often it uses an example value instead of making one up.
- Add `--bindings bindings.json` to `select` if you want a file that says, for every chosen value, where it came from and whether the traces supported it.

## The three rules

Usually several saved values could fit a parameter. `select --rule` decides which one wins. These are the three versions compared in the thesis.

- `trace` (default) uses the traces as described above. When the traces don't decide, it falls back to `http`.
- `http` uses only names. It prefers an exact field-name match, then more shared words, then an endpoint whose path names the same resource (for example `/stations` for `stationId`), then the same service, then GET endpoints, then shorter paths.
- `strong` is a stricter `http`. It only takes values from GET responses, and it looks at the endpoint path before the field name.

## Input files

- **API spec**: Swagger 2.0 JSON. OpenAPI 3 has not been tested.
- **`requests.jsonl`** (written by `record`): one request per line, with `t0` and `t1` (start and end, epoch milliseconds), `method`, `path`, `req`, `status` and `resp`.
- **`traces.jsonl`** (written by `export`): one trace per line, `{"traceId": ..., "spans": [...]}`, with SkyWalking's span fields. Database spans need the `db.statement` tag. Traces from another tracer, such as OpenTelemetry, should work after converting them to this shape.
- **`reads.json`** (written by `reads`): the responses of all GET endpoints without parameters.

## Where things are in the code

- `traceseed/lookups.py`: step 2, finding lookups in the traces
- `traceseed/values.py`: step 3, collecting values, the three rules (`HTTP_ORDER`, `STRONG_ORDER`), writing the overlay
- `traceseed/names.py`: splitting names into words, which is how everything gets matched
- `traceseed/traces.py`: reading trace files and matching traces to requests
- `traceseed/spec.py`: reading the API spec
- `traceseed/record.py`, `skywalking.py`, `reads.py`: the `record`, `export` and `reads` commands
- `traceseed/__main__.py`: the command line

## Thesis setup

In the thesis, both runs took five minutes with EvoMaster's SMARTS algorithm, and the database was restored and read again (step 3) before the final run. On the saved learning runs of all ten seeds, this code picks the same values as the thesis experiment did, for all three rules.

## Limitations

- TraceSeed only changes which example values the generator gets. It does not change how the generator searches or which tests it keeps.
- Parameters are matched to tables, columns and response fields by the words in their names. A system with unusual naming may need different rules.
- It has only been tried on one system (Train Ticket), one tracer (SkyWalking 8) and one generator (EvoMaster 6.2.0).

## License

MIT, see [LICENSE](LICENSE).
