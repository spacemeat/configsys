'''Upstream builds from every version-control system that builds (docs/done/vcs-backends-plan.md
phase 4): a source binding's `repo:` (and a go-install checkout's) is fetched by its system's
backend — `vcs:`, else the URL's scheme, else git — through the same ownership rules git always had:
a tree configsys made is PRISTINE at the ref on every build (edits refused unless --force, ignored
build files gone, configsys's markers kept), a tree you adopted is only updated and never cleaned
or deleted, a changed system clones afresh, and `check` names a missing tool. Each system runs
against a real upstream in the test's temp dir; a missing tool skips (bash
test/run-vcs-in-podman.sh has them all).'''

import os
import shutil
import subprocess

import pytest

from configsys import routecheck, vcs
from configsys.componentObj import ResolvedComponent
from configsys.drivers.go_install import GoInstall
from configsys.drivers.source import Source
from configsys.paths import Paths
from configsys.routes import Binding
from configsys.runner import Runner


def _run(cwd, *argv, env=None):
    e = dict(os.environ, HGPLAIN='1', LC_ALL='C', **(env or {}))
    e.pop('CVSROOT', None)
    return subprocess.run(list(argv), cwd=cwd, check=True, capture_output=True, text=True, env=e).stdout


class Upstream:
    '''A repository holding `config.def.h` ('default'), ignoring `build/`, tagged `v1`.'''
    tool = None

    def __init__(self, tmp):
        self.tmp = tmp


class GitUp(Upstream):
    tool, name = 'git', 'git'

    def make(self):
        up = self.up = self.tmp / 'up-git'
        up.mkdir()
        _run(up, 'git', 'init', '-q', '-b', 'main')
        (up / 'config.def.h').write_text('default\n')
        (up / '.gitignore').write_text('build/\n')
        _run(up, 'git', 'add', '-A')
        _run(up, 'git', 'commit', '-qm', 'init')
        _run(up, 'git', 'tag', 'v1')
        return {'repo': str(up)}

    def commit(self, text):
        (self.up / 'config.def.h').write_text(text)
        _run(self.up, 'git', 'commit', '-qam', 'moves')

    def clone_by_hand(self, dest):
        _run(dest.parent, 'git', 'clone', '-q', str(self.up), dest.name)


class HgUp(Upstream):
    tool, name = 'hg', 'hg'

    def make(self):
        up = self.up = self.tmp / 'up-hg'
        up.mkdir()
        _run(up, 'hg', 'init')
        (up / 'config.def.h').write_text('default\n')
        (up / '.hgignore').write_text('syntax: glob\nbuild/\n')
        _run(up, 'hg', 'add', '-q')
        _run(up, 'hg', 'commit', '-q', '-u', 'tester', '-m', 'init')
        _run(up, 'hg', 'tag', '-u', 'tester', 'v1')
        return {'repo': str(up), 'vcs': 'hg'}

    def commit(self, text):
        (self.up / 'config.def.h').write_text(text)
        _run(self.up, 'hg', 'commit', '-q', '-u', 'tester', '-m', 'moves')

    def clone_by_hand(self, dest):
        _run(dest.parent, 'hg', 'clone', '-q', str(self.up), dest.name)


class SvnUp(Upstream):
    tool, name = 'svn', 'svn'

    def make(self):
        repo = self.tmp / 'svnrepo'
        _run(self.tmp, 'svnadmin', 'create', str(repo))
        self.url = f'file://{repo}'
        _run(self.tmp, 'svn', 'mkdir', '-q', '-m', 'layout', f'{self.url}/trunk', f'{self.url}/tags',
             f'{self.url}/branches')
        wc = self.wc = self.tmp / 'svnwc'
        _run(self.tmp, 'svn', 'checkout', '-q', f'{self.url}/trunk', str(wc))
        (wc / 'config.def.h').write_text('default\n')
        _run(wc, 'svn', 'add', '-q', 'config.def.h')
        _run(wc, 'svn', 'propset', '-q', 'svn:ignore', 'build', '.')
        _run(wc, 'svn', 'commit', '-q', '-m', 'init')
        _run(wc, 'svn', 'copy', '-q', '-m', 'tag', f'{self.url}/trunk', f'{self.url}/tags/v1')
        return {'repo': f'svn+{self.url}/trunk'}            # the scheme says it: no `vcs:`

    def commit(self, text):
        (self.wc / 'config.def.h').write_text(text)
        _run(self.wc, 'svn', 'commit', '-q', '-m', 'moves')

    def clone_by_hand(self, dest):
        _run(dest.parent, 'svn', 'checkout', '-q', f'{self.url}/trunk', dest.name)


