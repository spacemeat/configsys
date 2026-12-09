'''A primary — and an ordinary plugin — kept in Perforce (docs/done/vcs-backends-plan.md phase 3,
decision 6): a client per plugin per machine (`configsys-<plugin>-<machine>`, made by configsys and
deleted with the plugin, refused while the machine has no name), configsys's edits HELD (vcs/held.py)
and submitted in one numbered changelist by `plugin push` (combined with another workspace's submit
file by file, `.hu` key by key), undone, logged and reviewed. A real `p4d` per test, spawned by `p4`
over an `rsh:` port (no daemon, no network); skipped where p4 / p4d aren't installed (`bash
test/run-vcs-in-podman.sh` has them).'''

import os
import shutil
import subprocess

import pytest

from configsys import plugins, primarygit, review, vcs
from configsys.app import Context, build_parser, main
from configsys.vcs.held import HeldStore

from fakes import BASE_P, PLUGIN_HU

pytestmark = [pytest.mark.skipif(shutil.which('p4') is None or shutil.which('p4d') is None,
                                 reason='p4 / p4d not available'),
              pytest.mark.real_runner]


def _p4(port, client, cwd, *a, input=None):
    env = {k: v for k, v in os.environ.items() if k not in ('P4CLIENT', 'P4CONFIG')}
    return subprocess.run(['p4', '-p', port, *(['-c', client] if client else []), *a], cwd=cwd,
                          check=True, capture_output=True, text=True, env=env, input=input).stdout


def _ctx(base):
    return Context(build_parser().parse_args(base + ['inspect']))


def _server(tmp_path, monkeypatch, name, files):
    '''A p4d root `<tmp>/p4-<name>` whose `//depot/<name>` holds `files`, and another machine's
    workspace `<tmp>/seed-<name>` (client `seed-<name>`). -> (port, the source, the seed dir, client).'''
    monkeypatch.setenv('P4USER', 'tester')
    monkeypatch.delenv('P4CLIENT', raising=False)
    root = tmp_path / f'p4-{name}'
    root.mkdir()
    port = f'rsh:p4d -r {root} -L {root}/log -i -J off'
    seed, client = tmp_path / f'seed-{name}', f'seed-{name}'
    seed.mkdir()
    _p4(port, None, seed, 'client', '-i',
        input=f'Client: {client}\nRoot: {seed}\nOptions: allwrite noclobber\nView:\n\t//depot/{name}/... //{client}/...\n')
    for rel, text in files.items():
        (seed / rel).write_text(text)
    _p4(port, client, seed, 'add', '-t', 'text', *files)
    _p4(port, client, seed, 'submit', '-d', 'A')
    return port, f'p4:{port}//depot/{name}', seed, client


@pytest.fixture
def p4prim(tmp_path, monkeypatch):
    port, src, seed, client = _server(tmp_path, monkeypatch, 'prim',
                                      {'plugin.hu': PLUGIN_HU, 'p.hu': BASE_P, 'notes.txt': 'one\ntwo\nthree\n'})
    home = tmp_path / 'home'
    base = ['--home', str(home), '--os', 'pop', '-q']
    assert main(base + ['config', 'set', 'machine', 'laptop']) == 0
    assert main(base + ['plugin', 'bless', src]) == 0
    return base, home / '.config' / 'configsys' / 'plugins' / 'prim', (port, seed, client)


def _other_pushes(other, path, text):
    port, seed, client = other
    _p4(port, client, seed, 'sync', '-q')
    new = not (seed / path).exists()
    (seed / path).write_text(text)
    _p4(port, client, seed, 'add' if new else 'edit', path)
    _p4(port, client, seed, 'submit', '-d', f'other: {path}')


def _remote_file(other, path='p.hu'):
    port, seed, client = other
    return _p4(port, client, seed, 'print', '-q', f'//depot/prim/{path}')


def _changes(other):
    port, seed, client = other
    return _p4(port, client, seed, 'changes', '//depot/prim/...').splitlines()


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
    assert repo._opened() == {}


def test_bless_makes_a_client_for_this_machine(p4prim):
    base, clone, other = p4prim
    port = other[0]
    assert (clone / '.p4config').is_file() and vcs.detect(clone) == 'p4'
    assert (clone / 'p.hu').read_text() == BASE_P
    repo = primarygit._open(clone)
    assert repo.client == 'configsys-prim-laptop' and repo.conf.get('created')
    spec = _p4(port, None, clone, 'client', '-o', repo.client)
    assert 'allwrite' in spec and f'Root:\t{clone}' in spec
    assert primarygit.state(_ctx(base)) == primarygit.PrimaryState('prim', '//depot/prim')


