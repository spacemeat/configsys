'''Data plugins (P1): declare in `plugins:`, sync from git, contribute os/component layers.
The code/trust/ABI-gate escalation is P2 (see docs/plugins.md).'''

import os
import pathlib
import shutil
import subprocess

import pytest

from configsys import plugins
from configsys.routes import Resolver
from configsys.runner import Runner

pytestmark = pytest.mark.real_runner  # real git clones/commits in tmp dirs (conftest)

ROUTES = os.path.join(os.path.dirname(__file__), '..', 'routes.hu')


def _plugin(plugins_dir, name, manifest, files):
    d = plugins_dir / name
    d.mkdir(parents=True)
    (d / 'plugin.hu').write_text(manifest)
    for fname, text in files.items():
        (d / fname).write_text(text)
    return d


# -- source / manifest parsing --------------------------------------------

def test_source_url_and_dir_name():
    assert plugins.source_url('github:a/b') == 'https://github.com/a/b.git'
    assert plugins.source_url('gitlab:a/b') == 'https://gitlab.com/a/b.git'
    assert plugins.source_url('/local/path') == '/local/path'
    assert plugins.dir_name('github:someone/configsys-opensuse') == 'configsys-opensuse'
    assert plugins.dir_name('/x/y/myplugin.git') == 'myplugin'


def test_file_scheme_normalises_to_a_clean_local_path():
    '''git misreads `file:/abs` / `file://abs` as scp syntax (ssh to a host named "file"); we hand
    it a plain local path so every `file:` form clones. (Regression: `plugin add file:/path`.)'''
    # the exact form a user types — one slash after the scheme — must NOT stay `file:/...`
    assert plugins.source_url('file:/home/me/plug') == '/home/me/plug'
    assert plugins.source_url('file:///home/me/plug') == '/home/me/plug'   # the git-native triple slash
    assert plugins.source_url('file:~/plug').endswith('/plug')             # ~ expands
    assert plugins.dir_name('file:/home/me/configsys-splash-cove') == 'configsys-splash-cove'
    assert plugins.dir_name('file:///home/me/configsys-splash-cove') == 'configsys-splash-cove'
    # a file: source pointing elsewhere is a CLONE target, not authored-in-place
    assert plugins._local_source_path('file:/home/me/plug') == pathlib.Path('/home/me/plug')
    assert not plugins.is_local_authored('file:/home/me/plug', pathlib.Path('/somewhere/else'))


def test_declared_reads_plugins_list(tmp_path):
    p = tmp_path / 'configsys.hu'
    # a github/gitlab source has a colon, so it must be quoted (humon); a bare path needn't be
    p.write_text('{ plugins: [ { source: "github:a/b"  ref: v1 }  { source: /x/y } ] }')
    assert plugins.declared(str(p)) == [
        {'source': 'github:a/b', 'ref': 'v1'}, {'source': '/x/y', 'ref': None}]


def test_declared_empty_when_absent(tmp_path):
    p = tmp_path / 'configsys.hu'
    p.write_text('{ configs: [ dev ] }')
    assert plugins.declared(str(p)) == []


# -- layer selection (uses what's on disk) --------------------------------

def test_layer_files_skips_unsynced_and_abi_incompatible(tmp_path):
    pdir = tmp_path / 'plugins'
    _plugin(pdir, 'good', '{ name: good  requires-abi: 1  data: [ routes.hu ] }',
            {'routes.hu': '{ components: { g: { install: [ { via: native } ] } } }'})
    _plugin(pdir, 'future', '{ name: future  requires-abi: 99 }',
            {'routes.hu': '{ components: { f: { install: [ { via: native } ] } } }'})
    decls = [{'source': 'x/good'}, {'source': 'x/future'}, {'source': 'x/missing'}]
    files = plugins.layer_files(pdir, decls)              # -> [(path, role)]
    assert any(f.endswith('good/routes.hu') and role == 'plugin' for f, role in files)
    assert not any('future' in f for f, _ in files)       # ABI 99 unsupported -> skipped
    assert not any('missing' in f for f, _ in files)      # not synced -> skipped


def test_status_reports_synced_and_abi(tmp_path):
    pdir = tmp_path / 'plugins'
    _plugin(pdir, 'good', '{ name: good-plugin  requires-abi: 1 }', {})
    _plugin(pdir, 'future', '{ name: future-plugin  requires-abi: 99 }', {})
    rows = {r['name']: r for r in plugins.status(
        pdir, [{'source': 'x/good'}, {'source': 'x/future'}, {'source': 'x/nope'}])}
    assert rows['good-plugin']['synced'] and rows['good-plugin']['abi_ok']
    assert rows['future-plugin']['synced'] and not rows['future-plugin']['abi_ok']
    assert not rows['nope']['synced']                     # dir_name('x/nope') == 'nope'


# -- primary plugin + transitive declarations -----------------------------

def test_layer_files_marks_primary_role(tmp_path):
    pdir = tmp_path / 'plugins'
    _plugin(pdir, 'me', '{ name: me  requires-abi: 1  data: [ c.hu ] }', {'c.hu': '{ configs: [ x ] }'})
    plain = plugins.layer_files(pdir, [{'source': 'x/me'}])
    primary = plugins.layer_files(pdir, [{'source': 'x/me', 'primary': True}])
    assert plain and all(role == 'plugin' for _, role in plain)
    assert primary and all(role == 'primary' for _, role in primary)


def test_declared_reads_primary_flag(tmp_path):
    p = tmp_path / 'configsys.hu'
    p.write_text('{ plugins: [ { source: "github:me/cfg"  ref: v1  primary: true }'
                 '             { source: "github:x/other" } ] }')
    decls = plugins.declared(str(p))
    assert decls[0].get('primary') is True and 'primary' not in decls[1]
    assert plugins.primary_name(decls) == 'cfg'


def test_source_hint_fits_the_kind_of_source(tmp_path):
    assert 'did you mean github:x/y' in plugins.source_hint('github.com:x/y')
    assert 'private repo?' in plugins.source_hint('github:x/y')
    plain = tmp_path / 'mine'
    plain.mkdir()                                       # a local dir that was never `git init`ed
    hint = plugins.source_hint(str(plain))
    assert f'{plain} is not a git repository' in hint and '`git init`' in hint
    assert 'private repo' not in hint
    assert 'private repo' not in plugins.source_hint(f'file:{plain}')
    assert 'does not exist' in plugins.source_hint(str(tmp_path / 'nowhere'))


