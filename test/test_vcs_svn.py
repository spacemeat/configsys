'''A primary — and an ordinary plugin — kept in Subversion (docs/done/vcs-backends-plan.md phase 3):
checked out with `svn checkout`, configsys's edits HELD (vcs/held.py — a commit would publish) and
sent in one commit by `plugin push` (combined with another machine's commit file by file, `.hu` key
by key), taken back by `plugin undo`, listed by `plugin log`, compared by the review. Real `svn` and
`svnadmin` on `file://` repositories in temp dirs; skipped where they aren't installed.'''

import shutil
import subprocess

import pytest

from configsys import plugins, primarygit, review, vcs
from configsys.app import Context, build_parser, main
from configsys.vcs.held import HeldStore

from fakes import BASE_P, PLUGIN_HU

pytestmark = [pytest.mark.skipif(shutil.which('svn') is None or shutil.which('svnadmin') is None,
                                 reason='svn not available'),
              pytest.mark.real_runner]


def _svn(cwd, *a):
    return subprocess.run(['svn', '--non-interactive', *a], cwd=cwd, check=True, capture_output=True,
                          text=True, env={**__import__('os').environ, 'LC_ALL': 'C'}).stdout.strip()


def _ctx(base):
    return Context(build_parser().parse_args(base + ['inspect']))


def _repo(tmp_path, name, files):
    '''A `file://` repository `<tmp>/<name>` in the standard layout, its trunk holding `files`. ->
    (trunk URL, a checkout of it at `<tmp>/seed-<name>`).'''
    server = tmp_path / name
    subprocess.run(['svnadmin', 'create', str(server)], check=True)
    url = f'file://{server}'
    _svn(tmp_path, 'mkdir', '-q', '-m', 'layout', f'{url}/trunk', f'{url}/tags', f'{url}/branches')
    seed = tmp_path / f'seed-{name}'
    _svn(tmp_path, 'checkout', '-q', f'{url}/trunk', str(seed))
    for rel, text in files.items():
        (seed / rel).write_text(text)
        _svn(seed, 'add', '-q', rel)
    _svn(seed, 'commit', '-q', '-m', 'A')
    return f'{url}/trunk', seed


@pytest.fixture
def svnprim(tmp_path):
    '''An svn repository `<tmp>/prim` whose trunk holds plugin.hu + p.hu + notes.txt, blessed as the
    primary of `<tmp>/home`. -> (base argv, the checkout, the trunk URL, another machine's checkout).'''
    trunk, seed = _repo(tmp_path, 'prim', {'plugin.hu': PLUGIN_HU, 'p.hu': BASE_P,
                                           'notes.txt': 'one\ntwo\nthree\n'})
    home = tmp_path / 'home'
    base = ['--home', str(home), '--os', 'pop', '-q']
    assert main(base + ['plugin', 'bless', f'svn+{trunk}']) == 0
    return base, home / '.config' / 'configsys' / 'plugins' / 'prim', trunk, seed


def _other_pushes(seed, path, text):
    _svn(seed, 'update', '-q')
    (seed / path).write_text(text)
    _svn(seed, 'commit', '-q', '-m', f'other: {path}')


def _remote_file(trunk, path='p.hu'):
    return _svn('/', 'cat', f'{trunk}/{path}')


def _revs(trunk):
    return int(_svn('/', 'info', '--show-item', 'revision', trunk))


class Scripted(primarygit.PushUI):
    def __init__(self, choice='stop', include=False, confirm=True):
        self.choice, self.include, self.confirm, self.asked = choice, include, confirm, []

    def ask(self, q):
        if q.kind == 'confirm-push':
            return self.confirm
        if q.kind == 'include-own':
            self.asked.append(('include', q.items))
            return self.include
        self.asked.append((q.kind, q.path))
        return self.choice


def _held(clone):
    return HeldStore(clone).changes()


def _clean(clone):
    assert _svn(clone, 'status') == ''
    assert primarygit._open(clone).in_progress() is None and _held(clone) == []


