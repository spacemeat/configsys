'''A primary — and an ordinary plugin — kept in CVS (docs/done/vcs-backends-plan.md phase 3, decision
7's depth): checked out with `cvs checkout`, configsys's edits HELD (vcs/held.py) and sent by `plugin
push` (combined with another machine's commit file by file, `.hu` key by key), a held change undone,
and the refusals: no undo of what's pushed, no taking an update back. Real `cvs` on `:local:` roots in
temp dirs; skipped where cvs isn't installed (`bash test/run-vcs-in-podman.sh` has it).'''

import os
import shutil
import subprocess

import pytest

from configsys import plugins, primarygit, vcs
from configsys.app import Context, build_parser, main
from configsys.vcs.held import HeldStore

from fakes import BASE_P, PLUGIN_HU

pytestmark = [pytest.mark.skipif(shutil.which('cvs') is None, reason='cvs not available'),
              pytest.mark.real_runner]


def _cvs(cwd, *a):
    env = {k: v for k, v in os.environ.items() if k != 'CVSROOT'}
    return subprocess.run(['cvs', '-Q', *a], cwd=cwd, check=True, capture_output=True, text=True,
                          env=env).stdout


def _ctx(base):
    return Context(build_parser().parse_args(base + ['inspect']))


def _module(tmp_path, name, files):
    '''A `:local:` root `<tmp>/root-<name>` holding module `name` with `files`. -> (the source
    `:local:<root>/<name>`, another machine's checkout at `<tmp>/seed-<name>`).'''
    root = tmp_path / f'root-{name}'
    cvsroot = f':local:{root}'
    _cvs(tmp_path, '-d', cvsroot, 'init')
    imp = tmp_path / f'import-{name}'
    imp.mkdir()
    for rel, text in files.items():
        (imp / rel).write_text(text)
    _cvs(imp, '-d', cvsroot, 'import', '-m', 'A', name, 'vendor', 'start')
    _cvs(tmp_path, '-d', cvsroot, 'checkout', '-d', f'seed-{name}', name)
    return f'{cvsroot}/{name}', tmp_path / f'seed-{name}'


@pytest.fixture
def cvsprim(tmp_path):
    src, seed = _module(tmp_path, 'prim', {'plugin.hu': PLUGIN_HU, 'p.hu': BASE_P,
                                           'notes.txt': 'one\ntwo\nthree\n'})
    home = tmp_path / 'home'
    base = ['--home', str(home), '--os', 'pop', '-q']
    assert main(base + ['plugin', 'bless', src]) == 0
    return base, home / '.config' / 'configsys' / 'plugins' / 'prim', src, seed


def _other_pushes(seed, path, text):
    _cvs(seed, 'update')
    new = not (seed / path).exists()
    (seed / path).write_text(text)
    if new:
        _cvs(seed, 'add', path)
    _cvs(seed, 'commit', '-m', f'other: {path}')


def _remote_file(src, path='p.hu'):
    root, module = src.rsplit('/', 1)
    return _cvs('/', '-d', root, 'checkout', '-p', f'{module}/{path}')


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
    repo = primarygit._open(clone)
    assert repo.dirty() == set() and repo.in_progress() is None and _held(clone) == []


def test_bless_checks_it_out_with_cvs(cvsprim):
    base, clone, src, seed = cvsprim
    assert (clone / 'CVS').is_dir() and vcs.detect(clone) == 'cvs'
    assert (clone / 'p.hu').read_text() == BASE_P
    assert primarygit._open(clone).push_url() == src
    assert primarygit.state(_ctx(base)) == primarygit.PrimaryState('prim', 'HEAD')


def test_the_journal_holds_configsys_edits_and_push_sends_them(cvsprim):
    base, clone, src, seed = cvsprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    held = _held(clone)
    assert len(held) == 1 and list(held[0]['after']) == ['p.hu']
    assert 'fzf' not in _remote_file(src)
    assert primarygit.state(_ctx(base)).ahead == 1
    assert primarygit._open(clone).dirty() == set()
    assert main(base + ['plugin', 'push']) == 0
    assert 'fzf' in _remote_file(src)
    assert primarygit.state(_ctx(base)).ahead == 0
    _clean(clone)