def test_no_machine_name_no_client(tmp_path, monkeypatch, capsys):
    port, src, seed, client = _server(tmp_path, monkeypatch, 'thing', {'t.hu': '{ }\n'})
    base = ['--home', str(tmp_path / 'home'), '--os', 'pop', '-q']
    capsys.readouterr()
    assert main(base + ['plugin', 'add', src]) != 0
    assert 'configsys machine use' in capsys.readouterr().out
    assert 'configsys-thing' not in _p4(port, None, seed, 'clients')


def test_the_journal_holds_configsys_edits_and_push_submits_one_changelist(p4prim):
    base, clone, other = p4prim
    before = len(_changes(other))
    assert main(base + ['picks', 'add', 'fzf']) == 0
    assert main(base + ['picks', 'add', 'btop', '--machine', 'desk']) == 0
    assert len(_held(clone)) == 2 and 'fzf' not in _remote_file(other)
    assert primarygit.state(_ctx(base)).ahead == 2
    assert main(base + ['plugin', 'push']) == 0
    assert len(_changes(other)) == before + 1
    assert 'fzf' in _remote_file(other) and 'btop' in _remote_file(other)
    assert '2 changes' in _changes(other)[0]
    assert primarygit.state(_ctx(base)).ahead == 0
    _clean(clone)


def test_new_and_deleted_files_are_reconciled_on_push(p4prim):
    base, clone, other = p4prim
    (clone / 'deep').mkdir()
    (clone / 'deep' / 'x.txt').write_text('x\n')
    (clone / 'notes.txt').unlink()
    (clone / 'stray.txt').write_text('not recorded\n')
    repo = primarygit._open(clone)
    assert repo.dirty() == {'deep/x.txt', 'notes.txt', 'stray.txt'}
    assert repo.commit_paths(['deep/x.txt', 'notes.txt'], 'add x, drop notes', '')[0]
    ok, lines = primarygit.push(_ctx(base), Scripted(include=False))
    assert ok, lines
    assert _remote_file(other, 'deep/x.txt') == 'x\n'
    files = _p4(other[0], other[2], other[1], 'files', '-e', '//depot/prim/...')
    assert 'stray.txt' not in files and 'notes.txt' not in files and 'deep/x.txt' in files
    assert primarygit._open(clone).dirty() == {'stray.txt'}


def test_push_combines_with_another_workspaces_submit_key_by_key(p4prim):
    base, clone, other = p4prim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    _other_pushes(other, 'p.hu', BASE_P.replace('desk: [ jq ]', 'desk: [ jq tmux ]'))
    primarygit.fetch(_ctx(base))
    assert primarygit.state(_ctx(base)).behind == 1
    ui = Scripted()
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok, lines
    text = _remote_file(other)
    assert 'fzf' in text and 'tmux' in text and ui.asked == []
    _clean(clone)


def test_a_conflict_is_asked_and_settled_toward_the_side_you_pick(p4prim):
    base, clone, other = p4prim
    (clone / 'notes.txt').write_text('one\nMINE\nthree\n')
    assert primarygit._open(clone).commit_paths(['notes.txt'], 'mine', '')[0]
    _other_pushes(other, 'notes.txt', 'one\nTHEIRS\nthree\nfour\n')
    ui = Scripted('mine')
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok, lines
    assert ui.asked == [('file', 'notes.txt')]
    assert _remote_file(other, 'notes.txt') == 'one\nMINE\nthree\nfour\n'
    _clean(clone)


def test_stop_leaves_everything_as_it_was(p4prim):
    base, clone, other = p4prim
    (clone / 'notes.txt').write_text('one\nMINE\nthree\n')
    assert primarygit._open(clone).commit_paths(['notes.txt'], 'mine', '')[0]
    head = primarygit.head(_ctx(base))
    _other_pushes(other, 'notes.txt', 'one\nTHEIRS\nthree\n')
    ok, lines = primarygit.push(_ctx(base), Scripted('stop'))
    assert not ok and any('nothing was pushed' in ln for ln in lines), lines
    assert primarygit.head(_ctx(base)) == head
    assert (clone / 'notes.txt').read_text() == 'one\nMINE\nthree\n'
    assert _remote_file(other, 'notes.txt') == 'one\nTHEIRS\nthree\n'
    assert len(_held(clone)) == 1