def test_bless_checks_it_out_with_svn(svnprim):
    base, clone, trunk, seed = svnprim
    assert (clone / '.svn').is_dir() and vcs.detect(clone) == 'svn'
    assert (clone / 'p.hu').read_text() == BASE_P
    assert primarygit.state(_ctx(base)) == primarygit.PrimaryState('prim', '^/trunk')


def test_the_journal_holds_configsys_edits_and_push_sends_them_in_one_commit(svnprim, capsys):
    base, clone, trunk, seed = svnprim
    before = _revs(trunk)
    assert main(base + ['picks', 'add', 'fzf']) == 0
    assert 'recorded in your primary (prim)' in capsys.readouterr().out
    held = _held(clone)
    assert [c['subject'] for c in held] == ['picks add fzf'] or len(held) == 1
    assert 'Made by configsys' in held[0]['body'] and list(held[0]['after']) == ['p.hu']
    assert _revs(trunk) == before and 'fzf' not in _remote_file(trunk)      # nothing left yet
    assert primarygit.state(_ctx(base)).ahead == 1
    assert main(base + ['picks', 'add', 'btop', '--machine', 'desk']) == 0
    assert primarygit.state(_ctx(base)).ahead == 2
    assert main(base + ['plugin', 'push']) == 0
    assert _revs(trunk) == before + 1                                       # one commit for both
    assert 'fzf' in _remote_file(trunk) and 'btop' in _remote_file(trunk)
    msg = _svn(clone, 'log', '-l', '1', '-r', 'HEAD:1', trunk)
    assert '2 changes' in msg and 'Made by configsys' in msg
    assert primarygit.state(_ctx(base)).ahead == 0
    _clean(clone)


def test_a_new_file_in_a_new_folder_is_added_on_push(svnprim):
    base, clone, trunk, seed = svnprim
    (clone / 'deep' / 'er').mkdir(parents=True)
    (clone / 'deep' / 'er' / 'x.txt').write_text('x\n')
    repo = primarygit._open(clone)
    assert repo.dirty() == {'deep/er/x.txt'}
    assert repo.commit_paths(['deep/er/x.txt'], 'add x', '')[0]
    assert repo.dirty() == set()
    ok, lines = primarygit.push(_ctx(base), Scripted())
    assert ok, lines
    assert _remote_file(trunk, 'deep/er/x.txt') == 'x'
    _clean(clone)


def test_push_combines_with_another_machines_commit_key_by_key(svnprim):
    base, clone, trunk, seed = svnprim
    assert main(base + ['picks', 'add', 'fzf']) == 0                    # this machine's column
    _other_pushes(seed, 'p.hu', BASE_P.replace('desk: [ jq ]', 'desk: [ jq tmux ]'))   # another's
    primarygit.fetch(_ctx(base))
    assert primarygit.state(_ctx(base)).behind == 1
    ui = Scripted()
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok, lines
    text = _remote_file(trunk)
    assert 'fzf' in text and 'tmux' in text and ui.asked == []
    _clean(clone)


def test_a_conflict_is_asked_and_settled_toward_the_side_you_pick(svnprim):
    base, clone, trunk, seed = svnprim
    (clone / 'notes.txt').write_text('one\nMINE\nthree\n')
    assert primarygit._open(clone).commit_paths(['notes.txt'], 'mine', '')[0]
    _other_pushes(seed, 'notes.txt', 'one\nTHEIRS\nthree\nfour\n')
    ui = Scripted('mine')
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok, lines
    assert ui.asked == [('file', 'notes.txt')]
    assert _remote_file(trunk, 'notes.txt') == 'one\nMINE\nthree\nfour'     # their other line kept
    _clean(clone)