def test_primary_flag_takes_every_bool_spelling_and_check_names_a_bad_one(tmp_path, capsys):
    # `primary: True` / `on` / `1` were silently NOT primary (only true/yes counted)
    for v in ('true', 'True', 'yes', 'on', '1'):
        assert plugins._decl({'source': 'x/a', 'primary': v}, allow_primary=True).get('primary'), v
    for v in ('false', 'off', '0', 'no', 'maybe'):
        assert 'primary' not in plugins._decl({'source': 'x/a', 'primary': v}, allow_primary=True), v
    top = tmp_path / '.config' / 'configsys' / 'configsys.hu'
    top.parent.mkdir(parents=True)
    top.write_text('{ plugins: [ { source: "github:me/cfg"  primary: maybe } ] }')
    assert plugins.bad_primary_values(top) == [('github:me/cfg', 'maybe')]
    from configsys.app import main
    main(['--home', str(tmp_path), '--os', 'pop', 'check'])
    out = capsys.readouterr().out
    assert 'github:me/cfg' in out and '`primary: maybe`' in out


def test_effective_declared_pulls_transitive_from_manifest(tmp_path):
    pdir = tmp_path / 'plugins'
    # the primary plugin's manifest declares a further plugin
    _plugin(pdir, 'cfg', '{ name: cfg  requires-abi: 1  plugins: [ { source: "github:x/blender"  ref: v1 } ] }', {})
    _plugin(pdir, 'blender', '{ name: blender  requires-abi: 1 }', {})
    top = tmp_path / 'configsys.hu'
    top.write_text('{ plugins: [ { source: "github:me/cfg"  primary: true } ] }')
    eff = plugins.effective_declared(str(top), pdir)
    srcs = [d['source'] for d in eff]
    assert srcs == ['github:me/cfg', 'github:x/blender']   # primary first, then its declared
    assert eff[0].get('primary') and 'primary' not in eff[1]   # transitive never inherits primary


def test_machine_level_plugin_declared_in_top_config_and_pulls_transitive(tmp_path):
    # a plugin declared (non-primary) in the MACHINE top config still loads as a `plugin`-role
    # layer AND pulls its own transitive plugins — the replacement for project discovery.
    pdir = tmp_path / 'plugins'
    _plugin(pdir, 'app', '{ name: app  requires-abi: 1  data: [ routes.hu ]'
                         '  plugins: [ { source: "github:x/dep" } ] }',
            {'routes.hu': '{ components: { atool: { install: [ { via: native } ] } } }'})
    _plugin(pdir, 'dep', '{ name: dep  requires-abi: 1 }', {})
    top = tmp_path / 'configsys.hu'
    top.write_text('{ plugins: [ { source: "github:me/app" } ] }')     # no primary: machine-level
    eff = plugins.effective_declared(str(top), pdir)
    assert [d['source'] for d in eff] == ['github:me/app', 'github:x/dep']
    assert not any(d.get('primary') for d in eff)          # machine-level, none is primary
    files = plugins.layer_files(pdir, eff)
    assert any(f.endswith('app/routes.hu') and role == 'plugin' for f, role in files)


def test_plugin_list_names_the_real_declarer(tmp_path, capsys):
    # review §7.10: a plugin another (non-primary) plugin declares is tagged with THAT plugin, not
    # `[via primary]`; one the primary declares reads `[via <primary>]`
    from configsys.app import main
    state = tmp_path / '.config' / 'configsys'
    pdir = state / 'plugins'
    _plugin(pdir, 'cfg', '{ name: cfg  requires-abi: 1  plugins: [ { source: "github:x/blender" } ] }', {})
    _plugin(pdir, 'blender', '{ name: blender  requires-abi: 1 }', {})
    _plugin(pdir, 'app', '{ name: app  requires-abi: 1  plugins: [ { source: "github:x/dep" } ] }', {})
    _plugin(pdir, 'dep', '{ name: dep  requires-abi: 1 }', {})
    (state / 'configsys.hu').write_text('{ plugins: [ { source: "github:me/cfg"  primary: true }'
                                        '             { source: "github:me/app" } ] }')
    assert plugins.declarers(state / 'configsys.hu', pdir) == {'blender': 'cfg', 'dep': 'app'}
    assert main(['--home', str(tmp_path), '--os', 'pop', 'plugin', 'list']) == 0
    lines = capsys.readouterr().out.splitlines()
    tag = {ln.split()[0]: ln for ln in lines if ln.startswith('  ') and ln.split()[0] in
           ('cfg', 'blender', 'app', 'dep')}
    assert '[primary]' in tag['cfg'] and '[via' not in tag['app']
    assert '[via cfg]' in tag['blender'] and '[via app]' in tag['dep']
    assert 'via primary' not in '\n'.join(lines)


# -- resolution: plugin adds a component AND an os block (derivative distro) --

def test_plugin_component_and_os_block_resolve(tmp_path):
    pdir = tmp_path / 'plugins'
    _plugin(pdir, 'p', '{ name: p  requires-abi: 1  data: [ routes.hu ] }',
            {'routes.hu': '{ os: { linuxmint: { using: ubuntu } } '
                          '  components: { ptool: { install: [ { via: native } ] } } }'})
    files = plugins.layer_files(pdir, [{'source': 'x/p'}])
    # ptool resolves, and on the plugin's own os block (mint -> ubuntu -> apt)
    r = Resolver(ROUTES, 'linuxmint', '21', 'x86_64', plugin_files=files)
    units = r.resolve_names(['ptool'])
    assert 'apt\\ptool' in units
    assert r.components['ptool'].source.endswith('p/routes.hu')


# -- sync (real git, local repo, no network) ------------------------------

@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_sync_clones_a_local_git_repo(tmp_path):
    src = tmp_path / 'src'
    src.mkdir()
    (src / 'plugin.hu').write_text('{ name: lp  requires-abi: 1  data: [ routes.hu ] }')
    (src / 'routes.hu').write_text('{ components: { lptool: { install: [ { via: native } ] } } }')
    for cmd in (['init', '-q'], ['config', 'user.email', 't@t'], ['config', 'user.name', 't'],
                ['add', '-A'], ['commit', '-qm', 'init'], ['tag', 'v1']):
        subprocess.run(['git', *cmd], cwd=src, check=True)

    pdir = tmp_path / 'plugins'
    plugins.sync(Runner(pretend=False), pdir, [{'source': str(src), 'ref': 'v1'}])
    assert (pdir / 'src' / 'routes.hu').exists()          # cloned at the pinned tag
    files = plugins.layer_files(pdir, [{'source': str(src), 'ref': 'v1'}])
    assert any(f.endswith('src/routes.hu') for f, _ in files)


