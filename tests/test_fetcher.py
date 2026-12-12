"""Offline unit tests (stdlib unittest, no network, no API key).

Run with:  python3 -m unittest discover -s tests   (or: make test)
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from fetcher import cli, http
from fetcher.cities import city_by_id
from fetcher.providers import Provider, geoapify, overture
from fetcher.providers.trees import to_columnar
from fetcher.transform.aggregate import aggregate
from fetcher.transform.geojson_io import make_feature, write_geojson

SECRET = 'S3CR3T-KEY-VALUE'
URL = f'https://api.example.test/v2/places?limit=5&apiKey={SECRET}&offset=0'


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_error(code: int, body: bytes = b'') -> urllib.error.HTTPError:
    return urllib.error.HTTPError(URL, code, 'err', {}, io.BytesIO(body))


class HttpTests(unittest.TestCase):
    def test_redact_masks_key_parameters(self):
        self.assertNotIn(SECRET, http.redact(URL))
        self.assertIn('limit=5', http.redact(URL))

    def test_4xx_fails_fast_without_leaking_key(self):
        err = _http_error(401, f'bad apiKey={SECRET}'.encode())
        with mock.patch('urllib.request.urlopen', side_effect=err) as urlopen:
            with self.assertRaises(RuntimeError) as ctx:
                http.get_json(URL)
        self.assertEqual(urlopen.call_count, 1)
        self.assertNotIn(SECRET, str(ctx.exception))

    def test_5xx_and_429_retry_with_backoff_then_succeed(self):
        effects = [_http_error(503), _http_error(429), _Resp(b'{"ok": true}')]
        with mock.patch('urllib.request.urlopen', side_effect=effects) as urlopen, \
                mock.patch('time.sleep') as sleep:
            self.assertEqual(http.get_json(URL), {'ok': True})
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1.0, 2.0])

    def test_exhausted_retries_do_not_leak_key(self):
        with mock.patch('urllib.request.urlopen', side_effect=OSError(f'boom {URL}')), \
                mock.patch('time.sleep'):
            with self.assertRaises(RuntimeError) as ctx:
                http.get_json(URL, retries=2)
        self.assertNotIn(SECRET, str(ctx.exception))

    def test_overpass_has_a_client_timeout(self):
        with mock.patch('urllib.request.urlopen', return_value=_Resp(b'{}')) as urlopen, \
                contextlib.redirect_stdout(io.StringIO()):
            http.post_overpass('q')
        self.assertIsNotNone(urlopen.call_args.kwargs['timeout'])


class GeoapifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for target, value in (
            ('_CACHE_DIR', Path(self.tmp.name)),
            ('CACHE_ENABLED', True),
        ):
            patcher = mock.patch.object(geoapify, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(geoapify.config, 'get_geoapify_key', return_value=SECRET)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _fake_api(url: str, **_kw):
        if 'geocode' in url:
            return {'results': [{'place_id': 'city-place-id'}]}
        return {'features': [{'properties': {
            'place_id': 'a' * 100, 'name': 'Chez Test', 'lon': 2.35, 'lat': 48.85,
            'categories': ['commercial.food_and_drink.bakery'],
        }}]}

    def _fetch(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return geoapify.fetch_geoapify(city_by_id('paris'), 'food')

    def test_second_run_is_served_from_cache(self):
        with mock.patch.object(geoapify, 'get_json', side_effect=self._fake_api) as get_json:
            first = self._fetch()
            self.assertEqual(get_json.call_count, 2)  # 1 geocode + 1 places page
            second = self._fetch()
            self.assertEqual(get_json.call_count, 2)  # no new (billed) call
        self.assertEqual(first, second)
        self.assertEqual(len(first['features']), 1)

    def test_no_cache_flag_refetches(self):
        with mock.patch.object(geoapify, 'get_json', side_effect=self._fake_api) as get_json:
            self._fetch()
            with mock.patch.object(geoapify, 'CACHE_ENABLED', False):
                self._fetch()
            self.assertEqual(get_json.call_count, 4)

    def test_cache_files_never_contain_the_key(self):
        with mock.patch.object(geoapify, 'get_json', side_effect=self._fake_api):
            self._fetch()
        files = list(Path(self.tmp.name).iterdir())
        self.assertTrue(files)
        for path in files:
            self.assertNotIn(SECRET, path.name)
            self.assertNotIn(SECRET, path.read_text())

    def test_ids_are_short_and_stable(self):
        with mock.patch.object(geoapify, 'get_json', side_effect=self._fake_api):
            feat_id = self._fetch()['features'][0]['properties']['id']
        self.assertEqual(feat_id, 'geoapify/' + geoapify._short_id('a' * 100))
        self.assertEqual(len(feat_id), len('geoapify/') + 12)


class OvertureTests(unittest.TestCase):
    def test_latest_release_is_read_from_the_bucket_listing(self):
        xml = (b'<Prefix>release/2026-10-21.0/</Prefix><Prefix>release/2026-11-18.0/</Prefix>'
               b"<Prefix>release/x'; DROP/</Prefix>")
        with mock.patch('urllib.request.urlopen', return_value=_Resp(xml)):
            self.assertEqual(overture.latest_release(), '2026-11-18.0')

    def test_latest_release_falls_back_to_the_pin(self):
        with mock.patch('urllib.request.urlopen', side_effect=OSError('down')), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(overture.latest_release(), overture.OVERTURE_RELEASE)


class CliTests(unittest.TestCase):
    def test_paid_providers_are_not_called_when_osm_fails(self):
        paid = mock.Mock(return_value={'type': 'FeatureCollection', 'features': []})
        providers = [
            Provider('osm', frozenset({'food'}), mock.Mock(side_effect=RuntimeError('down'))),
            Provider('geoapify', frozenset({'food'}), paid),
        ]
        with mock.patch.object(cli, 'providers_for', return_value=providers), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()), \
                tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                cli._fetch_stores_one('paris', 'food', Path(tmp), None, set())
        paid.assert_not_called()

    def test_entry_count_reads_every_output_shape(self):
        self.assertEqual(cli._entry_count({'features': [1, 2]}), 2)
        v1 = {'coordinates': [[0, 0]] * 3, 'speciesIndex': [0] * 3}
        v2 = {'lon': [1] * 4, 'lat': [1] * 4, 'speciesIndex': [0] * 4}
        self.assertEqual(cli._entry_count(v1), 3)
        self.assertEqual(cli._entry_count(v2), 4)


class AggregateTests(unittest.TestCase):
    @staticmethod
    def _run(features, **kw):
        with contextlib.redirect_stdout(io.StringIO()):
            out = aggregate([{'type': 'FeatureCollection', 'features': features}], **kw)
        return [f['properties']['id'] for f in out['features']]

    def test_merges_same_place_and_keeps_distinct_ones(self):
        feats = [
            make_feature('a/1', 'Boulangerie Dupont', 'bakery', 2.3500, 48.8500),
            # ~75 m east, same name: same place.
            make_feature('b/1', 'Boulangerie Dupont Paris', 'bakery', 2.3510, 48.8500,
                         {'street': 'Rue X'}),
            # ~150 m east: beyond the 100 m radius.
            make_feature('c/1', 'Boulangerie Dupont', 'bakery', 2.3520, 48.8500),
            # Same spot, other type: kept apart unless cross_type.
            make_feature('d/1', 'Boulangerie Dupont', 'pastry', 2.3500, 48.8500),
        ]
        self.assertEqual(self._run(feats), ['b/1', 'c/1', 'd/1'])
        self.assertEqual(self._run(feats, cross_type=True), ['b/1', 'c/1'])

    def test_matches_across_bucket_edges_at_any_latitude(self):
        for lat in (0.0, 48.85, -33.9, 64.1):
            for lon in (-0.0004, 2.35, 151.2):
                feats = [
                    make_feature('a/1', 'Gym One', 'gym', lon, lat),
                    make_feature('b/1', 'Gym One', 'gym', lon + 0.0005, lat + 0.0005),
                ]
                self.assertEqual(len(self._run(feats)), 1, (lon, lat))


class OutputTests(unittest.TestCase):
    def test_trees_columnar_round_trip(self):
        pts = [(2.3705, 48.8314, 'Platane', 'Plane tree'), (2.2551, 48.8401, '', ''),
               (2.3705, 48.8314, 'Platane', 'Plane tree'), (2.4, 48.85, 'Tilleul', 'Lime')]
        fc = {'type': 'FeatureCollection', 'features': [
            {'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': [lon, lat]},
             'properties': {'species_fr': fr, 'species_en': en}} for lon, lat, fr, en in pts]}
        col = to_columnar(fc)
        self.assertEqual(col['format'], 'trees-columnar-v2')
        self.assertEqual(col['species'][0], {'fr': 'Platane', 'en': 'Plane tree'})
        decoded, lon, lat = [], 0, 0
        for dlon, dlat, si in zip(col['lon'], col['lat'], col['speciesIndex'], strict=True):
            lon, lat = lon + dlon, lat + dlat
            sp = col['species'][si]
            decoded.append((lon / col['scale'], lat / col['scale'], sp['fr'], sp['en']))
        self.assertEqual(sorted(decoded), sorted(pts))

    def test_write_is_atomic_and_leaves_no_temp_file(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            out = Path(tmp) / 'paris' / 'food.geojson'
            write_geojson({'features': [1]}, str(out))
            write_geojson({'features': [1, 2]}, str(out))
            self.assertEqual(json.loads(out.read_text()), {'features': [1, 2]})
            self.assertEqual([p.name for p in out.parent.iterdir()], ['food.geojson'])


if __name__ == '__main__':
    unittest.main()
