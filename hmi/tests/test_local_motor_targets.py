"""Model-local storage and actual target handling through a simulated update."""
from copy import deepcopy
import json

import pytest

from factory_hmi.core.local_motor_targets import LocalMotorTargets
from factory_hmi.core.production_parameters import LOCAL_TARGET_SOURCE, SOURCE_KIND
from factory_hmi.gateway.motor_parameters import LocalTemplates
from factory_hmi.motor_parameter_contract import LEGACY_SOURCE_SHA256, MODELS, sha
from test_production_parameters import finish, make_production_task, obs, wait


def test_saved_targets_are_local_to_the_model_and_survive_reopening(tmp_path):
    root = tmp_path / 'targets'
    store = LocalMotorTargets(root)
    model = MODELS[1]
    initial = store.profile(model)
    values = dict(initial['values'], kt=[201], pn_0402=[400])
    catalog = LocalTemplates(None, root=root)
    original = catalog.query(obs(model=model))[0]
    store.save(model, initial['revision'], values)
    assert LocalMotorTargets(root).profile(model)['values'] == values
    assert catalog.query(obs(model=MODELS[0]))[0]['execution_source'] == SOURCE_KIND
    custom = catalog.query(obs(model=model))[0]
    assert custom['base_template_sha256'] == original['sha256']
    assert custom['execution_source'] == LOCAL_TARGET_SOURCE
    assert catalog.query(dict(obs(model=model), hardware='other')) == []
    with pytest.raises(ValueError):
        catalog.get(original['template']['template_id'], obs(model=model))
    legacy = catalog.query(obs(model=model, generation=108))[0]['template']
    assert len(legacy['entries']) == 8 and legacy['entries'][0]['expected_raw'] == [201]
    assert not any(e['key'].startswith('pn_') for e in legacy['entries'])
    with pytest.raises(ValueError, match='另一窗口'):
        store.save(model, initial['revision'], initial['values'])
    saved = root / f'{model}.json'
    damaged = json.loads(saved.read_text())
    damaged['values']['kt'] = [190]
    saved.write_text(json.dumps(damaged))
    with pytest.raises(ValueError, match='校验失败'):
        catalog.query(obs(model=model))


@pytest.mark.parametrize('model', MODELS)
def test_3_0_42_profile_migrates_on_explicit_save(tmp_path, model):
    store = LocalMotorTargets(tmp_path)
    defaults = store.profile(model)['defaults']
    old = {k: v for k, v in defaults.items() if k not in ('pn_0e79', 'pn_0e7a')}
    old.update(pn_0402=[300], pn_0403=[300])
    base = sha([model, LEGACY_SOURCE_SHA256, old])
    old_values = dict(old, kt=[215], pn_0403=[326])
    date = '2026-12-07T00:00:00+00:00'
    revision = sha([base, date, old_values])
    path = tmp_path / f'{model}.json'
    legacy = dict(model=model, base=base, saved_at=date, values=old_values, revision=revision)
    path.write_text(json.dumps(legacy))
    current = store.profile(model)
    expected = dict(old_values, pn_0402=[400], pn_0e79=[1000], pn_0e7a=[93])
    assert current['values'] == expected and current['needs_migration']
    assert json.loads(path.read_text()) == legacy
    with pytest.raises(ValueError, match='另一窗口'):
        store.save(model, revision, old_values)
    store.save(model, current['revision'], expected)
    saved = LocalMotorTargets(tmp_path).profile(model)
    assert saved['values'] == expected and not saved.get('needs_migration')
    assert json.loads(path.read_text())['base'] == saved['base'] != base
    with pytest.raises(ValueError, match='另一窗口'):
        store.save(model, current['revision'], expected)
    path.write_text(json.dumps(dict(legacy, values=dict(old_values, kt=[211]))))
    with pytest.raises(ValueError, match='校验失败'):
        store.profile(model)


@pytest.mark.parametrize('changes', [
    {'kt': [True]}, {'kt': [1.5]}, {'kt': [65536]}, {'pn_0402': [2**32]},
    {'pn_0e78': [1000]}, {'pos': [40, -40]}, {'kp': [2]}, {'cur': [-32769, 1]},
])
def test_invalid_targets_do_not_replace_previous_file(tmp_path, changes):
    store = LocalMotorTargets(tmp_path)
    p = store.profile(MODELS[0])
    saved = store.save(MODELS[0], p['revision'], dict(p['values'], kt=[200]))
    with pytest.raises(ValueError):
        store.save(MODELS[0], saved['revision'], dict(saved['values'], **changes))
    assert store.profile(MODELS[0]) == saved


def test_mock_write_and_power_readback_use_confirmed_local_values(tmp_path):
    task, selections, device, events, _ = make_production_task(tmp_path / 'jobs', n=1)
    root = tmp_path / 'targets'
    catalog = LocalTemplates(None, root=root)
    task.local_template = catalog.get
    store = LocalMotorTargets(root)
    model = task.targets()[0]['model']
    profile = store.profile(model)
    values = dict(profile['values'], kt=[188], pos=[-1234, 1256], can_timeout=[250],
                  pn_0402=[405], pn_0403=[423], pn_0e79=[1005], pn_0e7a=[99], pn_0e71=[73], pn_0401=[4294967295])
    first = store.save(model, profile['revision'], values)
    assert events == []
    def read_preview():
        selections[0]['template_id'] = catalog.query(obs(model=model))[0]['template']['template_id']
        task.read(selections, local=True)
        j = finish(task)
        assert j['status'] == 'checked_with_differences', j.get('error')
        return task.preview(j['job_id'], selections=selections, local=True)
    try:
        plan = read_preview()
        updated = dict(values, kt=[199])
        before = deepcopy(device)
        store.save(model, first['revision'], updated)
        with pytest.raises(ValueError):
            task.start(plan['preview_id'], True, local=True)
        assert device == before
        plan = read_preview()
        task.start(plan['preview_id'], True, local=True)
        pending = wait(task, 'awaiting_power')
        assert device[1] == updated
        task.acknowledge(pending['job_id'], local=True)
        task.readback(pending['job_id'], local=True)
        done = finish(task)
        assert done['status'] == 'verified'
        row = done['targets'][0]
        assert all(i['immediate']['target_sha256'] == row['template_record']['sha256']
                   and i['post_power']['raw'] == updated[i['key']] for i in row['items'])
    finally:
        task.cancel()
