'''Which version-control system a repo uses (docs/todo/vcs-backends-plan.md phase 1, decisions 4, 5
and 11): read from the checkout, settled by `vcs-preference:` when it holds two, said by the source
(`vcs:`, a scheme, a local path's checkout, a git-hosted address) before a first clone — and the
plain refusals for a system no backend drives (every known one has a backend now, so these take
Subversion's away — `undriven`): its plugin is reported, never half-synced; its copy counts as work
nobody may delete; `check` says so; `set-source` to another system re-clones.'''

import shutil
import subprocess

import pytest

from configsys import layers, plugins, primarygit, vcs
from configsys.app import main
from configsys.runner import Runner
from configsys.vcs import base

needs_git = [pytest.mark.skipif(shutil.which('git') is None, reason='git not available'),
             pytest.mark.real_runner]


@pytest.fixture
def undriven(monkeypatch):
    '''Subversion as a system no backend drives (as one a plugin backend would add, not registered).'''
    monkeypatch.delitem(vcs.BACKENDS, 'svn')


def _git(cwd, *a):
    return subprocess.run(['git', *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


# -- reading a checkout -------------------------------------------------------------------------

def test_every_known_system_is_detected_by_its_marker(tmp_path):
    for name, marker in (('git', '.git'), ('hg', '.hg'), ('jj', '.jj'), ('fossil', '.fslckout'),
                         ('svn', '.svn'), ('cvs', 'CVS')):
        d = tmp_path / name
        (d / marker).mkdir(parents=True)
        assert vcs.detect(d) == name and vcs.present(d) == [name]


def test_a_p4_workspace_is_found_by_its_config_file(tmp_path, monkeypatch):
    monkeypatch.setenv('P4CONFIG', '.p4rc')
    (tmp_path / '.p4rc').write_text('P4CLIENT=x\n')
    assert vcs.detect(tmp_path) == 'p4'


def test_a_colocated_jj_repo_is_driven_by_the_preferred_system(tmp_path):
    (tmp_path / '.git').mkdir()
    (tmp_path / '.jj').mkdir()
    assert vcs.present(tmp_path) == ['git', 'jj']
    assert vcs.detect(tmp_path) == 'git'                # the default order: git first
    assert vcs.detect(tmp_path, ['jj', 'git']) == 'jj'
    assert vcs.backend_for(tmp_path, ['jj']) is vcs.Jj
    vcs.use_preference(['jj'])                          # the loaded config's, when none is handed in
    try:
        assert vcs.detect(tmp_path) == 'jj'
    finally:
        vcs.use_preference(None)


def test_an_svn_checkout_is_known_but_has_no_backend(tmp_path, undriven):
    (tmp_path / '.svn').mkdir()
    assert vcs.detect(tmp_path) == 'svn' and vcs.backend_for(tmp_path) is None
    assert vcs.unsupported('svn') == "configsys can't drive Subversion repositories yet"
    assert 'isn\'t a version-control system configsys knows' in vcs.unsupported('bzr')
    assert vcs.unsupported('git') is None and vcs.unsupported('hg') is None
    for marker, cls in (('.hg', vcs.Hg), ('.jj', vcs.Jj), ('.fslckout', vcs.Fossil)):
        d = tmp_path / marker[1:]
        d.mkdir()
        (d / marker).mkdir() if marker != '.fslckout' else (d / marker).write_text('')
        assert vcs.backend_for(d) is cls


# -- a source that isn't cloned yet ---------------------------------------------------------------

@pytest.mark.parametrize('source, declared, pref, want', [
    ('github:me/p', None, None, ('git', 'git-hosted')),
    ('git@host:me/p.git', None, None, ('git', 'git-hosted')),
    ('https://example.org/x.git', None, None, ('git', 'git-hosted')),
    ('https://example.org/x', None, None, ('git', 'preference')),
    ('https://example.org/x', None, ['svn', 'git'], ('svn', 'preference')),
    ('https://example.org/x', None, ['hg', 'git'], ('hg', 'preference')),
    ('github:me/p', None, ['jj', 'git'], ('jj', 'git-hosted')),              # jj speaks git
    ('hg+https://example.org/x', None, None, ('hg', 'scheme')),
    ('svn://example.org/repo/trunk', None, None, ('svn', 'scheme')),
    ('svn+ssh://example.org/repo', None, None, ('svn', 'scheme')),
    (':pserver:anon@example.org:/cvs', None, None, ('cvs', 'scheme')),
    ('fossil+https://example.org/x', None, None, ('fossil', 'scheme')),
    ('https://example.org/x', 'hg', None, ('hg', 'declared')),
])
def test_what_a_source_says(source, declared, pref, want):
    assert vcs.for_source(source, declared, pref) == want


def test_a_local_path_source_says_it_through_its_checkout(tmp_path):
    (tmp_path / '.hg').mkdir()
    assert vcs.for_source(str(tmp_path), local_path=tmp_path) == ('hg', 'checkout')


def test_the_tool_gets_the_url_without_an_explicit_prefix():
    assert vcs.SYSTEMS['hg'].tool_url('hg+https://x/y') == 'https://x/y'
    assert vcs.SYSTEMS['svn'].tool_url('svn+ssh://h/r') == 'svn+ssh://h/r'      # svn's own scheme
    assert plugins.clone_url('git+https://h/r.git') == 'https://h/r.git'
    assert plugins.clone_url('github:me/p') == 'https://github.com/me/p.git'


def test_a_missing_tool_names_the_component_that_installs_it(monkeypatch):
    monkeypatch.setattr(base.shutil, 'which', lambda tool: None)
    assert vcs.SYSTEMS['hg'].missing() == ("Mercurial (`hg`) isn't installed — `configsys install "
                                           "mercurial`, or install it any way you like")


def test_preference_order_fills_in_the_rest():
    assert base.preference_order(['hg', 'nope']) == ['hg', 'git', 'jj', 'fossil', 'svn', 'p4', 'cvs']
    assert base.unknown_preferences(['git', 'bzr']) == ['bzr']


# -- sync refuses what it can't drive, before running anything ------------------------------------

def test_sync_reports_an_svn_source_and_runs_nothing(tmp_path, undriven):
    r = Runner(pretend=True)
    out = plugins.sync(r, tmp_path / 'plugins', [{'source': 'svn://example.org/thing', 'ref': None}])
    assert out == [('thing', "failed (configsys can't drive Subversion repositories yet)")]
    assert r.calls == []
    assert not plugins.sync_succeeded(out[0][1])


def test_sync_says_how_to_get_a_missing_git(tmp_path, monkeypatch):
    monkeypatch.setattr(base.shutil, 'which', lambda tool: None)
    r = Runner(pretend=True)
    out = plugins.sync(r, tmp_path / 'plugins', [{'source': 'github:me/p', 'ref': None}])
    assert out[0][1].startswith("failed (git (`git`) isn't installed — `configsys install git`")
    assert r.calls == []


def test_an_existing_svn_copy_is_never_synced_as_git(tmp_path, undriven):
    (tmp_path / 'plugins' / 'p' / '.svn').mkdir(parents=True)
    r = Runner(pretend=True)
    out = plugins.sync(r, tmp_path / 'plugins', [{'source': 'github:me/p', 'ref': None}])
    assert 'Subversion' in out[0][1] and r.calls == []


def test_the_vcs_field_round_trips_through_the_config(tmp_path):
    cfg = tmp_path / 'configsys.hu'
    cfg.write_text('{\n    plugins: [\n        { source: "https://example.org/x" }\n    ]\n}\n')
    decls = plugins.declared(cfg)
    decls[0]['vcs'] = 'hg'
    plugins.set_declared(cfg, decls)
    assert 'vcs: hg' in cfg.read_text()
    assert plugins.declared(cfg) == [{'source': 'https://example.org/x', 'ref': None, 'vcs': 'hg'}]


# -- check, local work, the setting ---------------------------------------------------------------

def test_check_lines_for_plugins_version_control(tmp_path, undriven):
    pdir = tmp_path / 'plugins'
    (pdir / 'a' / '.git').mkdir(parents=True)
    (pdir / 'b' / '.svn').mkdir(parents=True)
    decls = [{'source': 'github:me/a', 'ref': None, 'vcs': 'hg'},        # contradicted by its copy
             {'source': 'github:me/b', 'ref': None, 'primary': True},    # a Subversion copy
             {'source': 'https://example.org/c', 'ref': None, 'vcs': 'bzr'},
             {'source': 'svn://example.org/d', 'ref': None}]
    lines = plugins.vcs_warnings(pdir, decls)
    assert lines[0] == ('plugin a: `vcs: hg`, but its synced copy is a git checkout — configsys goes '
                        'by the checkout')
    assert lines[1] == ("plugin b: configsys can't drive Subversion repositories yet, so it is not "
                        "synced or committed to")
    assert lines[2].startswith("plugin c: `vcs: bzr` isn't a version-control system configsys knows")
    assert lines[3] == "plugin d: configsys can't drive Subversion repositories yet, so it is not synced"
    assert len(lines) == 4


def test_a_copy_configsys_cant_inspect_counts_as_work(tmp_path, undriven):
    (tmp_path / '.svn').mkdir()
    assert primarygit.local_work(tmp_path) == [
        "it is a Subversion checkout configsys can't inspect yet, so whatever it holds counts as work"]


def test_the_setting_reads_and_check_flags_unknown_names(tmp_path, capsys):
    home = tmp_path / 'home'
    base_argv = ['--home', str(home), '--os', 'pop', '-q']
    assert main(base_argv + ['config', 'set', 'vcs-preference', 'hg', 'bzr', 'git']) == 0
    cfg = home / '.config' / 'configsys' / 'configsys.hu'
    assert layers.read_setting(cfg, 'vcs-preference') == ['hg', 'bzr', 'git']
    capsys.readouterr()
    main(base_argv + ['check'])
    assert 'vcs-preference: bzr — not a version-control system configsys knows' in capsys.readouterr().out


# -- set-source to another system: a fresh clone, the old copy kept --------------------------------

@needs_git[0]
@needs_git[1]
def test_set_source_to_another_system_reclones_and_keeps_the_old_copy(tmp_path, capsys):
    home = tmp_path / 'home'
    argv = ['--home', str(home), '--os', 'pop', '-q']
    new = tmp_path / 'src' / 'thing'                      # the new source: a local git repository
    new.mkdir(parents=True)
    (new / 'plugin.hu').write_text('{ name: thing  requires-abi: 1  data: [ p.hu ] }\n')
    (new / 'p.hu').write_text('{ }\n')
    _git(new, 'init', '-q', '-b', 'main'); _git(new, 'add', '-A'); _git(new, 'commit', '-qm', 'A')
    cfg = home / '.config' / 'configsys' / 'configsys.hu'
    cfg.parent.mkdir(parents=True)
    cfg.write_text('{\n    plugins: [\n        { source: "hg+https://example.org/thing" }\n    ]\n}\n')
    old = home / '.config' / 'configsys' / 'plugins' / 'thing'
    (old / '.hg').mkdir(parents=True)                      # its synced copy: a Mercurial checkout
    (old / 'notes.txt').write_text('mine\n')
    assert main(argv + ['plugin', 'set-source', 'thing', str(new)]) == 0
    out = capsys.readouterr().out
    assert (old / '.git').is_dir() and not (old / '.hg').exists()          # cloned afresh, in git
    kept = [p for p in old.parent.iterdir() if p.name.startswith('thing.replaced-')]
    assert len(kept) == 1 and (kept[0] / 'notes.txt').read_text() == 'mine\n'
    assert 'history is not converted' in out
    assert [d['source'] for d in plugins.declared(cfg)] == [str(new)]


def test_a_plugins_identity_ignores_any_systems_metadata(tmp_path):
    (tmp_path / 'plugin.hu').write_text('{ name: p  requires-abi: 1 }\n')
    before = plugins.plugin_identity(tmp_path)
    for marker in ('.git', '.hg', '.jj', '.svn', 'CVS', '.fslckout'):
        (tmp_path / marker).mkdir()
        (tmp_path / marker / 'x').write_text('metadata\n')
    assert plugins.plugin_identity(tmp_path) == before