def _git(cwd, *args):
    subprocess.run(['git', *args], cwd=cwd, check=True)


def _init_repo(src, branch='trunk'):
    src.mkdir()
    (src / 'plugin.hu').write_text('{ name: sp  requires-abi: 1  data: [ routes.hu ] }')
    (src / 'routes.hu').write_text('{ components: { sptool: { install: [ { via: native } ] } } }')
    (src / 'v.txt').write_text('A')
    _git(src, 'init', '-q'); _git(src, 'config', 'user.email', 't@t')
    _git(src, 'config', 'user.name', 't'); _git(src, 'add', '-A'); _git(src, 'commit', '-qm', 'A')
    _git(src, 'branch', '-M', branch)                      # deterministic branch name (any git)


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_sync_follows_a_re_pointed_tag(tmp_path):
    # A pin to a MOVED tag must land on the tag's new commit — fetch --force refreshes it.
    src = tmp_path / 'src'
    _init_repo(src)
    _git(src, 'tag', 'v1')
    pdir = tmp_path / 'plugins'
    decl = [{'source': str(src), 'ref': 'v1'}]
    plugins.sync(Runner(pretend=False), pdir, decl)
    assert (pdir / 'src' / 'v.txt').read_text() == 'A'
    # move v1 onto a new commit
    (src / 'v.txt').write_text('B'); _git(src, 'add', '-A'); _git(src, 'commit', '-qm', 'B')
    _git(src, 'tag', '-f', 'v1')
    assert plugins.sync(Runner(pretend=False), pdir, decl) == [('src', 'updated')]
    assert (pdir / 'src' / 'v.txt').read_text() == 'B'    # was 'A' before the fetch --force fix


def _head_branch(repo):
    return subprocess.run(['git', '-C', str(repo), 'symbolic-ref', '--short', '-q', 'HEAD'],
                          capture_output=True, text=True).stdout.strip()


def _rev(repo, ref='HEAD'):
    return subprocess.run(['git', '-C', str(repo), 'rev-parse', ref],
                          capture_output=True, text=True).stdout.strip()


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_sync_advances_a_branch_ref_and_stays_attached(tmp_path):
    # A branch ref fast-forwards on re-sync AND keeps HEAD on the branch (not detached), so a plugin
    # authored in place keeps its commits on a real, pushable ref.
    src = tmp_path / 'src'
    _init_repo(src, branch='trunk')
    pdir = tmp_path / 'plugins'
    decl = [{'source': str(src), 'ref': 'trunk'}]
    plugins.sync(Runner(pretend=False), pdir, decl)
    assert (pdir / 'src' / 'v.txt').read_text() == 'A'
    assert _head_branch(pdir / 'src') == 'trunk'          # attached on the branch, not detached
    (src / 'v.txt').write_text('B'); _git(src, 'add', '-A'); _git(src, 'commit', '-qm', 'B')
    plugins.sync(Runner(pretend=False), pdir, decl)
    assert (pdir / 'src' / 'v.txt').read_text() == 'B'    # advanced to origin/trunk
    assert _head_branch(pdir / 'src') == 'trunk'          # still attached after re-sync


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_sync_branch_ref_preserves_local_authoring_commits(tmp_path):
    # The primary case: a commit made IN the synced clone (as `plugin add` on the primary would land)
    # survives a re-sync — ff-only never rewinds an ahead branch, and HEAD stays attached.
    src = tmp_path / 'src'
    _init_repo(src, branch='main')
    pdir = tmp_path / 'plugins'
    decl = [{'source': str(src), 'ref': 'main'}]
    plugins.sync(Runner(pretend=False), pdir, decl)
    clone = pdir / 'src'
    (clone / 'v.txt').write_text('LOCAL')
    _git(clone, 'add', '-A'); _git(clone, 'commit', '-qm', 'local authoring edit')
    sha = _rev(clone)
    plugins.sync(Runner(pretend=False), pdir, decl)       # re-sync must NOT discard it
    assert _rev(clone) == sha and _head_branch(clone) == 'main'


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_sync_tag_ref_detaches(tmp_path):
    # A tag is immutable — you can't be "on" it, so a tag-pinned sync detaches (unchanged behavior).
    src = tmp_path / 'src'
    _init_repo(src)
    _git(src, 'tag', 'v1')
    pdir = tmp_path / 'plugins'
    plugins.sync(Runner(pretend=False), pdir, [{'source': str(src), 'ref': 'v1'}])
    assert _head_branch(pdir / 'src') == ''               # detached at the tag


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_ensure_branch_reattaches_a_detached_head(tmp_path):
    src = tmp_path / 'src'
    _init_repo(src, branch='main')
    pdir = tmp_path / 'plugins'
    plugins.sync(Runner(pretend=False), pdir, [{'source': str(src), 'ref': 'main'}])
    clone = pdir / 'src'
    _git(clone, 'checkout', '--quiet', '--detach', 'HEAD')   # as a tag/commit sync would leave it
    assert _head_branch(clone) == ''
    assert plugins.ensure_branch(Runner(pretend=False), clone) == 'main'
    assert _head_branch(clone) == 'main'                     # reattached, ready for authoring commits


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_sync_reports_failed_on_a_bad_ref(tmp_path):
    # A checkout that can't resolve the ref is 'failed', not a silent 'cloned'/'updated'.
    src = tmp_path / 'src'
    _init_repo(src)
    _git(src, 'tag', 'v1')
    pdir = tmp_path / 'plugins'
    res = plugins.sync(Runner(pretend=False), pdir, [{'source': str(src), 'ref': 'nope'}])
    assert res == [('src', 'failed')]


def test_is_local_authored(tmp_path):
    p = tmp_path / 'plugins' / 'foo'
    assert plugins.is_local_authored(str(p), p)
    assert not plugins.is_local_authored('github:me/foo', p)
    assert not plugins.is_local_authored(str(tmp_path / 'elsewhere'), p)


