"""Paris street-tree fetch - opendata.paris.fr `les-arbres` dataset.

A SEPARATE pipeline from the places (food/fitness) one. Trees are not businesses:
there is nothing to merge on, two distinct trees a few metres apart are NOT
duplicates, and OpenData Paris is the single authoritative source (~218k trees).
So this provider does not feed the source-agnostic aggregator, is not registered
in `ALL_PROVIDERS`, and is driven by its own `fetch-trees` CLI command.

`fetch_trees` builds a GeoJSON **FeatureCollection** of Point features (the shape
the boundary clip + guards operate on), each point carrying its species in French
and English. Before writing, `to_columnar` collapses that to the compact
**`trees-columnar-v2`** JSON object the front end actually ships - a species
lookup table + parallel delta-encoded coordinate/index arrays (see `to_columnar`),
far smaller because the repeated species strings and per-feature GeoJSON boilerplate
are gone. `trees-columnar-v2` is the documented contract with the front-end repo
(see `fetcher/README.md`).

`species_fr` is the dataset's `libellefrancais` (French common name, e.g.
Marronnier, Platane, Tilleul); `species_en` is its English common name via
`tree_species_en.english_name()`. A tree with no recorded species gets empty
strings. Coordinates are kept to 4 dp (≈11 m) - a density layer needs no
sub-metre precision and it trims the ~200k-point file.

PARIS-ONLY: returns an empty FeatureCollection for every other city (no equivalent
source wired up yet), mirroring how the SIRENE provider gates on Paris.
"""

from __future__ import annotations

import sys
import urllib.parse
from typing import Any

from ..cities import CityDef
from ..http import get_json
from .tree_species_en import english_name

# Opendatasoft Explore v2.1 bulk export - returns the whole dataset in one JSON
# array (the paginated /records endpoint caps at offset 10000, unusable for 218k
# rows). `select` trims the payload to the coordinate column plus the species name.
_EXPORT_URL = (
    'https://opendata.paris.fr/api/explore/v2.1/catalog/datasets/'
    'les-arbres/exports/json'
)
_SELECT = 'geo_point_2d,libellefrancais'

# Generous timeout: the full export is tens of MB.
_TIMEOUT_S = 300

# Coordinate precision - 4 dp ≈ 11 m. The package elsewhere keeps 6 dp, but a
# tree density layer (default 25 m spread) needs nothing finer, and 4 dp trims
# ~30% off a 200k-point file.
_COORD_DP = 4


def fetch_trees(city: CityDef) -> dict[str, Any]:
    """Return a GeoJSON FeatureCollection of every Paris tree (point + species).

    Each feature is a Point whose `properties` carry the species in French
    (`species_fr`, the dataset's `libellefrancais`) and English (`species_en`),
    so every coordinate is directly bound to its species name.

    Empty for any city other than Paris (no tree source wired up elsewhere).
    """
    if city.id != 'paris':
        print(f'  trees: no dataset for {city.id} (Paris-only)', file=sys.stderr)
        return {'type': 'FeatureCollection', 'features': []}

    url = f'{_EXPORT_URL}?{urllib.parse.urlencode({"select": _SELECT})}'
    print(f'Querying OpenData Paris (les-arbres) - {city.id} ...')
    rows = get_json(url, timeout=_TIMEOUT_S)

    print(f'  Retrieved {len(rows)} tree records for {city.id}', file=sys.stderr)

    # Translate each distinct French name once (235-ish), not per tree.
    en_cache: dict[str, str] = {}
    features: list[dict[str, Any]] = []
    for row in rows:
        point = row.get('geo_point_2d') or {}
        lon = point.get('lon')
        lat = point.get('lat')
        if lon is None or lat is None:
            continue  # a handful of rows lack coordinates
        fr = (row.get('libellefrancais') or '').strip()
        en = en_cache.get(fr)
        if en is None:
            en = en_cache[fr] = english_name(fr)
        features.append({
            'type': 'Feature',
            'geometry': {
                'type': 'Point',
                'coordinates': [round(float(lon), _COORD_DP), round(float(lat), _COORD_DP)],
            },
            'properties': {'species_fr': fr, 'species_en': en},
        })

    print(f'  {len(en_cache)} distinct tree species for {city.id}', file=sys.stderr)

    return {'type': 'FeatureCollection', 'features': features}


def to_columnar(fc: dict[str, Any]) -> dict[str, Any]:
    """Convert a tree FeatureCollection to the compact `trees-columnar-v2` shape.

    The species strings repeat on every one of ~192k features (e.g. "Plane tree"
    ~39k times), so a FeatureCollection bloats to tens of MB and stalls the client
    on `JSON.parse` + GPU upload. This drops the per-feature GeoJSON boilerplate by
    going columnar and replaces the repeated strings with a deduplicated species
    lookup table + integer index. Coordinates are integers (degrees × `scale`),
    sorted and delta-encoded, so most values are one or two digits:

        {
          "format": "trees-columnar-v2",
          "scale": 10000,
          "species": [{"fr": "Platane", "en": "Plane tree"}, ...],
          "lon": [22551, 0, 0, 1, ...],
          "lat": [488401, -3, 12, -40, ...],
          "speciesIndex": [0, 1, ...]
        }

    `species` is sorted by frequency (index 0 = most common). Trees with no
    recorded species share one real entry `{"fr": "", "en": ""}` - there is no
    sentinel, every tree gets a valid index. `lon`, `lat` and `speciesIndex` are
    parallel (one entry per tree, trees sorted by lon, lat, species). `lon[0]` /
    `lat[0]` are absolute; every later entry is the difference from the previous
    tree, so tree i is at `sum(lon[0..i]) / scale`, `sum(lat[0..i]) / scale`.
    Versus v1 (`coordinates: [[lon, lat], ...]` as decimals) the same data is
    ~3× smaller raw and ~4× smaller gzipped. Indices are only stable within a
    single generated file; the front end reads them per file.
    """
    # Single pass over ~192k features: tally species frequency while collecting
    # each tree's integer coordinate and species key (empty strings form their own
    # key, so unnamed trees collapse to a single real table entry).
    scale = 10 ** _COORD_DP
    counts: dict[tuple[str, str], int] = {}
    rows: list[tuple[int, int, tuple[str, str]]] = []
    for f in fc['features']:
        props = f['properties']
        key = (props['species_fr'], props['species_en'])
        counts[key] = counts.get(key, 0) + 1
        lon, lat = f['geometry']['coordinates']
        rows.append((round(lon * scale), round(lat * scale), key))

    # Most frequent first; tie-break on the name pair for deterministic output.
    ordered = sorted(counts, key=lambda k: (-counts[k], k))
    index_of = {key: i for i, key in enumerate(ordered)}
    species = [{'fr': fr, 'en': en} for fr, en in ordered]

    # Sort spatially (deterministic, independent of the source order) so the
    # deltas stay small.
    trees = sorted((lon, lat, index_of[key]) for lon, lat, key in rows)
    lons: list[int] = []
    lats: list[int] = []
    prev_lon = prev_lat = 0
    for lon, lat, _ in trees:
        lons.append(lon - prev_lon)
        lats.append(lat - prev_lat)
        prev_lon, prev_lat = lon, lat

    return {
        'format': 'trees-columnar-v2',
        'scale': scale,
        'species': species,
        'lon': lons,
        'lat': lats,
        'speciesIndex': [t[2] for t in trees],
    }