class FossilUp(Upstream):
    tool, name = 'fossil', 'fossil'
    env = {'USER': 'tester'}

    def make(self):
        self.repo = self.tmp / 'up.fossil'
        _run(self.tmp, 'fossil', 'init', str(self.repo), env=self.env)
        wc = self.wc = self.tmp / 'fossilwc'
        wc.mkdir()
        _run(wc, 'fossil', 'open', str(self.repo), env=self.env)
        (wc / 'config.def.h').write_text('default\n')
        (wc / '.fossil-settings').mkdir()
        (wc / '.fossil-settings' / 'ignore-glob').write_text('build/*\n')
        _run(wc, 'fossil', 'add', '--dotfiles', 'config.def.h', '.fossil-settings', env=self.env)
        _run(wc, 'fossil', 'commit', '-m', 'init', '--tag', 'v1', '--no-warnings', env=self.env)
        return {'repo': str(self.repo), 'vcs': 'fossil'}

    def commit(self, text):
        (self.wc / 'config.def.h').write_text(text)
        _run(self.wc, 'fossil', 'commit', '-m', 'moves', '--no-warnings', env=self.env)

    def clone_by_hand(self, dest):
        dest.mkdir()
        _run(dest, 'fossil', 'clone', str(self.repo), str(dest / '.mine.fossil'), env=self.env)
        _run(dest, 'fossil', 'open', '.mine.fossil', env=self.env)
        _run(dest, 'fossil', 'user', 'default', 'tester', env=self.env)   # as $USER would on a desk


class CvsUp(Upstream):
    tool, name = 'cvs', 'cvs'

    def make(self):
        self.root = str(self.tmp / 'cvsroot')
        _run(self.tmp, 'cvs', '-d', self.root, 'init')
        imp = self.tmp / 'cvsimport'
        imp.mkdir()
        (imp / 'config.def.h').write_text('default\n')
        (imp / '.cvsignore').write_text('build\n')
        _run(imp, 'cvs', '-q', '-d', self.root, 'import', '-m', 'init', 'dwm', 'vendor', 'start')
        _run(self.tmp, 'cvs', '-q', '-d', self.root, 'rtag', 'v1', 'dwm')
        _run(self.tmp, 'cvs', '-q', '-d', self.root, 'checkout', '-d', 'cvswc', 'dwm')
        self.wc = self.tmp / 'cvswc'
        return {'repo': f':local:{self.root}/dwm'}

    def commit(self, text):
        (self.wc / 'config.def.h').write_text(text)
        _run(self.wc, 'cvs', '-q', 'commit', '-m', 'moves')

    def clone_by_hand(self, dest):
        _run(dest.parent, 'cvs', '-q', '-d', self.root, 'checkout', '-d', dest.name, 'dwm')


SYSTEMS = [GitUp, HgUp, SvnUp, FossilUp, CvsUp]


@pytest.fixture(params=SYSTEMS, ids=lambda c: c.name)
def upstream(request, tmp_path):
    cls = request.param
    if shutil.which(cls.tool) is None:
        pytest.skip(f'{cls.tool} not available')
    if cls is SvnUp and shutil.which('svnadmin') is None:
        pytest.skip('svnadmin not available')
    up = cls(tmp_path)
    up.fields = up.make()
    return up


def _setup(tmp_path, up, *, adopt=False, force=False, **fields):
    paths = Paths(env={'CONFIGSYS_HOME': str(tmp_path / 'home')})
    paths.source_adopt, paths.install_force = adopt, force
    f = dict(up.fields, build='true')
    f.update(fields)
    rc = ResolvedComponent(key='source\\dwm', driver='source', comp='dwm', fields=f)
    return Source(Runner(), paths=paths), rc, tmp_path / 'home' / 'src' / 'dwm'


def _ok(res):
    assert res.ok, (res.output, getattr(res, 'stderr', ''))


pytestmark = pytest.mark.real_runner


def test_install_clones_with_the_right_system_and_records_it(tmp_path, upstream):
    drv, rc, src = _setup(tmp_path, upstream)
    _ok(drv.install(rc))
    assert vcs.detect(src) == upstream.name
    assert (src / 'config.def.h').read_text() == 'default\n'
    assert (src / '.configsys-dwm.cloned').exists() and (src / '.configsys-dwm.version').exists()