def test_sync_is_local_noop_for_in_place_plugin(tmp_path):
    pdir = tmp_path / 'plugins'
    plug = pdir / 'myconfig'
    plug.mkdir(parents=True)
    (plug / 'plugin.hu').write_text('{ name: myconfig  requires-abi: 1 }')
    (plug / 'sentinel').write_text('local')                   # would vanish if cloned over
    res = plugins.sync(Runner(pretend=False), pdir, [{'source': str(plug), 'ref': None}])
    assert res == [('myconfig', 'local')]
    assert (plug / 'sentinel').read_text() == 'local'         # untouched


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_plugin_init_create_then_merge(tmp_path, monkeypatch):
    from configsys.app import main
    from configsys.layers import materialize_string
    monkeypatch.setenv('CONFIGSYS_NO_DISCOVER', '1')
    cfgdir = tmp_path / 'home' / '.config' / 'configsys'
    cfgdir.mkdir(parents=True)
    (cfgdir / 'configsys.hu').write_text(
        '{ configs: [ dev ]  plugins: [ { source: "github:x/foo"  ref: v1 } ]'
        '  profiles: { mine: [ btop ] } }')
    st = cfgdir / 'dotfiles' / 'htop'
    st.mkdir(parents=True)
    (st / 'htoprc').write_text('cfg')
    base = ['--home', str(tmp_path / 'home'), '--os', 'pop', 'plugin', 'init']

    assert main(base + ['myc']) == 0
    plug = cfgdir / 'plugins' / 'myc'
    m = materialize_string((plug / 'plugin.hu').read_text())
    assert m['name'] == 'myc' and m['data'] == ['myc.hu']
    assert m['plugins'][0]['source'] == 'github:x/foo'          # carried as transitive
    assert 'mine' in materialize_string((plug / 'myc.hu').read_text())['profiles']
    assert (plug / 'dotfiles' / 'htop' / 'htoprc').read_text() == 'cfg'   # dotfiles moved in
    assert not (cfgdir / 'dotfiles' / 'htop').exists()          # local store emptied
    decls = plugins.declared(str(cfgdir / 'configsys.hu'))
    assert decls == [{'source': str(plug), 'ref': 'main', 'primary': True}]   # follows its branch
    cfg = materialize_string((cfgdir / 'configsys.hu').read_text())
    assert 'profiles' not in cfg and 'configs' in cfg          # profiles moved out; configs stays

    # a primary now exists -> a second init MERGES leftover local-store dotfiles into it
    gdb = cfgdir / 'dotfiles' / 'gdb'
    gdb.mkdir(parents=True)
    (gdb / 'gdbinit').write_text('x')
    assert main(base) == 0
    assert (plug / 'dotfiles' / 'gdb' / 'gdbinit').read_text() == 'x'


def test_remove_sections_preserves_the_rest(tmp_path):
    p = tmp_path / 'configsys.hu'
    p.write_text('{\n    // keep\n    configs: [ dev ]\n    profiles: { mine: [ btop ] }\n'
                 '    pins: { steam: flatpak }\n}\n')
    assert plugins.remove_sections(str(p), ['profiles']) == ['profiles']
    text = p.read_text()
    assert '// keep' in text and 'configs:' in text and 'pins:' in text
    assert 'profiles:' not in text


def test_plugin_set_source_swaps_and_keeps_primary(tmp_path, monkeypatch):
    from configsys.app import main
    monkeypatch.setenv('CONFIGSYS_NO_DISCOVER', '1')
    cfgdir = tmp_path / 'home' / '.config' / 'configsys'
    cfgdir.mkdir(parents=True)
    (cfgdir / 'configsys.hu').write_text(
        '{ plugins: [ { source: /local/myc  primary: true } ] }')
    home = ['--home', str(tmp_path / 'home'), '--os', 'pop']
    assert main(home + ['plugin', 'set-source', 'myc', 'github:me/myc']) == 0
    decls = plugins.declared(str(cfgdir / 'configsys.hu'))
    assert decls == [{'source': 'github:me/myc', 'ref': None, 'primary': True}]


# -- editing the plugins: list (comment-preserving) -----------------------

def test_set_declared_inserts_and_preserves_comments(tmp_path):
    p = tmp_path / 'configsys.hu'
    p.write_text('{\n    // keep me\n    configs: [ dev ]\n}\n')
    plugins.set_declared(str(p), [{'source': 'github:a/b', 'ref': 'v1'}])
    text = p.read_text()
    assert '// keep me' in text                              # untouched
    assert plugins.declared(str(p)) == [{'source': 'github:a/b', 'ref': 'v1'}]


def test_set_declared_replaces_existing_and_keeps_the_rest(tmp_path):
    p = tmp_path / 'configsys.hu'
    p.write_text('{\n    // c\n    scope: user\n'
                 '    plugins: [ { source: "github:a/b"  ref: v1 } ]\n}\n')
    plugins.set_declared(str(p), [{'source': 'github:a/b', 'ref': 'v2'},
                                  {'source': '/x/y', 'ref': None}])
    text = p.read_text()
    assert '// c' in text and 'scope: user' in text
    assert plugins.declared(str(p)) == [{'source': 'github:a/b', 'ref': 'v2'},
                                        {'source': '/x/y', 'ref': None}]


def test_set_declared_edits_the_list_in_place_keeping_its_comments(tmp_path):
    # README: add/remove/update edit `plugins:` "in place, preserving your comments" — the whole
    # list used to be re-emitted, dropping every comment inside it
    p = tmp_path / 'configsys.hu'
    p.write_text('{\n'
                 '    plugins: [\n'
                 '        // my personal layer\n'
                 '        { source: "github:me/cfg"  primary: yes }   // blessed on day one\n'
                 '        /* the blender build */\n'
                 '        { source: "github:x/blender"  ref: v1 }\n'
                 '        // a local checkout\n'
                 '        { source: /src/old }\n'
                 '        // end of list\n'
                 '    ]\n'
                 '}\n')
    decls = plugins.declared(str(p))
    decls[1]['ref'] = 'v2'                                    # update
    del decls[2]                                              # remove
    decls.append({'source': 'github:y/new', 'ref': None})     # add
    plugins.set_declared(str(p), decls)
    text = p.read_text()
    assert plugins.declared(str(p)) == decls
    for c in ('// my personal layer', '// blessed on day one', '/* the blender build */',
              '// a local checkout', '// end of list'):
        assert c in text, c
    assert '{ source: "github:me/cfg"  primary: yes }' in text          # unchanged entry: its own text
    assert '/src/old' not in text
    assert '\n        { source: "github:y/new" }\n' in text                # its own line, the list's indent
    assert text.index('github:y/new') > text.index('blender')

    # a retargeted source is edited where it stands, under its comment
    decls[1] = {'source': 'github:z/blender', 'ref': 'v2'}
    plugins.set_declared(str(p), decls)
    text = p.read_text()
    assert '/* the blender build */\n        { source: "github:z/blender"  ref: v2 }' in text
    # emptied: every entry's line goes, the comments stay
    plugins.set_declared(str(p), [])
    assert plugins.declared(str(p)) == [] and '// end of list' in p.read_text()
    plugins.set_declared(str(p), [{'source': 'github:a/b', 'ref': None}])
    assert plugins.declared(str(p)) == [{'source': 'github:a/b', 'ref': None}]
    assert '// my personal layer' in p.read_text()