def test_a_new_file_in_a_new_folder_and_a_deletion_are_pushed(cvsprim):
    base, clone, src, seed = cvsprim
    (clone / 'deep').mkdir()
    (clone / 'deep' / 'x.txt').write_text('x\n')
    (clone / 'notes.txt').unlink()
    repo = primarygit._open(clone)
    assert repo.dirty() == {'deep/x.txt', 'notes.txt'}
    assert repo.commit_paths(['deep/x.txt', 'notes.txt'], 'add x, drop notes', '')[0]
    ok, lines = primarygit.push(_ctx(base), Scripted())
    assert ok, lines
    assert _remote_file(src, 'deep/x.txt') == 'x\n'
    assert _remote_file(src, 'notes.txt') == ''
    _clean(clone)


def test_push_combines_with_another_machines_commit_key_by_key(cvsprim):
    base, clone, src, seed = cvsprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    _other_pushes(seed, 'p.hu', BASE_P.replace('desk: [ jq ]', 'desk: [ jq tmux ]'))
    _other_pushes(seed, 'new.txt', 'theirs\n')
    primarygit.fetch(_ctx(base))
    assert primarygit.state(_ctx(base)).behind == 2                     # files, in CVS
    ui = Scripted()
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok, lines
    text = _remote_file(src)
    assert 'fzf' in text and 'tmux' in text and ui.asked == []
    assert (clone / 'new.txt').read_text() == 'theirs\n'
    _clean(clone)


def test_a_conflict_is_asked_and_settled_toward_the_side_you_pick(cvsprim):
    base, clone, src, seed = cvsprim
    (clone / 'notes.txt').write_text('one\nMINE\nthree\n')
    assert primarygit._open(clone).commit_paths(['notes.txt'], 'mine', '')[0]
    _other_pushes(seed, 'notes.txt', 'one\nTHEIRS\nthree\nfour\n')
    ui = Scripted('mine')
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok, lines
    assert ui.asked == [('file', 'notes.txt')]
    assert _remote_file(src, 'notes.txt') == 'one\nMINE\nthree\nfour\n'
    _clean(clone)


def test_stop_leaves_everything_as_it_was(cvsprim):
    base, clone, src, seed = cvsprim
    (clone / 'notes.txt').write_text('one\nMINE\nthree\n')
    assert primarygit._open(clone).commit_paths(['notes.txt'], 'mine', '')[0]
    (clone / 'p.hu').write_text(BASE_P + '// a hand edit\n')
    head = primarygit.head(_ctx(base))
    _other_pushes(seed, 'notes.txt', 'one\nTHEIRS\nthree\n')
    ok, lines = primarygit.push(_ctx(base), Scripted('stop'))
    assert not ok and any('nothing was pushed' in ln for ln in lines), lines
    assert primarygit.head(_ctx(base)) == head
    assert (clone / 'notes.txt').read_text() == 'one\nMINE\nthree\n'
    assert (clone / 'p.hu').read_text().endswith('// a hand edit\n')
    assert _remote_file(src, 'notes.txt') == 'one\nTHEIRS\nthree\n'
    assert len(_held(clone)) == 1


def test_hand_edits_stay_out_unless_you_include_them(cvsprim):
    base, clone, src, seed = cvsprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    (clone / 'notes.txt').write_text('one\ntwo\nthree\nmine\n')
    ui = Scripted(include=False)
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok and ui.asked == [('include', ('notes.txt',))], lines
    assert 'mine' not in _remote_file(src, 'notes.txt') and 'fzf' in _remote_file(src)
    assert primarygit._open(clone).dirty() == {'notes.txt'}


