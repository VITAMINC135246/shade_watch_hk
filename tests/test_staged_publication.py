"""Staged publication (opt-in): development checks on synthetic inputs only.

The staged order must publish exactly what the F1.0 order publishes. Independent
acceptance is separate; these tests are the developer's evidence only.
"""
from copy import deepcopy
from datetime import datetime
import hashlib
import json
from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from shade_watch.engine import v1, v2
from shade_watch.engine.solar import position
from shade_watch.publish import runner
from shade_watch.publish.common import ENGINE_FILES, read_json
from shade_watch.publish.config import InvalidInput, machine_config
from shade_watch.publish.planning import (STAGE_DIRECTION_METHOD, prepare, stage_groups,
                                          stage_instants)
from shade_watch.publish.runner import run_region, verify_run

# Engine and adapter files at 1f4bd03. Staged publication must not change any of them.
ENGINE_SHA256 = {
    'shade_watch/engine/v1.py': '2593d7a81bb6d83b3356a8b92877e5d20b5fdd183227cd7d3a040295aef7c58c',
    'shade_watch/engine/v1_cache.py': '96a576d12ada9186319e4c8c5f1e626b06ab0aac5f7345a9c6083b9f1b6fe479',
    'shade_watch/engine/horizon.py': 'afb46c37742767e7480220d82527873ed389bb184623fef78b4a3a1d19e8144e',
    'shade_watch/engine/solar.py': '7cbe4fcf9435f45c5bdac24752a8a9e2a1594273992fb0b80be889e5cf3d6f6b',
    'shade_watch/engine/spatial.py': '5ecc0495dd102596ab41903b5e174c142888ffc14664b81009164fbf176d3aa7',
    'shade_watch/engine/shade_watch.py': '4b9208f71efcc1d68bcc38a2ace62f8a0e41018e9675f15d82097c3807206d0f',
    'shade_watch/engine/v2.py': '8df78c545733b4e5d79aa7acad5fa4bd27ada3d9aa2d8741fba2c7d64d64c7f2',
    'shade_watch/engine/v2_worker.py': '066b0a497b2df61959a8000985819fa69e7dbb6c9e88897b6096f87ff4b6619c',
    'shade_watch/engine/v2_runner.py': 'c7b7b1096857d0432a16d021e544732c6f3138e0bc304d9625e1efb46af6ae37',
    'shade_watch/engine/v2_state.py': 'ce104f583d8ec4a081e5ef688196bf34ad5527f4e4d16fee384ac2307ce360aa',
    'shade_watch/region.py': '32c775b91f63bbd01f49da85f3a665c5cd3d12e769b24bbd6e7b61e2423736d1',
}
CODE = Path(__file__).resolve().parents[1]
# Six winter instants; 08:00 and 08:04 share one 5-degree sun direction (asserted below).
INSTANTS = ['2026-12-22T08:00', '2026-12-22T08:04', '2026-12-22T10:00', '2026-12-22T12:00',
            '2026-12-22T14:00', '2026-12-22T16:00']


@pytest.fixture
def staged_map(tmp_path, monkeypatch):
    monkeypatch.setattr(v1, 'ROOT', tmp_path)
    raw = tmp_path/'data/raw/staged'
    raw.mkdir(parents=True)
    rng = np.random.default_rng(20261204)
    for x, y in [(800000, 820000), (800006, 820000), (800000, 820004), (800006, 820004)]:
        data = rng.uniform(0, 4, (8, 12)).astype(np.float32)
        data[2:4, 3:5] = 18
        data[0, 0] = -9999
        data[7, 11] = np.nan
        with rasterio.open(raw/f'tile_{x}_{y}.tif', 'w', driver='GTiff', width=12, height=8, count=1,
                           dtype='float32', crs='EPSG:2326', nodata=-9999,
                           transform=from_origin(x, y+4, .5, .5)) as dst:
            dst.write(data, 1)
    machine = dict(schema='shade-map-machine-1.0', dsm_dir=str(raw), output_root='runs/published',
                   cache_namespace='staged_fixture', workers=1)
    region = dict(schema='shade-map-region-1.0', name='staged', crs='hk1980',
                  lower_left=[800001.3, 820001.1], upper_right=[800011.2, 820007.4],
                  time=dict(mode='instants', instants=list(INSTANTS)))
    return raw, machine, region


