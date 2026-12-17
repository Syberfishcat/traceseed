"""Splitting names into words.

TraceSeed matches things by the words in their names. A request field called
`stationIdForName`, a table called `station`, a column called `id` and a path
`/stations` are related because they share the words "station" and "id".
"""
import functools
import re

# Words that don't tell us which resource a name is about.
GENERIC = {"id", "api", "v1", "v2", "service"}

# Words that appear in almost every API path, so they don't help when
# comparing request fields, response fields and paths.
PATH_NOISE = {"api", "service", "list", "by", "for", "get", "put", "post", "delete"}


def tokens(name):
    """Lower-case words of a name, split at capitals and digits.

    'stationIdForName' -> {'station', 'id', 'for', 'name'}
    One-letter words are dropped.
    """
    return {t.lower() for t in re.findall(r"[A-Za-z][a-z]*|[0-9]+", str(name)) if len(t) > 1}


def stem_tokens(name):
    """Like tokens(), but also splits snake_case and removes a plural 's'.

    'station_names' -> {'station', 'name'}
    """
    out = set()
    for t in tokens(str(name).replace("_", " ")):
        if t.endswith("s") and len(t) > 3:
            t = t[:-1]
        out.add(t)
    return out


@functools.lru_cache(maxsize=None)
def words(name):
    """Words used to compare request fields, response fields and paths.

    '/api/v1/stationservice/stations' -> {'station'}
    'orderIds'                        -> {'order', 'id'}
    """
    # "stationservice/" -> "station/"
    name = re.sub(r"service(?=/|$)", "", name, flags=re.I)
    parts = stem_tokens(name)
    if "ids" in parts:
        parts = (parts - {"ids"}) | {"id"}
    return frozenset(parts - PATH_NOISE)


def camel(column):
    """Database column name to JSON field name: 'station_name' -> 'stationName'."""
    parts = column.split("_")
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])