def test_set_declared_empty(tmp_path):
    p = tmp_path / 'configsys.hu'
    p.write_text('{\n    plugins: [ { source: /x } ]\n}\n')
    plugins.set_declared(str(p), [])
    assert plugins.declared(str(p)) == []


def test_set_section_inserts_and_replaces_arbitrary_section(tmp_path):
    '''The extracted primitive edits any top-level section (here `pins:`) in place, preserving
    comments — inserting when absent, then replacing its exact span when present.'''
    p = tmp_path / 'configsys.hu'
    p.write_text('{\n    // keep me\n    scope: user\n}\n')
    plugins.set_section(str(p), 'pins', lambda indent: 'pins: { steam: flatpak }')
    text = p.read_text()
    assert '// keep me' in text and 'scope: user' in text     # untouched
    assert 'pins: { steam: flatpak }' in text
    plugins.set_section(str(p), 'pins', lambda indent: 'pins: { steam: appImage }')
    text = p.read_text()
    assert 'pins: { steam: appImage }' in text
    assert 'flatpak' not in text                              # old span replaced, not duplicated
    assert '// keep me' in text and 'scope: user' in text


def test_set_section_preserves_c_block_comments(tmp_path):
    '''Regression: a file with a C-style block comment (`/* */`) around a section got CORRUPTED on a
    section edit — the old span-locator trusted humon's node.source_text, whose comment binding
    mis-reported the span (a trailing `/* */` before `}` made it return only that tail), so the
    splice duplicated the section and dropped a brace. The comment-aware span scan must replace only
    the target section's span, leaving VALID humon with every outside comment intact. Exercised via
    set_picks (the shared set_section machinery that every section writer uses).'''
    import humon
    p = tmp_path / 'plugin.hu'
    p.write_text('{\n'
                 '    plugins: [ ]\n\n'
                 '    /* A big C-style block comment documenting the picks below.\n'
                 '       It spans several lines and even has braces { } inside it. */\n'
                 '    picks: {\n'
                 '        boxA: [ git  ripgrep ]\n'
                 '        /* a trailing block comment right before the close */\n'
                 '    }\n\n'
                 '    pins: { }\n'
                 '}\n')
    picks = plugins.read_picks(str(p))
    picks['boxB'] = ['steam']                                    # an edit adds a machine's picks
    plugins.set_picks(str(p), picks)
    out = p.read_text()
    humon.from_string(out)                                       # MUST still parse (raises if corrupt)
    assert 'A big C-style block comment documenting' in out      # the outside block comment survives
    assert out.count('picks:') == 1                              # not duplicated
    assert '        picks: {' not in out                         # indentation preserved (4, not 0/8)
    assert plugins.read_picks(str(p)) == {
        'boxA': ['git', 'ripgrep'], 'boxB': ['steam']}