def test_undo_drops_a_held_edit_but_not_a_pushed_one(cvsprim):
    base, clone, src, seed = cvsprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    ok, lines = primarygit.undo(_ctx(base))
    assert ok and 'simply gone' in lines[0], lines
    assert 'fzf' not in (clone / 'p.hu').read_text()
    _clean(clone)
    assert main(base + ['picks', 'add', 'btop', '--machine', 'desk']) == 0
    assert main(base + ['plugin', 'push']) == 0
    ok, lines = primarygit.undo(_ctx(base))
    assert not ok and 'nothing to undo' in lines[0], lines        # CVS keeps no history to take back


def test_dont_push_after_a_combine_says_the_update_stays(cvsprim):
    base, clone, src, seed = cvsprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    _other_pushes(seed, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    ok, lines = primarygit.push(_ctx(base), Scripted(confirm=False))
    assert not ok and "CVS can't move a checkout back" in lines[-1], lines
    assert 'four' in (clone / 'notes.txt').read_text() and 'fzf' in (clone / 'p.hu').read_text()
    assert len(_held(clone)) == 1 and 'fzf' not in _remote_file(src)
    ok, lines = primarygit.push(_ctx(base), Scripted())
    assert ok and 'fzf' in _remote_file(src), lines


def test_a_cvs_plugin_syncs_updates_and_keeps_your_edits(tmp_path):
    src, seed = _module(tmp_path, 'thing', {'plugin.hu': '{ name: thing  requires-abi: 1  data: [ t.hu ] }\n',
                                            't.hu': '{ }\n'})
    base = ['--home', str(tmp_path / 'home'), '--os', 'pop', '-q']
    assert main(base + ['plugin', 'add', src]) == 0
    dest = tmp_path / 'home' / '.config' / 'configsys' / 'plugins' / 'thing'
    assert vcs.detect(dest) == 'cvs'
    _other_pushes(seed, 't.hu', '{ profiles: { x: [ git ] } }\n')
    out = plugins.sync(_ctx(base).runner, dest.parent, [{'source': src, 'ref': None}])
    assert out == [('thing', 'updated')] and 'profiles' in (dest / 't.hu').read_text()
    (dest / 't.hu').write_text('{ mine: 1 }\n')
    _other_pushes(seed, 't.hu', '{ theirs: 1 }\n')
    out = plugins.sync(_ctx(base).runner, dest.parent, [{'source': src, 'ref': None}])
    assert out == [('thing', 'kept')] and (dest / 't.hu').read_text() == '{ mine: 1 }\n'
    assert primarygit.local_work(dest) == ['1 uncommitted change(s): t.hu']


def test_a_tag_ref_pins_it_and_latest_finds_it(tmp_path):
    src, seed = _module(tmp_path, 'thing', {'plugin.hu': '{ name: thing  requires-abi: 1  data: [ t.hu ] }\n',
                                            't.hu': '{ }\n'})
    _cvs(seed, 'tag', 'v1_2_0')
    _other_pushes(seed, 't.hu', '{ later: 1 }\n')
    base = ['--home', str(tmp_path / 'home'), '--os', 'pop', '-q']
    assert main(base + ['plugin', 'add', src, '--ref', 'v1_2_0']) == 0
    dest = tmp_path / 'home' / '.config' / 'configsys' / 'plugins' / 'thing'
    assert (dest / 't.hu').read_text() == '{ }\n'
    assert primarygit._open(dest).branch() == ''                           # a tag is a pin
    assert main(base + ['plugin', 'update', 'thing', '--ref', 'HEAD']) == 0
    assert (dest / 't.hu').read_text() == '{ later: 1 }\n'


def test_a_pretend_sync_moves_nothing(cvsprim, capsys):
    base, clone, src, seed = cvsprim
    _other_pushes(seed, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    assert main(base + ['--pretend', 'plugin', 'sync']) == 0
    assert '[pretend]' in capsys.readouterr().out
    assert (clone / 'notes.txt').read_text() == 'one\ntwo\nthree\n'