def rasters(folder):
    out = {}
    for path in sorted(Path(folder).rglob('*.tif')):
        with rasterio.open(path) as ds:
            out[path.relative_to(folder).as_posix()] = (ds.read(1).tobytes(), tuple(ds.transform)[:6],
                                                        ds.nodata, ds.crs.to_string(), ds.tags())
    return out


def frame_documents(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(Path(folder).rglob('frame.json'))}


def run_variant(machine, region, name, **settings):
    machine = dict(machine, output_root='runs/'+name, **settings)
    region = dict(deepcopy(region), name=name)
    result = run_region(region, machine)
    folder = v1.ROOT/machine['output_root']/name
    return result, folder, verify_run(folder), machine, region


def test_engine_and_adapter_files_unchanged():
    for path, expected in ENGINE_SHA256.items():
        assert hashlib.sha256((CODE/path).read_bytes()).hexdigest() == expected, path
    assert set(ENGINE_FILES) <= set(ENGINE_SHA256)


@pytest.mark.parametrize('key,value', [
    ('stage_grouping', 'bad'), ('stage_grouping', 0), ('stage_grouping', 513), ('stage_grouping', True),
    ('publish_workers', 0), ('publish_workers', 33), ('discard_published_intermediates', 'yes'),
])
def test_new_machine_keys_validated(staged_map, key, value):
    _, machine, _ = staged_map
    machine[key] = value
    with pytest.raises(InvalidInput, match=key):
        machine_config(machine)


def test_new_machine_keys_default_to_f1_order(staged_map):
    _, machine, _ = staged_map
    value = machine_config(machine)
    assert (value['stage_grouping'], value['publish_workers'], value['discard_published_intermediates']) == ('all', 1, False)
    assert not runner.staged(value)
    for change in (dict(stage_grouping='direction'), dict(stage_grouping=2), dict(publish_workers=2),
                   dict(discard_published_intermediates=True)):
        assert runner.staged(machine_config(dict(machine, **change)))


def test_direction_groups():
    city = dict(daylight_reference=v1.DAYLIGHT_REFERENCE, timezone='Asia/Hong_Kong')
    texts = [datetime.fromisoformat(t+'+08:00').isoformat() for t in INSTANTS]
    lat, lon = v1.DAYLIGHT_REFERENCE
    directions = [v1.direction_for(position(datetime.fromisoformat(t), lat, lon).azimuth_deg, STAGE_DIRECTION_METHOD)
                  for t in texts]
    assert directions[0] == directions[1] and len(set(directions)) == 5
    assert stage_groups(texts, 'direction', city) == [texts[:2]] + [[t] for t in texts[2:]]
    assert stage_groups(texts, 2, city) == [texts[0:2], texts[2:4], texts[4:6]]
    assert stage_groups(texts, 'all', city) is None
    # A frame whose direction already occurred joins the current stage; a new date starts one.
    later = texts + [texts[0].replace('12-22', '12-23')]
    assert stage_groups(later, 'direction', city)[-1] == [later[-1]]
    repeated = [texts[2], texts[3], texts[2].replace('10:00', '10:01')]
    groups = stage_groups(repeated, 'direction', city)
    assert groups[-1][-1] == repeated[-1] and sum(map(len, groups)) == 3
    many = [f'2026-12-22T{8 + i // 60:02d}:{i % 60:02d}:00+08:00' for i in range(0, 600, 1)]
    assert all(len(g) <= v1.MAX_FRAMES for g in stage_groups(many, 'direction', city))
    assert all(len(g) <= 512 for g in stage_groups(many, 512, city))


@pytest.mark.parametrize('day', ['2026-06-21', '2026-12-22'])
def test_daylight_stages_keep_engine_instants_and_run_id(staged_map, day):
    _, machine, region = staged_map
    region['time'] = dict(mode='daylight', dates=[day], interval_minutes=60)
    plain = prepare(region, machine)
    split = prepare(region, dict(machine, stage_grouping='direction'))
    assert [f['utc_time'] for f in split.document['frames']] == [f['utc_time'] for f in plain.document['frames']]
    assert split.document['run_id'] == plain.document['run_id']
    assert 'stages' not in plain.document
    stages = split.document['stages']['groups']
    assert sum(s['frames'] for s in stages) == len(plain.document['frames'])
    assert len(stages) == len(split.adapter_plan['sidecar']['time_groups']) > 1
    # Every engine batch belongs to exactly one stage.
    owner = {}
    for q in split.adapter_plan['sidecar']['requests']:
        assert owner.setdefault(q['batch'], q['time_group']) == q['time_group']
    city = dict(timezone='Asia/Hong_Kong', daylight_reference=v1.DAYLIGHT_REFERENCE)
    instants = stage_instants(dict(dates=[day], interval_minutes=60), city)
    assert [v1.normalize_instant(t).utc for t in instants] == [f['utc_time'] for f in plain.document['frames']]