def test_stop_leaves_everything_as_it_was(svnprim):
    base, clone, trunk, seed = svnprim
    (clone / 'notes.txt').write_text('one\nMINE\nthree\n')
    assert primarygit._open(clone).commit_paths(['notes.txt'], 'mine', '')[0]
    (clone / 'p.hu').write_text(BASE_P + '// a hand edit\n')            # not held
    head = primarygit.head(_ctx(base))
    _other_pushes(seed, 'notes.txt', 'one\nTHEIRS\nthree\n')
    ok, lines = primarygit.push(_ctx(base), Scripted('stop'))
    assert not ok and any('nothing was pushed' in ln for ln in lines), lines
    assert primarygit.head(_ctx(base)) == head
    assert (clone / 'notes.txt').read_text() == 'one\nMINE\nthree\n'
    assert (clone / 'p.hu').read_text().endswith('// a hand edit\n')
    assert _remote_file(trunk, 'notes.txt') == 'one\nTHEIRS\nthree'
    assert primarygit._open(clone).in_progress() is None
    assert len(_held(clone)) == 1


def test_hand_edits_stay_out_unless_you_include_them(svnprim):
    base, clone, trunk, seed = svnprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    (clone / 'notes.txt').write_text('one\ntwo\nthree\nmine\n')
    ui = Scripted(include=False)
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok and ui.asked == [('include', ('notes.txt',))], lines
    assert 'mine' not in _remote_file(trunk, 'notes.txt') and 'fzf' in _remote_file(trunk)
    assert _svn(clone, 'status').split() == ['M', 'notes.txt']


def test_a_hand_edit_on_a_held_file_stays_out_of_the_push(svnprim):
    base, clone, trunk, seed = svnprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    (clone / 'p.hu').write_text((clone / 'p.hu').read_text() + '// mine, by hand\n')
    assert primarygit._open(clone).dirty() == {'p.hu'}
    ok, lines = primarygit.push(_ctx(base), Scripted(include=False))
    assert ok, lines
    assert 'fzf' in _remote_file(trunk) and 'by hand' not in _remote_file(trunk)
    assert (clone / 'p.hu').read_text().endswith('// mine, by hand\n')


def test_hand_edits_come_back_on_top_of_a_combine(svnprim):
    base, clone, trunk, seed = svnprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    (clone / 'notes.txt').write_text('one\ntwo\nthree\nmine\n')
    _other_pushes(seed, 'p.hu', BASE_P.replace('desk: [ jq ]', 'desk: [ jq tmux ]'))
    ok, lines = primarygit.push(_ctx(base), Scripted(include=False))
    assert ok, lines
    assert 'tmux' in _remote_file(trunk) and 'mine' not in _remote_file(trunk, 'notes.txt')
    assert (clone / 'notes.txt').read_text().endswith('mine\n') and 'tmux' in (clone / 'p.hu').read_text()
    assert _svn(clone, 'status').split() == ['M', 'notes.txt']
    st = primarygit.state(_ctx(base))
    assert st.ahead == 0 and st.behind == 0


def test_undo_drops_a_held_edit_and_reverts_a_pushed_one(svnprim):
    base, clone, trunk, seed = svnprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    name, changes = primarygit.history(_ctx(base))
    assert name == 'prim' and changes[0].by_configsys and not changes[0].pushed
    assert changes[1].subject == 'A' and changes[1].pushed and not changes[1].by_configsys
    ok, lines = primarygit.undo(_ctx(base))
    assert ok and 'simply gone' in lines[0], lines
    assert 'fzf' not in (clone / 'p.hu').read_text()
    _clean(clone)
    assert main(base + ['picks', 'add', 'btop', '--machine', 'desk']) == 0
    assert main(base + ['plugin', 'push']) == 0
    ok, lines = primarygit.undo(_ctx(base))
    assert ok and 'with a new commit' in lines[0], lines
    assert 'desk: [ jq ]' in (clone / 'p.hu').read_text()
    held = _held(clone)
    assert len(held) == 1 and held[0]['subject'].startswith('Undo: ')      # held, like any change
    assert main(base + ['plugin', 'push']) == 0
    assert 'desk: [ jq ]' in _remote_file(trunk)
    _clean(clone)


