"""Editable target values for one local HMI, keyed by LRO model."""
from copy import deepcopy
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path

from factory_hmi.motor_parameter_catalog import read_catalog_json
from factory_hmi.motor_parameter_contract import LEGACY_SOURCE_SHA256, MODELS, SOURCE_SHA256, sha, validate
from factory_hmi.updates import _atomic_json, _private_directory
from .production_parameters import entries_for, LOCAL_TARGET_SOURCE, validate_target_values


def _defaults_3_0_42(model):
    # This frozen candidate contains the original per-model raw values.
    path = Path(__file__).resolve().parents[1] / 'resources/motor-parameters/candidates-v1.json'
    for template in json.loads(path.read_bytes())['templates']:
        if template['model'] == model and template['source_sha256'] == LEGACY_SOURCE_SHA256:
            return {entry['key']: entry['expected_raw'] for entry in template['entries']}
    raise ValueError(f'{model} 缺少 3.0.42 原始目标参数')


class LocalMotorTargets:
    def __init__(self, root):
        self.root = Path(root)

    def profile(self, model):
        if model not in MODELS:
            raise ValueError('未知电机型号')
        defaults = {e['key']: e['expected_raw'] for e in entries_for(model, 109)}
        base = sha([model, SOURCE_SHA256, defaults])
        try:
            saved = read_catalog_json(self.root / f'{model}.json')
        except FileNotFoundError:
            saved = dict(model=model, base=base, revision=base, saved_at=None, values=deepcopy(defaults))
        else:
            if (not isinstance(saved, dict) or saved.get('model') != model
                    or set(saved) != {'model', 'base', 'revision', 'saved_at', 'values'}
                    or not isinstance(saved['saved_at'], str) or not isinstance(saved['revision'], str)):
                raise ValueError(f'{model} 的本机目标文件格式无效')
            if saved['revision'] != sha([saved['base'], saved['saved_at'], saved['values']]):
                raise ValueError(f'{model} 的本机目标校验失败，请核对保存文件')
            if saved['base'] != base:
                previous = _defaults_3_0_42(model)
                if saved['base'] != sha([model, LEGACY_SOURCE_SHA256, previous]):
                    raise ValueError(f'{model} 的本机目标与当前基础参数不匹配')
                validate_target_values(previous, saved['values'])
                # 3.0.42 stored a full snapshot. Carry forward operator overrides
                # and let previously unmodified items follow the new defaults.
                values = deepcopy(defaults)
                values.update({k: v for k, v in saved['values'].items() if v != previous[k]})
                saved.update(base=base, values=values, revision=sha([base, saved['saved_at'], values]),
                             needs_migration=True)
            validate_target_values(defaults, saved['values'])
        return dict(saved, defaults=defaults)

    def save(self, model, revision, values):
        if model not in MODELS:
            raise ValueError('未知电机型号')
        root = _private_directory(self.root)
        fd = os.open(root / 'targets.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current = self.profile(model)
            if current['revision'] != revision:
                raise ValueError('该型号目标已在另一窗口更改，请重新打开编辑器')
            validate_target_values(current['defaults'], values)
            if current['values'] == values and not current.get('needs_migration'):
                return current
            saved_at = datetime.now(timezone.utc).isoformat()
            saved = dict(model=model, base=current['base'], saved_at=saved_at, values=values,
                         revision=sha([current['base'], saved_at, values]))
            _atomic_json(root / f'{model}.json', saved)
            return dict(saved, defaults=current['defaults'])

    def apply(self, builtin):
        template = deepcopy(builtin['template'])
        profile = self.profile(template['model'])
        if profile['saved_at'] is None:
            return builtin
        for entry in template['entries']:
            entry['expected_raw'] = profile['values'][entry['key']]
        template.update(template_id=sha([builtin['sha256'], profile['revision'], template['entries']])[:32],
                        version='local-' + profile['revision'][:16], source='本机编辑目标；协议来自内置产线脚本',
                        confirmation=dict(evidence_sha256=sha(profile['values']), notes='本机操作员保存目标数值'))
        validate(template, published=True)
        return dict(template=template, sha256=sha(template), published_by='本机操作员',
                    published_at=profile['saved_at'], execution_source=LOCAL_TARGET_SOURCE,
                    base_template_sha256=builtin['sha256'])