def test_staged_publication_equals_f1_order(staged_map):
    _, machine, region = staged_map
    ref, ref_folder, ref_manifest, *_ = run_variant(machine, region, 'ref')
    assert ref['status'] == 'complete' and ref['published_frames'] == 6
    assert 'pipeline' not in ref_manifest['timings']['invocations'][-1]
    expected, expected_frames = rasters(ref_folder), frame_documents(ref_folder)
    assert len(expected) == 6*(3*len(ref_manifest['cells'])+3)
    shaded = sum(np.frombuffer(v[0], np.uint8).tolist().count(1) for k, v in expected.items() if k.endswith('/shade.tif'))
    assert shaded > 0
    variants = [('direction', dict(stage_grouping='direction')),
                ('pairs_pool', dict(stage_grouping=2, publish_workers=2)),
                ('single_pool_discard', dict(stage_grouping=1, publish_workers=3, discard_published_intermediates=True)),
                ('all_pool', dict(publish_workers=2))]
    for name, settings in variants:
        result, folder, manifest, used_machine, used_region = run_variant(machine, region, name, **settings)
        assert result['status'] == 'complete' and result['published_frames'] == 6
        assert rasters(folder) == expected, name
        assert frame_documents(folder) == expected_frames, name
        assert read_json(folder/'summary.json') == read_json(ref_folder/'summary.json')
        assert (folder/'summary.csv').read_bytes() == (ref_folder/'summary.csv').read_bytes()
        assert manifest['timings']['invocations'][-1]['pipeline']['publish_workers'] == settings.get('publish_workers', 1)
        work = v1.ROOT/'work/runs'/(name+'-'+manifest['run_id'][:12])
        parts = list((work).rglob('part_*'))
        if settings.get('discard_published_intermediates'):
            assert not parts
            assert sum(e.get('action') == 'discarded_intermediates' for e in manifest['publication_events']) == len(manifest['batch_ids'])
        else:
            assert parts
        again = run_region(used_region, used_machine)
        assert again['verified_only']


def test_frames_publish_before_later_stages_compute(staged_map):
    _, machine, region = staged_map
    _, folder, manifest, *_ = run_variant(machine, region, 'order', stage_grouping='direction')
    stage_of = {(e['date'], e['time']): e['stage'] for e in manifest['publication_events']}
    assert sorted(set(stage_of.values())) == [0, 1, 2, 3, 4]
    published = {e['stage']: [] for e in manifest['publication_events']}
    for e in manifest['publication_events']:
        published[e['stage']].append(e['at'])
    batches = {e['stage']: e for e in manifest['engine_events']}
    assert len(manifest['engine_events']) == len(manifest['batch_ids']) == 5
    # The engine may run at most STAGE_LEAD stages ahead of the first unpublished stage.
    for stage, event in batches.items():
        if stage > runner.STAGE_LEAD:
            assert event['started_at'] >= max(published[stage-runner.STAGE_LEAD-1])
    # The first frames are published before the last stage has been computed.
    assert max(published[0]) < batches[4]['finished_at']


def test_resume_after_engine_failure(staged_map, monkeypatch):
    _, machine, region = staged_map
    _, ref_folder, *_ = run_variant(machine, region, 'resume_ref')
    calls = []
    original = v2.run_batch

    def failing(batch_id, **kwargs):
        calls.append(batch_id)
        if len(calls) == 3:
            raise RuntimeError('injected engine failure')
        return original(batch_id, **kwargs)

    monkeypatch.setattr(v2, 'run_batch', failing)
    settings = dict(stage_grouping='direction', publish_workers=2, discard_published_intermediates=True)
    with pytest.raises(RuntimeError, match='injected engine failure'):
        run_variant(machine, region, 'resume', **settings)
    folder = v1.ROOT/'runs/resume/resume'
    manifest = read_json(folder/'run_manifest.json')
    first = [f for f in manifest['frames'] if f['status'] == 'published']
    assert manifest['status'] == 'incomplete' and len(first) == 3
    monkeypatch.setattr(v2, 'run_batch', original)
    result, folder, manifest, *_ = run_variant(machine, region, 'resume', **settings)
    assert result['status'] == 'complete' and result['reused_frames'] == 3
    assert rasters(folder) == rasters(ref_folder)
    assert frame_documents(folder) == frame_documents(ref_folder)
    # Published stages were not computed again.
    computed = [e['stage'] for e in manifest['engine_events'] if e['action'] != 'verify']
    assert sorted(computed) == [0, 1, 2, 3, 4] and len(computed) == len(set(computed))