def test_upgrade_follows_the_remote_line_and_a_tag_stays_put(tmp_path, upstream):
    drv, rc, src = _setup(tmp_path, upstream)
    _ok(drv.install(rc))
    upstream.commit('newer\n')
    _ok(drv.upgrade(rc))
    assert (src / 'config.def.h').read_text() == 'newer\n'
    drv, rc, src = _setup(tmp_path, upstream, ref='v1')
    _ok(drv.install(rc))
    assert (src / 'config.def.h').read_text() == 'default\n'


def test_a_rebuild_starts_pristine_but_keeps_configsys_markers(tmp_path, upstream):
    drv, rc, src = _setup(tmp_path, upstream)
    _ok(drv.install(rc))
    (src / 'build').mkdir()
    (src / 'build' / 'CMakeCache.txt').write_text('stale\n')        # ignored: not a local change
    _ok(drv.install(rc))
    assert not (src / 'build').exists()
    assert (src / '.configsys-dwm.cloned').exists() and (src / '.configsys-dwm.version').exists()


def test_local_changes_are_refused_then_discarded_by_force(tmp_path, upstream):
    drv, rc, src = _setup(tmp_path, upstream)
    _ok(drv.install(rc))
    (src / 'config.def.h').write_text('my edit\n')
    assert not drv.install(rc).ok
    assert (src / 'config.def.h').read_text() == 'my edit\n'
    drv.uninstall(rc)
    assert src.exists()                                             # dirty: kept
    drv, rc, src = _setup(tmp_path, upstream, force=True)
    _ok(drv.install(rc))
    assert (src / 'config.def.h').read_text() == 'default\n'
    drv.uninstall(rc)
    assert not src.exists()                                         # ours and clean: removed


def test_an_adopted_tree_is_driven_by_its_own_system_never_cleaned_or_deleted(tmp_path, upstream):
    drv, rc, src = _setup(tmp_path, upstream)
    src.parent.mkdir(parents=True)
    upstream.clone_by_hand(src)
    (src / 'config.h').write_text('my config\n')
    assert not drv.install(rc).ok                                   # not ours: refused
    drv, rc, src = _setup(tmp_path, upstream, adopt=True, vcs=None, repo='https://nowhere.example/x.git')
    _ok(drv.install(rc))                                            # the disk says the system
    assert (src / 'config.h').read_text() == 'my config\n'
    drv.uninstall(rc)
    assert (src / 'config.h').exists()


def test_a_tree_made_by_another_system_is_cloned_afresh(tmp_path, upstream):
    if upstream.name == 'git':
        pytest.skip('the starting system')
    git = GitUp(tmp_path)
    git.fields = git.make()
    drv, rc, src = _setup(tmp_path, git)
    _ok(drv.install(rc))
    (src / 'config.def.h').write_text('my edit\n')
    drv, rc, src = _setup(tmp_path, upstream)
    assert not drv.install(rc).ok and vcs.detect(src) == 'git'     # local changes: refused, untouched
    (src / 'config.def.h').write_text('default\n')
    _ok(drv.install(rc))
    assert vcs.detect(src) == upstream.name and (src / '.configsys-dwm.cloned').exists()
    assert not (src / '.git').exists()


# -- no tool needed ---------------------------------------------------------------------------------

def _rc(**fields):
    return ResolvedComponent(key='source\\dwm', driver='source', comp='dwm',
                             fields=dict({'build': 'true'}, **fields))


@pytest.mark.parametrize('fields, words', [
    ({'repo': 'https://example.org/x'}, ['git clone https://example.org/x']),
    ({'repo': 'hg+https://example.org/x'}, ['clone --quiet --noupdate', '-- https://example.org/x',
                                            'purge --all']),
    ({'repo': 'https://example.org/x', 'vcs': 'fossil'}, ['clone --admin-user configsys -- https://example.org/x',
                                                          'clean --force --dotfiles']),
    ({'repo': 'svn://example.org/r/trunk', 'ref': 'r42'}, ['checkout -q -r 42',
                                                           'cleanup --remove-unversioned --remove-ignored']),
    ({'repo': ':pserver:anon@example.org:/cvs/dwm', 'ref': 'v1'},
     ["-d :pserver:anon@example.org:/cvs checkout -P -d dwm -r v1 -- dwm", 'update -C -d -P -r v1']),
])
def test_each_system_builds_its_own_commands_under_pretend(tmp_path, fields, words):
    r = Runner(pretend=True)
    paths = Paths(env={'CONFIGSYS_HOME': str(tmp_path / 'home')})
    assert Source(r, paths=paths).install(_rc(**fields)).ok
    for w in words:
        assert w in r.calls[0], (w, r.calls[0])