def test_locate_section_span_ignores_braces_in_comments_and_strings(tmp_path):
    from configsys.plugins import _locate_section_span
    text = ('{\n'
            '    a: "a } string { with braces and profiles: colon"\n'
            '    /* comment } with { unbalanced braces and profiles: too */\n'
            '    profiles: {\n        dev: [ x ]\n    }\n'
            '    z: 1\n}\n')
    start, end = _locate_section_span(text, 'profiles')
    assert text[start:end] == 'profiles: {\n        dev: [ x ]\n    }'


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_cli_plugin_add_and_remove(tmp_path, capsys):
    from configsys.app import main
    src = tmp_path / 'src'
    src.mkdir()
    (src / 'plugin.hu').write_text('{ name: cli-plug  requires-abi: 1  data: [ routes.hu ] }')
    (src / 'routes.hu').write_text('{ components: { clico: { install: [ { via: native } ] } } }')
    for cmd in (['init', '-q'], ['config', 'user.email', 't@t'], ['config', 'user.name', 't'],
                ['add', '-A'], ['commit', '-qm', 'i'], ['tag', 'v1']):
        subprocess.run(['git', *cmd], cwd=src, check=True)
    home = ['--home', str(tmp_path), '--os', 'pop']

    assert main(home + ['plugin', 'add', str(src), '--ref', 'v1']) == 0
    out = capsys.readouterr().out
    assert 'added' in out and 'cloned' in out
    # declared + synced + resolvable
    assert main(home + ['plugin', 'list']) == 0
    assert 'cli-plug' in capsys.readouterr().out
    synced = tmp_path / '.config' / 'configsys' / 'plugins' / 'src'
    assert synced.exists()

    assert main(home + ['plugin', 'remove', 'cli-plug']) == 0
    assert 'removed' in capsys.readouterr().out
    assert not synced.exists()                               # dir deleted


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_cli_plugin_add_lands_in_primary_when_set(tmp_path, capsys, monkeypatch):
    from configsys.app import main

    def _repo(name, plugin_hu, extra):
        d = tmp_path / name
        d.mkdir()
        (d / 'plugin.hu').write_text(plugin_hu)
        for fn, txt in extra.items():
            (d / fn).write_text(txt)
        for cmd in (['init', '-q'], ['config', 'user.email', 't@t'], ['config', 'user.name', 't'],
                    ['add', '-A'], ['commit', '-qm', 'i'], ['tag', 'v1']):
            subprocess.run(['git', *cmd], cwd=d, check=True)
        return d

    prim = _repo('prim', '{ name: prim  requires-abi: 1  data: [ d.hu ]  plugins: [] }',
                 {'d.hu': '{ profiles: { p: [ btop ] } }'})
    addon = _repo('addon', '{ name: addon  requires-abi: 1  data: [ r.hu ] }',
                  {'r.hu': '{ components: { ac: { install: [ { via: native } ] } } }'})
    home = ['--home', str(tmp_path), '--os', 'pop']
    top = tmp_path / '.config' / 'configsys' / 'configsys.hu'
    prim_manifest = tmp_path / '.config' / 'configsys' / 'plugins' / 'prim' / 'plugin.hu'

    assert main(home + ['plugin', 'bless', str(prim)]) == 0     # prim becomes the primary
    capsys.readouterr()

    # a LOCAL PATH exists only on this machine, so even with a primary it goes in the top config,
    # said in one line (G3: what the TUI's `a` does)
    assert main(home + ['plugin', 'add', str(addon)]) == 0
    out = capsys.readouterr().out
    assert 'a local path' in out and 'this machine only' in out
    assert 'addon' in top.read_text() and 'addon' not in prim_manifest.read_text()

    # with a primary set, a remote `add` lands in the PRIMARY's transitive plugins:, not the top
    # config (a local repo stands in for a remote here)
    addon2 = _repo('addon2', '{ name: addon2  requires-abi: 1  data: [ r.hu ] }',
                   {'r.hu': '{ components: { ac2: { install: [ { via: native } ] } } }'})
    monkeypatch.setattr(plugins, 'is_local_source', lambda _s: False)
    assert main(home + ['plugin', 'add', str(addon2)]) == 0
    assert 'in your primary plugin (prim)' in capsys.readouterr().out
    assert 'addon2' in prim_manifest.read_text()                # rode the primary (portable)
    assert 'addon2' not in top.read_text()                      # NOT in the per-machine top config
    # ...and it's transitively effective + synced locally right away
    assert main(home + ['plugin', 'list']) == 0
    assert 'addon2' in capsys.readouterr().out

    # --local forces the per-machine top config even with a primary set
    assert main(home + ['plugin', 'add', str(addon2), '--local']) == 0
    assert 'this machine only' in capsys.readouterr().out
    assert 'addon2' in top.read_text()
    monkeypatch.undo()
    for s in ('/a/b', '~/x', './x', '../x', 'file:/a'):
        assert plugins.is_local_source(s), s
    for s in ('github:x/y', 'gitlab:x/y', 'https://h/x.git', 'git@h:x/y.git'):
        assert not plugins.is_local_source(s), s


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_cli_plugin_remove_and_update_are_primary_aware(tmp_path, capsys, monkeypatch):
    from configsys.app import main

    def _repo(name, plugin_hu, extra):
        d = tmp_path / name
        d.mkdir()
        (d / 'plugin.hu').write_text(plugin_hu)
        for fn, txt in extra.items():
            (d / fn).write_text(txt)
        for cmd in (['init', '-q'], ['config', 'user.email', 't@t'], ['config', 'user.name', 't'],
                    ['add', '-A'], ['commit', '-qm', 'i'], ['tag', 'v1']):
            subprocess.run(['git', *cmd], cwd=d, check=True)
        return d

    prim = _repo('prim', '{ name: prim  requires-abi: 1  data: [ d.hu ]  plugins: [] }',
                 {'d.hu': '{ profiles: { p: [ btop ] } }'})
    addon = _repo('addon', '{ name: addon  requires-abi: 1  data: [ r.hu ] }',
                  {'r.hu': '{ components: { ac: { install: [ { via: native } ] } } }'})
    home = ['--home', str(tmp_path), '--os', 'pop']
    top = tmp_path / '.config' / 'configsys' / 'configsys.hu'
    prim_manifest = tmp_path / '.config' / 'configsys' / 'plugins' / 'prim' / 'plugin.hu'
    synced_addon = tmp_path / '.config' / 'configsys' / 'plugins' / 'addon'

    main(home + ['plugin', 'bless', str(prim)]); capsys.readouterr()
    monkeypatch.setattr(plugins, 'is_local_source', lambda _s: False)   # stands in for a remote
    main(home + ['plugin', 'add', str(addon)]); capsys.readouterr()      # lands in the primary
    monkeypatch.undo()
    assert 'addon' in prim_manifest.read_text() and synced_addon.exists()

    # update --ref: re-pins in the PRIMARY's manifest (where addon is declared), not the top config
    assert main(home + ['plugin', 'update', 'addon', '--ref', 'v1']) == 0
    out = capsys.readouterr().out
    assert 'addon updated to v1' in out and 'recorded in your primary (prim)' in out
    assert 'ref: v1' in prim_manifest.read_text()
    assert 'addon' not in top.read_text()

    # remove: undeclares from the PRIMARY's manifest AND deletes the synced clone
    assert main(home + ['plugin', 'remove', 'addon']) == 0
    out = capsys.readouterr().out
    assert 'removed' in out and 'from prim' in out
    assert 'addon' not in prim_manifest.read_text()
    assert not synced_addon.exists()


def test_cli_plugin_add_uses_top_config_without_a_primary(tmp_path, capsys):
    from configsys.app import main
    src = tmp_path / 'np'
    src.mkdir()
    (src / 'plugin.hu').write_text('{ name: np  requires-abi: 1  data: [ r.hu ] }')
    (src / 'r.hu').write_text('{ components: { npc: { install: [ { via: native } ] } } }')
    for cmd in (['init', '-q'], ['config', 'user.email', 't@t'], ['config', 'user.name', 't'],
                ['add', '-A'], ['commit', '-qm', 'i']):
        subprocess.run(['git', *cmd], cwd=src, check=True)
    home = ['--home', str(tmp_path), '--os', 'pop']
    assert main(home + ['plugin', 'add', str(src)]) == 0
    out = capsys.readouterr().out
    assert 'this machine only' not in out                       # no primary -> plain top-config add
    assert 'np' in (tmp_path / '.config' / 'configsys' / 'configsys.hu').read_text()


def test_abs_local_source_absolutizes_only_local_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert plugins.abs_local_source('np') == str((tmp_path / 'np').resolve())        # bare relative
    assert plugins.abs_local_source('./a/b') == str((tmp_path / 'a' / 'b').resolve())
    assert plugins.abs_local_source('../x') == str((tmp_path.parent / 'x').resolve())
    # remotes + explicit file: pass through untouched
    for s in ('github:a/b', 'https://h/r.git', 'git@github.com:a/b.git', 'file:../rel'):
        assert plugins.abs_local_source(s) == s


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_cli_plugin_add_saves_a_relative_local_path_absolute(tmp_path, capsys, monkeypatch):
    # a plugin added by a RELATIVE local path is stored ABSOLUTE, so the decl keeps resolving when
    # configsys is later run from a different directory.
    from configsys.app import main
    src = tmp_path / 'np'
    src.mkdir()
    (src / 'plugin.hu').write_text('{ name: np  requires-abi: 1  data: [ r.hu ] }')
    (src / 'r.hu').write_text('{ components: { npc: { install: [ { via: native } ] } } }')
    for cmd in (['init', '-q'], ['config', 'user.email', 't@t'], ['config', 'user.name', 't'],
                ['add', '-A'], ['commit', '-qm', 'i']):
        subprocess.run(['git', *cmd], cwd=src, check=True)
    monkeypatch.chdir(tmp_path)                                 # run from here; add by relative path
    assert main(['--home', str(tmp_path), '--os', 'pop', 'plugin', 'add', 'np']) == 0
    decls = plugins.declared(str(tmp_path / '.config' / 'configsys' / 'configsys.hu'))
    assert decls and decls[0]['source'] == str(src.resolve())  # saved ABSOLUTE, not the bare 'np'