def test_resume_after_publication_failure(staged_map, monkeypatch):
    _, machine, region = staged_map
    _, ref_folder, *_ = run_variant(machine, region, 'pub_ref')
    calls = []
    original = runner.publish_frame_staged

    def failing(*args, **kwargs):
        calls.append(1)
        if len(calls) == 4:
            raise RuntimeError('injected publication failure')
        return original(*args, **kwargs)

    monkeypatch.setattr(runner, 'publish_frame_staged', failing)
    settings = dict(stage_grouping='direction')
    with pytest.raises(RuntimeError, match='injected publication failure'):
        run_variant(machine, region, 'pub', **settings)
    folder = v1.ROOT/'runs/pub/pub'
    manifest = read_json(folder/'run_manifest.json')
    assert sum(f['status'] == 'published' for f in manifest['frames']) == 3
    monkeypatch.setattr(runner, 'publish_frame_staged', original)
    result, folder, manifest, *_ = run_variant(machine, region, 'pub', **settings)
    assert result['status'] == 'complete' and result['reused_frames'] == 3
    assert rasters(folder) == rasters(ref_folder)
    assert frame_documents(folder) == frame_documents(ref_folder)
    assert not list(folder.rglob('*.partial'))


def test_interrupted_partial_frame_is_redone(staged_map):
    _, machine, region = staged_map
    _, ref_folder, *_ = run_variant(machine, region, 'partial_ref')
    settings = dict(stage_grouping='direction', publish_workers=2)
    _, folder, manifest, used_machine, used_region = run_variant(machine, region, 'partial', **settings)
    # Simulate an interruption between two frames: one frame lost, a stale partial left behind.
    path = folder/'run_manifest.json'
    frame = manifest['frames'][4]
    prefix = frame['date']+'/'+frame['time']+'/'
    manifest['files'] = {k: v for k, v in manifest['files'].items() if not k.startswith(prefix)}
    frame.update(status='pending', files={})
    manifest['status'] = 'incomplete'
    import shutil
    from shade_watch.publish.common import seal
    shutil.move(str(folder/frame['date']/frame['time']), str(folder/frame['date']/(frame['time']+'.partial')))
    path.write_text(json.dumps(seal(manifest)))
    result = run_region(used_region, used_machine)
    assert result['status'] == 'complete' and not list(folder.rglob('*.partial'))
    assert rasters(folder) == rasters(ref_folder)


def test_sea_view_staged_pool_equals_f1_order(staged_map, tmp_path, monkeypatch):
    from shade_watch.city import profiles
    from shade_watch.fill.build import build

    _, machine, region = staged_map
    city = dict(profiles.load_city('hong_kong'), extent=[800000, 820000, 800012, 820008])
    profile_dir = tmp_path/'city_profiles'
    profile_dir.mkdir()
    (profile_dir/'hong_kong.json').write_text(json.dumps(city))
    monkeypatch.setattr(profiles, 'CITY_DIR', profile_dir)
    monkeypatch.setattr('shade_watch.fill.catalogue.DOMAIN_MARGIN_M', 2)
    build(machine)
    region.update(schema='shade-map-region-1.1', dsm_source='sea-2.2')
    region['time'] = dict(mode='instants', instants=INSTANTS[2:5])
    _, ref_folder, ref_manifest, *_ = run_variant(machine, region, 'sea_ref')
    assert ref_manifest['policies']['sea'] == 'SW-SEA-POLICY-2.2'
    _, folder, manifest, *_ = run_variant(machine, region, 'sea_staged', stage_grouping='direction',
                                          publish_workers=2, discard_published_intermediates=True)
    assert manifest['source_identity'] == ref_manifest['source_identity']
    assert rasters(folder) == rasters(ref_folder)
    assert frame_documents(folder) == frame_documents(ref_folder)
