'''Every core version-control system is consciously placed — the enforcement half of the /add-vcs
skill (.claude/skills/add-vcs/SKILL.md). Adding, renaming or removing a backend fails here until each
touchpoint is updated; each failure names the skill section that says how. TOUCHPOINTS also fails
when a code symbol the skill points at is renamed, so the playbook can't silently rot.'''

import importlib
import re
from pathlib import Path

import pytest

from configsys import vcs
from configsys.vcs import base

ROOT = Path(__file__).resolve().parent.parent
SKILL = '.claude/skills/add-vcs/SKILL.md'
CORE = sorted(vcs.BUILTIN)

TOUCHPOINTS = [
    ('configsys.vcs', 'BACKENDS'),
    ('configsys.vcs', 'register_vcs'),
    ('configsys.vcs', 'contract_gaps'),
    ('configsys.vcs.base', 'SYSTEMS'),
    ('configsys.vcs.base', 'DEFAULT_PREFERENCE'),
    ('configsys.vcs.base', 'CAPABILITIES'),
    ('configsys.vcs.held', 'HeldVcs'),
    ('configsys.plugins', 'load_code'),
]

# the file holding each system's primary scenarios (git's predate the per-backend files)
TEST_FILE = {'git': 'test/test_primary_push.py'}


def _see(section):
    return f'— see {SKILL} §{section}'


def _read(rel):
    return (ROOT / rel).read_text(encoding='utf-8')


@pytest.mark.parametrize('module, symbol', TOUCHPOINTS)
def test_every_symbol_the_skill_names_exists(module, symbol):
    assert hasattr(importlib.import_module(module), symbol), f'{module}.{symbol} {_see(3)}'
    assert symbol in _read(SKILL), f'{SKILL} no longer names {symbol}'


def test_core_systems_are_exactly_the_default_preference():
    assert sorted(base.DEFAULT_PREFERENCE) == CORE, _see(3)
    assert set(base.SYSTEMS) >= set(CORE), _see(3)


@pytest.mark.parametrize('name', CORE)
def test_each_system_installs_from_the_catalog(name):
    comp = base.SYSTEMS[name].component
    assert re.search(rf'^ {{8}}{re.escape(comp)}:\s*{{', _read('routes.hu'), re.M), \
        f'{name}: no catalog component {comp!r} {_see(1)}'


@pytest.mark.parametrize('name', CORE)
def test_each_system_has_its_scenarios_and_runs_somewhere(name):
    rel = TEST_FILE.get(name, f'test/test_vcs_{name}.py')
    assert (ROOT / rel).is_file(), f'{name}: no {rel} {_see(4)}'
    if name not in TEST_FILE:                     # the podman harness has every non-host tool
        assert rel in _read('test/run-vcs-in-podman.sh'), f'{rel} not in run-vcs-in-podman.sh {_see(4)}'


@pytest.mark.parametrize('name', CORE)
def test_each_building_system_is_in_the_build_scenarios(name):
    if not vcs.BACKENDS[name].sync_class.builds:
        assert vcs.BACKENDS[name].sync_class.build_refusal, _see(2)
        return
    assert re.search(rf"tool, name = '[^']+', '{name}'", _read('test/test_vcs_builds.py')), \
        f'{name} builds but test_vcs_builds.py has no Upstream for it {_see(4)}'


@pytest.mark.parametrize('name', CORE)
def test_each_system_is_documented(name):
    label = base.SYSTEMS[name].label
    plugins_md = _read('docs/plugins.md')
    assert re.search(rf'^\| {re.escape(label)} \(`{name}`\) \|', plugins_md, re.M), \
        f'{name}: no row in the docs/plugins.md systems table {_see(5)}'
    assert name in _read('docs/config-format.md').split('vcs-preference', 1)[1][:400], \
        f'{name}: not in docs/config-format.md vcs-preference default {_see(5)}'
    known = re.search(r'knows ([a-z0-9/]+) by sight', _read('CLAUDE.md'))
    assert known and name in known.group(1).split('/'), f'{name}: CLAUDE.md does not name it {_see(5)}'