def test_set_declared_round_trips_primary(tmp_path):
    p = tmp_path / 'configsys.hu'
    p.write_text('{\n    plugins: [ { source: "github:a/b" } ]\n}\n')
    plugins.set_declared(str(p), [{'source': 'github:a/b', 'ref': 'v1', 'primary': True}])
    assert 'primary: true' in p.read_text()
    assert plugins.declared(str(p))[0].get('primary') is True


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_cli_plugin_bless_and_unbless(tmp_path, capsys):
    from configsys.app import main
    src = tmp_path / 'src'
    src.mkdir()
    (src / 'plugin.hu').write_text('{ name: mine  requires-abi: 1  data: [ d.hu ] }')
    (src / 'd.hu').write_text('{ picks: { this-machine: [ btop ] }  profiles: { solo: [ btop ] } }')
    for cmd in (['init', '-q'], ['config', 'user.email', 't@t'], ['config', 'user.name', 't'],
                ['add', '-A'], ['commit', '-qm', 'i'], ['tag', 'v1']):
        subprocess.run(['git', *cmd], cwd=src, check=True)
    home = ['--home', str(tmp_path), '--os', 'pop']

    # bless finds + syncs + marks primary; its machine settings (picks) then apply
    assert main(home + ['plugin', 'bless', str(src)]) == 0
    assert 'blessed' in capsys.readouterr().out
    cfg = (tmp_path / '.config' / 'configsys' / 'configsys.hu').read_text()
    assert 'primary: true' in cfg
    assert main(home + ['inspect']) == 0
    assert 'btop' in capsys.readouterr().out                 # primary's picks tracked

    # unbless clears it -> the primary's picks no longer apply
    assert main(home + ['plugin', 'unbless']) == 0
    assert 'cleared' in capsys.readouterr().out
    assert 'primary: true' not in (tmp_path / '.config' / 'configsys' / 'configsys.hu').read_text()


def test_cli_plugin_bless_unknown_source_changes_nothing(tmp_path, capsys):
    from configsys.app import main
    home = ['--home', str(tmp_path), '--os', 'pop']
    rc = main(home + ['plugin', 'bless', 'github:nobody/does-not-exist-xyz'])
    assert rc == 1
    assert 'could not find' in capsys.readouterr().out
    cfg = tmp_path / '.config' / 'configsys' / 'configsys.hu'
    assert not cfg.exists() or 'primary: true' not in cfg.read_text()   # no broken primary left


def test_remove_sections_keeps_bound_leading_comments(tmp_path):
    '''Regression: humon binds the comment block above a node to it, so node.source_text prefixes
    those comments. remove_sections must delete only the `<key>:` span, not the comments (else a
    commented-up section like `profiles:` takes the whole file with it).'''
    f = tmp_path / 'u.hu'
    f.write_text('{\n'
                 '    // keep me — a big comment above the section\n'
                 '    // second comment line\n'
                 '    profiles: {\n        demo: [ btop ]\n    }\n'
                 '    scope: user\n'
                 '}\n', encoding='utf-8')
    removed = plugins.remove_sections(str(f), ['profiles'])
    txt = f.read_text()
    assert removed == ['profiles']
    assert 'keep me' in txt and 'second comment line' in txt      # comments survive
    assert 'scope: user' in txt                                   # sibling survives
    assert 'demo' not in txt                                      # the section is gone
    import configsys.layers as layers
    assert layers.materialize_string(txt).get('profiles') in (None, {})


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_plugin_add_same_name_needs_replace(tmp_path, capsys):
    '''Adding a plugin whose dir-name collides with an already-declared one (a different source)
    is refused, pointing at --replace; --replace swaps it.'''
    from configsys.app import main

    def make(path, name):
        path.mkdir(parents=True)
        (path / 'plugin.hu').write_text(f'{{ name: {name}  requires-abi: 1  data: [ routes.hu ] }}')
        (path / 'routes.hu').write_text('{ components: { mtool: { install: [ { via: native } ] } } }')
        for cmd in (['init', '-q'], ['config', 'user.email', 't@t'], ['config', 'user.name', 't'],
                    ['add', '-A'], ['commit', '-qm', 'i'], ['tag', 'v1']):
            subprocess.run(['git', *cmd], cwd=path, check=True)

    a = tmp_path / 'a' / 'mazeplug'                          # both sources share dir-name "mazeplug"
    b = tmp_path / 'b' / 'mazeplug'
    make(a, 'mazeplug')
    make(b, 'mazeplug')
    home = ['--home', str(tmp_path), '--os', 'pop']
    uc = tmp_path / '.config' / 'configsys' / 'configsys.hu'

    assert main(home + ['plugin', 'add', str(a), '--ref', 'v1']) == 0
    capsys.readouterr()

    # same name from a different source -> refused, names --replace, nothing changed
    assert main(home + ['plugin', 'add', str(b), '--ref', 'v1']) == 1
    out = capsys.readouterr().out
    assert '--replace' in out and 'mazeplug' in out
    assert [d['source'] for d in plugins.declared(str(uc))] == [str(a)]

    # --replace drops the old and uses the new source
    assert main(home + ['plugin', 'add', str(b), '--ref', 'v1', '--replace']) == 0
    capsys.readouterr()
    assert [d['source'] for d in plugins.declared(str(uc))] == [str(b)]

    # re-adding the SAME source is a re-pin, not a collision
    assert main(home + ['plugin', 'add', str(b), '--ref', 'v1']) == 0


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_plugin_retarget_to_a_bad_source_leaves_the_old_plugin_intact(tmp_path, capsys):
    '''A retarget (--replace) whose NEW source can't sync must not remove the old plugin — the decl
    AND its synced dir stay put. Regression: the old code dropped the old first, then failed the sync,
    leaving nothing.'''
    from configsys.app import main
    good = tmp_path / 'good' / 'srcplug'
    good.mkdir(parents=True)
    (good / 'plugin.hu').write_text('{ name: srcplug  requires-abi: 1  data: [ r.hu ] }')
    (good / 'r.hu').write_text('{ components: { sp: { install: [ { via: native } ] } } }')
    for cmd in (['init', '-q'], ['config', 'user.email', 't@t'], ['config', 'user.name', 't'],
                ['add', '-A'], ['commit', '-qm', 'i'], ['tag', 'v1']):
        subprocess.run(['git', *cmd], cwd=good, check=True)
    home = ['--home', str(tmp_path), '--os', 'pop']
    uc = tmp_path / '.config' / 'configsys' / 'configsys.hu'
    synced = tmp_path / '.config' / 'configsys' / 'plugins' / 'srcplug'

    assert main(home + ['plugin', 'add', str(good), '--ref', 'v1']) == 0
    capsys.readouterr()
    assert synced.exists() and [d['source'] for d in plugins.declared(str(uc))] == [str(good)]

    # retarget to a same-dir-name source that CANNOT sync (a nonexistent local path)
    bad = tmp_path / 'nope' / 'srcplug'                     # shares dir-name "srcplug"; never created
    assert main(home + ['plugin', 'add', str(bad), '--ref', 'v1', '--replace']) == 1
    out = capsys.readouterr().out
    assert 'nothing changed' in out
    # the OLD plugin survived: decl unchanged, dir still present with its content
    assert [d['source'] for d in plugins.declared(str(uc))] == [str(good)]
    assert synced.exists() and (synced / 'r.hu').exists()