@pytest.mark.parametrize('system', ['jj', 'p4', 'nope'])
def test_a_system_that_cannot_build_is_refused_before_anything_runs(tmp_path, system):
    r = Runner(pretend=True)
    paths = Paths(env={'CONFIGSYS_HOME': str(tmp_path / 'home')})
    res = Source(r, paths=paths).install(_rc(repo='https://example.org/x', vcs=system))
    assert not res.ok and r.calls == []


def test_a_subversion_ref_needs_the_standard_layout_or_a_revision(tmp_path):
    r = Runner(pretend=True)
    paths = Paths(env={'CONFIGSYS_HOME': str(tmp_path / 'home')})
    Source(r, paths=paths).install(_rc(repo='svn://example.org/r/thing', ref='v1'))
    assert 'neither a revision nor a branch or tag' in r.calls[0]


def _go(**extra):
    f = {'name': 'example.org/x/tool', 'checkout': 'true', 'requires': ['git']}
    f.update(extra)
    return ResolvedComponent(key='go-install\\tool', driver='go-install', comp='tool', fields=f)


@pytest.mark.parametrize('extra, version, words', [
    ({}, '1.2.3', ['git clone --quiet --filter=blob:none https://example.org/x/tool', 'checkout --quiet v1.2.3']),
    ({'vcs': 'hg'}, '0.0.0-20261020010606-2c8d24d94015', ['-u 2c8d24d94015']),
    ({'repo': 'svn://example.org/r/trunk'}, '0.0.0-20261020010606-000000000123', ['checkout -q -r 123']),
    ({'vcs': 'fossil'}, '1.0.0', ["open --nosync -- .configsys.fossil v1.0.0"]),
])
def test_a_go_checkout_fetches_with_the_modules_system(extra, version, words):
    r = Runner(pretend=True)
    GoInstall(r).set_version(_go(**extra), version)
    for w in words:
        assert w in r.calls[0], (w, r.calls[0])


def test_go_builds_no_module_from_cvs():
    r = Runner(pretend=True)
    res = GoInstall(r).set_version(_go(vcs='cvs'), '1.0.0')
    assert not res.ok and 'Go builds no module' in res.output and r.calls == []


class _Comp:
    requires = ()


@pytest.mark.parametrize('spec, drivers, kind', [
    ({'via': 'source', 'repo': 'https://example.org/x'}, {'source': ['git']}, None),
    ({'via': 'source', 'repo': 'hg+https://example.org/x'}, {'source': ['git']}, 'vcs-requires'),
    ({'via': 'source', 'repo': 'hg+https://example.org/x', 'requires': ['mercurial']}, {}, None),
    ({'via': 'source', 'repo': 'https://example.org/x', 'vcs': 'jj'}, {}, 'vcs-build'),
    ({'via': 'go-install', 'name': 'example.org/x', 'checkout': 'true'}, {'go-install': ['go']}, 'vcs-requires'),
    ({'via': 'go-install', 'name': 'example.org/x', 'checkout': 'true', 'vcs': 'cvs'}, {}, 'vcs-build'),
    ({'via': 'go-install', 'name': 'example.org/x'}, {}, None),
    ({'via': 'source', 'url': 'https://example.org/x.tar.gz'}, {}, None),
])
def test_check_names_a_missing_tool_and_a_system_that_cannot_build(spec, drivers, kind):
    issues = routecheck.build_upstream_issues(Binding(spec), _Comp(), drivers)
    assert [k for k, _m in issues] == ([kind] if kind else [])


def test_an_unmarked_upstream_is_git_whatever_the_machine_prefers():
    vcs.use_preference(['hg', 'git'])
    try:
        assert vcs.upstream('https://example.org/x') == ('git', 'https://example.org/x')
        assert vcs.upstream('hg+https://example.org/x') == ('hg', 'https://example.org/x')
        assert vcs.upstream('svn+ssh://h/r/trunk') == ('svn', 'svn+ssh://h/r/trunk')
        assert vcs.upstream('https://h/r', 'fossil') == ('fossil', 'https://h/r')
    finally:
        vcs.use_preference(None)