def test_the_review_shows_what_comes_in_and_what_goes_out(svnprim):
    base, clone, trunk, seed = svnprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    _other_pushes(seed, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    primarygit.fetch(_ctx(base))
    rv = review.primary(clone)
    ins = [s for s in rv.sections if s.direction == review.IN][0]
    outs = [s for s in rv.sections if s.direction == review.OUT][0]
    assert [f.path for f in ins.files] == ['notes.txt']
    assert [f.path for f in outs.files] == ['p.hu'] and len(outs.commits) == 1
    assert outs.files[0].summary                       # the .hu change in words


def test_a_pretend_push_previews_without_touching_anything(svnprim, capsys):
    base, clone, trunk, seed = svnprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    capsys.readouterr()
    head = primarygit.head(_ctx(base))
    assert main(base + ['--pretend', 'plugin', 'push']) == 0
    out = capsys.readouterr().out
    assert '[pretend] would push 1 change' in out and 'nothing sent' in out
    assert primarygit.head(_ctx(base)) == head and 'fzf' not in _remote_file(trunk)
    assert len(_held(clone)) == 1


def test_an_svn_plugin_syncs_updates_and_keeps_your_edits(tmp_path):
    trunk, seed = _repo(tmp_path, 'thing', {'plugin.hu': '{ name: thing  requires-abi: 1  data: [ t.hu ] }\n',
                                            't.hu': '{ }\n'})
    base = ['--home', str(tmp_path / 'home'), '--os', 'pop', '-q']
    src = f'svn+{trunk}'
    assert main(base + ['plugin', 'add', src]) == 0
    dest = tmp_path / 'home' / '.config' / 'configsys' / 'plugins' / 'thing'
    assert vcs.detect(dest) == 'svn'
    _other_pushes(seed, 't.hu', '{ profiles: { x: [ git ] } }\n')
    out = plugins.sync(_ctx(base).runner, dest.parent, [{'source': src, 'ref': None}])
    assert out == [('thing', 'updated')] and 'profiles' in (dest / 't.hu').read_text()
    (dest / 't.hu').write_text('{ mine: 1 }\n')                         # an edit of yours
    _other_pushes(seed, 't.hu', '{ theirs: 1 }\n')
    out = plugins.sync(_ctx(base).runner, dest.parent, [{'source': src, 'ref': None}])
    assert out == [('thing', 'kept')] and (dest / 't.hu').read_text() == '{ mine: 1 }\n'
    assert primarygit.local_work(dest) == ['1 uncommitted change(s): t.hu']


def test_a_tag_ref_switches_to_it_and_latest_finds_it(tmp_path):
    trunk, seed = _repo(tmp_path, 'thing', {'plugin.hu': '{ name: thing  requires-abi: 1  data: [ t.hu ] }\n',
                                            't.hu': '{ }\n'})
    root = trunk.rsplit('/', 1)[0]
    _svn(tmp_path, 'copy', '-q', '-m', 'tag', trunk, f'{root}/tags/v1.2.0')
    _other_pushes(seed, 't.hu', '{ later: 1 }\n')
    base = ['--home', str(tmp_path / 'home'), '--os', 'pop', '-q']
    src = f'svn+{trunk}'
    assert main(base + ['plugin', 'add', src]) == 0
    dest = tmp_path / 'home' / '.config' / 'configsys' / 'plugins' / 'thing'
    assert (dest / 't.hu').read_text() == '{ later: 1 }\n'
    assert main(base + ['plugin', 'update', 'thing', '--latest']) == 0
    cfg = tmp_path / 'home' / '.config' / 'configsys' / 'configsys.hu'
    assert [d['ref'] for d in plugins.declared(cfg)] == ['v1.2.0']
    assert (dest / 't.hu').read_text() == '{ }\n'                          # at the tag, not trunk
    assert primarygit._open(dest).branch() == ''                           # a tag is a pin


def test_primary_verify_signed_refuses_an_svn_primary_it_cant_check(svnprim, capsys):
    base, clone, trunk, seed = svnprim
    assert main(base + ['config', 'set', 'primary-verify', 'signed']) == 0
    _other_pushes(seed, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    capsys.readouterr()
    main(base + ['plugin', 'sync'])
    out = capsys.readouterr().out
    assert 'Subversion commits carry no signature configsys can check' in out
    assert (clone / 'notes.txt').read_text() == 'one\ntwo\nthree\n'       # nothing moved


def test_dont_push_after_a_combine_takes_the_combine_back(svnprim):
    base, clone, trunk, seed = svnprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    _other_pushes(seed, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    (clone / 'mine-only.txt').write_text('unversioned, mine\n')
    head = primarygit.head(_ctx(base))
    ok, lines = primarygit.push(_ctx(base), Scripted(confirm=False))
    assert not ok and 'not combined in' in lines[-1], lines
    assert primarygit.head(_ctx(base)) == head
    assert 'four' not in (clone / 'notes.txt').read_text() and 'fzf' in (clone / 'p.hu').read_text()
    assert (clone / 'mine-only.txt').read_text() == 'unversioned, mine\n'
    assert 'fzf' not in _remote_file(trunk)
    ok, lines = primarygit.push(_ctx(base), Scripted())               # it combines again next time
    assert ok and 'fzf' in _remote_file(trunk) and 'four' in _remote_file(trunk, 'notes.txt'), lines


def test_a_file_you_deleted_and_they_changed_is_asked_about(svnprim):
    base, clone, trunk, seed = svnprim
    (clone / 'notes.txt').unlink()
    assert primarygit._open(clone).commit_paths(['notes.txt'], 'gone', '')[0]
    _other_pushes(seed, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    ui = Scripted('theirs')
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok, lines
    assert [p for _k, p in ui.asked] == ['notes.txt'], ui.asked
    assert _remote_file(trunk, 'notes.txt').endswith('four')
    assert (clone / 'notes.txt').read_text().endswith('four\n')


def test_a_deletion_is_pushed(svnprim):
    base, clone, trunk, seed = svnprim
    (clone / 'notes.txt').unlink()
    assert primarygit._open(clone).commit_paths(['notes.txt'], 'gone', '')[0]
    ok, lines = primarygit.push(_ctx(base), Scripted())
    assert ok, lines
    with pytest.raises(subprocess.CalledProcessError):
        _remote_file(trunk, 'notes.txt')
    _clean(clone)


def test_a_pretend_sync_moves_nothing(svnprim, capsys):
    base, clone, trunk, seed = svnprim
    _other_pushes(seed, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    head = primarygit.head(_ctx(base))
    assert main(base + ['--pretend', 'plugin', 'sync']) == 0
    assert '[pretend]' in capsys.readouterr().out
    assert primarygit.head(_ctx(base)) == head
    assert (clone / 'notes.txt').read_text() == 'one\ntwo\nthree\n'


def test_held_changes_count_as_work_and_plugin_init_skips_svn(svnprim, tmp_path):
    base, clone, trunk, seed = svnprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    lost = primarygit.local_work(clone)
    assert len(lost) == 1 and 'held change(s) not pushed yet' in lost[0]
    other = ['--home', str(tmp_path / 'h2'), '--os', 'pop', '-q']
    assert main(other + ['config', 'set', 'vcs-preference', 'svn', 'git']) == 0
    assert main(other + ['plugin', 'init', 'mine']) == 0
    made = tmp_path / 'h2' / '.config' / 'configsys' / 'plugins' / 'mine'
    assert (made / '.git').is_dir()                    # svn needs a server: init uses git


def test_svn_layout_names_the_plugin_dir():
    assert plugins.dir_name('svn+https://h/repos/conf/trunk') == 'conf'
    assert plugins.dir_name('svn://h/repos/conf/tags/v1') == 'conf'
    assert plugins.dir_name('svn://h/repos/conf') == 'conf'
    assert plugins.dir_name('github:me/trunk') == 'trunk'