def test_dont_push_after_a_combine_takes_the_combine_back(p4prim):
    base, clone, other = p4prim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    _other_pushes(other, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    head = primarygit.head(_ctx(base))
    ok, lines = primarygit.push(_ctx(base), Scripted(confirm=False))
    assert not ok and 'not combined in' in lines[-1], lines
    assert primarygit.head(_ctx(base)) == head
    assert 'four' not in (clone / 'notes.txt').read_text() and 'fzf' in (clone / 'p.hu').read_text()
    ok, lines = primarygit.push(_ctx(base), Scripted())
    assert ok and 'fzf' in _remote_file(other) and 'four' in _remote_file(other, 'notes.txt'), lines


def test_undo_drops_a_held_edit_and_reverts_a_submitted_one(p4prim):
    base, clone, other = p4prim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    name, changes = primarygit.history(_ctx(base))
    assert changes[0].by_configsys and not changes[0].pushed
    assert changes[1].subject == 'A' and changes[1].pushed
    ok, lines = primarygit.undo(_ctx(base))
    assert ok and 'simply gone' in lines[0], lines
    _clean(clone)
    assert main(base + ['picks', 'add', 'btop', '--machine', 'desk']) == 0
    assert main(base + ['plugin', 'push']) == 0
    ok, lines = primarygit.undo(_ctx(base))
    assert ok and 'with a new commit' in lines[0], lines
    assert main(base + ['plugin', 'push']) == 0
    assert 'desk: [ jq ]' in _remote_file(other)
    _clean(clone)


def test_the_review_shows_what_comes_in_and_what_goes_out(p4prim):
    base, clone, other = p4prim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    _other_pushes(other, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    primarygit.fetch(_ctx(base))
    rv = review.primary(clone)
    ins = [s for s in rv.sections if s.direction == review.IN][0]
    outs = [s for s in rv.sections if s.direction == review.OUT][0]
    assert [f.path for f in ins.files] == ['notes.txt']
    assert [f.path for f in outs.files] == ['p.hu'] and len(outs.commits) == 1


def test_a_p4_plugin_syncs_keeps_your_edits_and_remove_deletes_its_client(tmp_path, monkeypatch):
    port, src, seed, client = _server(tmp_path, monkeypatch, 'thing',
                                      {'plugin.hu': '{ name: thing  requires-abi: 1  data: [ t.hu ] }\n',
                                       't.hu': '{ }\n'})
    other = (port, seed, client)
    base = ['--home', str(tmp_path / 'home'), '--os', 'pop', '-q']
    assert main(base + ['config', 'set', 'machine', 'desk']) == 0
    assert main(base + ['plugin', 'add', src]) == 0
    dest = tmp_path / 'home' / '.config' / 'configsys' / 'plugins' / 'thing'
    assert vcs.detect(dest) == 'p4'
    _other_pushes(other, 't.hu', '{ profiles: { x: [ git ] } }\n')
    out = plugins.sync(_ctx(base).runner, dest.parent, [{'source': src, 'ref': None}])
    assert out == [('thing', 'updated')] and 'profiles' in (dest / 't.hu').read_text()
    (dest / 't.hu').write_text('{ mine: 1 }\n')
    _other_pushes(other, 't.hu', '{ theirs: 1 }\n')
    out = plugins.sync(_ctx(base).runner, dest.parent, [{'source': src, 'ref': None}])
    assert out == [('thing', 'kept')] and (dest / 't.hu').read_text() == '{ mine: 1 }\n'
    (dest / 't.hu').write_text((dest / 't.hu').read_text())
    assert main(base + ['plugin', 'remove', 'thing', '--force']) == 0
    assert not dest.exists() and 'configsys-thing-desk' not in _p4(port, None, seed, 'clients')


def test_primary_verify_signed_refuses_a_p4_primary_it_cant_check(p4prim, capsys):
    base, clone, other = p4prim
    assert main(base + ['config', 'set', 'primary-verify', 'signed']) == 0
    _other_pushes(other, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    capsys.readouterr()
    main(base + ['plugin', 'sync'])
    assert 'Perforce commits carry no signature configsys can check' in capsys.readouterr().out
    assert (clone / 'notes.txt').read_text() == 'one\ntwo\nthree\n'


def test_a_pretend_sync_moves_nothing(p4prim, capsys):
    base, clone, other = p4prim
    _other_pushes(other, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    assert main(base + ['--pretend', 'plugin', 'sync']) == 0
    assert '[pretend]' in capsys.readouterr().out
    assert (clone / 'notes.txt').read_text() == 'one\ntwo\nthree\n'