# -- security: dir_name traversal + `-`-leading decl injection (2026-09 review) ------------------

def test_dir_name_neutralizes_path_traversal():
    from configsys import plugins
    for bad in ('github:a/..', 'github:a/.', 'github:', 'x//', '/', 'github:a/../../etc'):
        name = plugins.dir_name(bad)
        assert name not in ('.', '..', '') and '/' not in name and not name.startswith('.')
        assert plugins._SAFE_DIR_RE.match(name)          # always a single safe segment
    assert plugins.dir_name('github:me/tools') == 'tools'         # normal case unchanged
    assert plugins.dir_name('https://h/r.git') == 'r'


def test_decl_drops_option_injecting_source_or_ref():
    from configsys import plugins
    assert plugins._decl({'source': '--upload-pack=touch /tmp/x'}) is None
    assert plugins._decl({'source': 'github:a/b', 'ref': '--upload-pack=x'}) is None
    assert plugins._decl({'source': 'github:a/b', 'ref': 'v1'}) == {'source': 'github:a/b', 'ref': 'v1'}


def test_plugin_sync_drops_the_glue_location_cache(tmp_path, monkeypatch):
    # a synced plugin can MOVE installs (configsys-blender renaming a build `dir:`); the shell glue
    # reads locations from this cache, so a sync must drop it or glue points at the old place for ~1h
    import types
    from configsys import actions
    cache = tmp_path / 'glue-locations.tsv'
    cache.write_text('blender-4.3\t/old/blender-git\n')
    ctx = types.SimpleNamespace(paths=types.SimpleNamespace(glue_locations_file=cache, plugins_dir=tmp_path),
                                runner=None, ensure_plugin_code=lambda: None, invalidate=lambda: None)
    monkeypatch.setattr('configsys.plugins.sync', lambda runner, pdir, decls, **kw: [('configsys-blender', 'updated')])
    assert actions.plugin_sync(ctx, []) == [('configsys-blender', 'updated')]
    assert not cache.exists()


@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_plugin_init_repoints_live_dotfile_links_at_the_moved_store(tmp_path):
    # review-2026-11-2 B9: init MOVED the store into the plugin, and every linked config dangled
    from configsys.app import main
    home = tmp_path / 'home'
    state = home / '.config' / 'configsys'
    content = state / 'dotfiles' / 'btop-dotfiles.cfs' / 'btop'
    content.mkdir(parents=True)
    (content / 'btop.conf').write_text('theme = mine\n')
    (state / 'configsys.hu').write_text('{ picks: { this-machine: [ btop ] } }\n')
    live = home / '.config' / 'btop'
    live.symlink_to(content)
    assert main(['--home', str(home), '--os', 'pop_os!:24.04', '-q', 'plugin', 'init', 'configsys-me']) == 0
    moved = state / 'plugins' / 'configsys-me' / 'dotfiles' / 'btop-dotfiles.cfs' / 'btop'
    assert live.is_symlink() and os.path.realpath(live) == os.path.realpath(moved)
    assert (live / 'btop.conf').read_text() == 'theme = mine\n'


# -- review-2026-11-2 plugins-10: every single-file reader/writer pair rides _read_top / _write_top -----

@pytest.mark.parametrize('read,write,value,empty', [
    (plugins.read_pins, plugins.set_pins, {'btop': 'native', 'python3': 'python3.12'}, {}),
    (plugins.read_dispositions, plugins.set_dispositions, {'btop': 'seen', 'fd': 'interesting'}, {}),
    (plugins.read_picks, plugins.set_picks, {'laptop': ['btop', 'fd'], 'desk': []}, {}),
    (plugins.read_dirs, plugins.set_dirs, {'app': 'apps', 'user': '~/x y'}, {}),
    (lambda f: plugins.read_scalar_section(f, 'splash'),
     lambda f, v: plugins.set_scalar_section(f, 'splash', v), 'plain', None),
    (lambda f: plugins.read_list_section(f, 'disabled-drivers'),
     lambda f, v: plugins.set_list_section(f, 'disabled-drivers', v), ['aur', 'snap'], []),  # a set: sorted
    (plugins.read_theme, plugins.set_theme, {'colors': {'a': '#000000'}, 'splash': 'x'}, {}),
])
def test_single_file_section_round_trips(tmp_path, read, write, value, empty):
    f = tmp_path / 'c.hu'
    f.write_text('{\n    // keep me\n    scope: user\n}\n', encoding='utf-8')
    assert read(f) == empty                                       # absent -> the empty shape
    write(f, value)
    assert read(f) == value
    write(f, empty)                                               # empty -> the node is removed
    assert read(f) == empty and '// keep me' in f.read_text() and 'scope: user' in f.read_text()
    assert read(tmp_path / 'missing.hu') == empty
