'''A primary — and an ordinary plugin — kept in Mercurial (docs/todo/vcs-backends-plan.md phase 2):
synced with `hg clone` / `hg pull`, configsys's edits committed by the journal, published by `plugin
push` (combined by a merge with another machine's push — `.hu` files key by key, other files asked
about), taken back by `plugin undo`, listed by `plugin log`, compared by the review. Real `hg` in temp
dirs; skipped where hg isn't installed.'''

import shutil
import subprocess

import pytest

from configsys import plugins, primarygit, review, vcs
from configsys.app import Context, build_parser, main

from fakes import BASE_P, PLUGIN_HU

pytestmark = [pytest.mark.skipif(shutil.which('hg') is None, reason='hg not available'),
              pytest.mark.real_runner]


def _hg(cwd, *a):
    return subprocess.run(['hg', *a], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**__import__('os').environ, 'HGPLAIN': '1'}).stdout.strip()


def _ctx(base):
    return Context(build_parser().parse_args(base + ['inspect']))


@pytest.fixture
def hgprim(tmp_path, monkeypatch):
    '''An hg remote `<tmp>/prim` seeded from `<tmp>/seed` (plugin.hu + p.hu), blessed as the primary
    of `<tmp>/home`. -> (base argv, the synced clone, the remote, the seed clone).'''
    monkeypatch.setenv('HGUSER', 'Tester <t@example.com>')
    remote, seed = tmp_path / 'prim', tmp_path / 'seed'
    _hg(tmp_path, 'init', str(remote))
    _hg(tmp_path, 'clone', '-q', str(remote), str(seed))
    (seed / 'plugin.hu').write_text(PLUGIN_HU)
    (seed / 'p.hu').write_text(BASE_P)
    (seed / 'notes.txt').write_text('one\ntwo\nthree\n')
    _hg(seed, 'addremove', '-q'); _hg(seed, 'commit', '-qm', 'A'); _hg(seed, 'push', '-q')
    home = tmp_path / 'home'
    base = ['--home', str(home), '--os', 'pop', '-q']
    assert main(base + ['plugin', 'bless', str(remote)]) == 0
    return base, home / '.config' / 'configsys' / 'plugins' / 'prim', remote, seed


def _other_pushes(seed, path, text):
    _hg(seed, 'pull', '-q', '-u')
    (seed / path).write_text(text)
    _hg(seed, 'commit', '-qm', f'other: {path}'); _hg(seed, 'push', '-q')


def _remote_file(remote, path='p.hu'):
    return _hg(remote, 'cat', '-r', 'tip', f'path:{path}')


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


def _clean(clone):
    assert _hg(clone, 'status') == ''
    assert primarygit._open(clone).in_progress() is None


def test_bless_clones_it_with_hg(hgprim):
    base, clone, remote, seed = hgprim
    assert (clone / '.hg').is_dir() and not (clone / '.git').exists()
    assert vcs.detect(clone) == 'hg' and (clone / 'p.hu').read_text() == BASE_P
    assert primarygit.state(_ctx(base)) == primarygit.PrimaryState('prim', 'default')


def test_the_journal_commits_configsys_edits_and_push_publishes_them(hgprim, capsys):
    base, clone, remote, seed = hgprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    assert 'recorded in your primary (prim)' in capsys.readouterr().out
    log = _hg(clone, 'log', '-r', '.', '-T', '{desc}')
    assert 'Made by configsys' in log and 'fzf' in (clone / 'p.hu').read_text()
    assert _hg(clone, 'log', '-r', '.', '-T', '{phase}') == 'draft'
    assert primarygit.state(_ctx(base)).ahead == 1 and 'fzf' not in _remote_file(remote)
    assert main(base + ['plugin', 'push']) == 0
    assert 'fzf' in _remote_file(remote)
    assert _hg(clone, 'log', '-r', '.', '-T', '{phase}') == 'public'
    assert primarygit.state(_ctx(base)).ahead == 0
    _clean(clone)


def test_push_combines_with_another_machines_push_key_by_key(hgprim):
    base, clone, remote, seed = hgprim
    assert main(base + ['picks', 'add', 'fzf']) == 0                    # this machine's column
    _other_pushes(seed, 'p.hu', BASE_P.replace('desk: [ jq ]', 'desk: [ jq tmux ]'))   # another's
    primarygit.fetch(_ctx(base))
    assert primarygit.state(_ctx(base)).behind == 1
    ui = Scripted()
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok, lines
    text = _remote_file(remote)
    assert 'fzf' in text and 'tmux' in text and ui.asked == []
    assert len(_hg(clone, 'log', '-r', '.', '-T', '{p1node} {p2node}').split()) == 2   # a merge
    _clean(clone)


def test_a_conflict_is_asked_and_settled_toward_the_side_you_pick(hgprim):
    base, clone, remote, seed = hgprim
    (clone / 'notes.txt').write_text('one\nMINE\nthree\n')
    _hg(clone, 'commit', '-qm', 'mine')
    _other_pushes(seed, 'notes.txt', 'one\nTHEIRS\nthree\nfour\n')
    ui = Scripted('mine')
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok, lines
    assert ui.asked == [('file', 'notes.txt')]
    assert _remote_file(remote, 'notes.txt') == 'one\nMINE\nthree\nfour'    # their other line kept
    _clean(clone)


def test_stop_leaves_everything_as_it_was(hgprim):
    base, clone, remote, seed = hgprim
    (clone / 'notes.txt').write_text('one\nMINE\nthree\n')
    _hg(clone, 'commit', '-qm', 'mine')
    (clone / 'p.hu').write_text(BASE_P + '// a hand edit\n')            # uncommitted, set aside
    head = primarygit.head(_ctx(base))
    _other_pushes(seed, 'notes.txt', 'one\nTHEIRS\nthree\n')
    ok, lines = primarygit.push(_ctx(base), Scripted('stop'))
    assert not ok and any('nothing was pushed' in ln for ln in lines)
    assert primarygit.head(_ctx(base)) == head
    assert (clone / 'notes.txt').read_text() == 'one\nMINE\nthree\n'
    assert (clone / 'p.hu').read_text().endswith('// a hand edit\n')    # your edit came back
    assert _remote_file(remote, 'notes.txt') == 'one\nTHEIRS\nthree'
    assert primarygit._open(clone).in_progress() is None
    assert _hg(clone, 'shelve', '--list') == ''


def test_hand_edits_stay_out_unless_you_include_them(hgprim):
    base, clone, remote, seed = hgprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    (clone / 'notes.txt').write_text('one\ntwo\nthree\nmine\n')
    ui = Scripted(include=False)
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok and ui.asked == [('include', ('notes.txt',))]
    assert 'mine' not in _remote_file(remote, 'notes.txt') and 'fzf' in _remote_file(remote)
    assert _hg(clone, 'status') == 'M notes.txt'


def test_hand_edits_come_back_on_top_of_a_combine(hgprim):
    base, clone, remote, seed = hgprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    (clone / 'notes.txt').write_text('one\ntwo\nthree\nmine\n')
    _other_pushes(seed, 'p.hu', BASE_P.replace('desk: [ jq ]', 'desk: [ jq tmux ]'))
    ok, lines = primarygit.push(_ctx(base), Scripted(include=False))
    assert ok, lines
    assert 'tmux' in _remote_file(remote) and 'mine' not in _remote_file(remote, 'notes.txt')
    assert (clone / 'notes.txt').read_text().endswith('mine\n') and 'tmux' in (clone / 'p.hu').read_text()
    assert _hg(clone, 'status') == 'M notes.txt' and _hg(clone, 'shelve', '--list') == ''
    assert primarygit.state(_ctx(base)).ahead == 0 and primarygit.state(_ctx(base)).behind == 0


def test_undo_drops_an_unpushed_edit_and_reverts_a_pushed_one(hgprim):
    base, clone, remote, seed = hgprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    name, changes = primarygit.history(_ctx(base))
    assert name == 'prim' and changes[0].by_configsys and not changes[0].pushed
    assert changes[1].subject == 'A' and changes[1].pushed and not changes[1].by_configsys
    ok, lines = primarygit.undo(_ctx(base))
    assert ok and 'simply gone' in lines[0] and 'strip-backup' in lines[0]
    assert 'fzf' not in (clone / 'p.hu').read_text() and _hg(clone, 'log', '-T', 'x') == 'x'
    assert main(base + ['picks', 'add', 'btop', '--machine', 'desk']) == 0
    assert main(base + ['plugin', 'push']) == 0
    ok, lines = primarygit.undo(_ctx(base))
    assert ok and 'with a new commit' in lines[0], lines
    assert _hg(clone, 'log', '-r', '.', '-T', '{desc|firstline}').startswith('Undo: ')
    assert 'desk: [ jq ]' in (clone / 'p.hu').read_text()
    _clean(clone)


def test_the_review_shows_what_comes_in_and_what_goes_out(hgprim):
    base, clone, remote, seed = hgprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    _other_pushes(seed, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    primarygit.fetch(_ctx(base))
    rv = review.primary(clone)
    ins = [s for s in rv.sections if s.direction == review.IN][0]
    outs = [s for s in rv.sections if s.direction == review.OUT][0]
    assert [f.path for f in ins.files] == ['notes.txt']
    assert [f.path for f in outs.files] == ['p.hu'] and len(outs.commits) == 1
    assert outs.files[0].summary                       # the .hu change in words


def test_a_pretend_push_previews_without_touching_anything(hgprim, capsys):
    base, clone, remote, seed = hgprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    capsys.readouterr()
    head = primarygit.head(_ctx(base))
    assert main(base + ['--pretend', 'plugin', 'push']) == 0
    out = capsys.readouterr().out
    assert '[pretend] would push 1 change' in out and 'nothing sent' in out
    assert primarygit.head(_ctx(base)) == head and 'fzf' not in _remote_file(remote)


def test_an_hg_plugin_syncs_and_updates(tmp_path, monkeypatch):
    monkeypatch.setenv('HGUSER', 'Tester <t@example.com>')
    remote, seed = tmp_path / 'thing', tmp_path / 'seed'
    _hg(tmp_path, 'init', str(remote))
    _hg(tmp_path, 'clone', '-q', str(remote), str(seed))
    (seed / 'plugin.hu').write_text('{ name: thing  requires-abi: 1  data: [ t.hu ] }\n')
    (seed / 't.hu').write_text('{ }\n')
    _hg(seed, 'addremove', '-q'); _hg(seed, 'commit', '-qm', 'A'); _hg(seed, 'push', '-q')
    base = ['--home', str(tmp_path / 'home'), '--os', 'pop', '-q']
    assert main(base + ['plugin', 'add', str(remote)]) == 0
    dest = tmp_path / 'home' / '.config' / 'configsys' / 'plugins' / 'thing'
    assert vcs.detect(dest) == 'hg'
    _other_pushes(seed, 't.hu', '{ profiles: { x: [ git ] } }\n')
    out = plugins.sync(_ctx(base).runner, dest.parent, [{'source': str(remote), 'ref': None}])
    assert out == [('thing', 'updated')] and 'profiles' in (dest / 't.hu').read_text()
    (dest / 't.hu').write_text('{ mine: 1 }\n')                         # an edit of yours
    _other_pushes(seed, 't.hu', '{ theirs: 1 }\n')
    out = plugins.sync(_ctx(base).runner, dest.parent, [{'source': str(remote), 'ref': None}])
    assert out == [('thing', 'kept')] and (dest / 't.hu').read_text() == '{ mine: 1 }\n'
    assert primarygit.local_work(dest) == ['1 uncommitted change(s): t.hu']


def test_plugin_init_makes_an_hg_repository_when_you_prefer_it(tmp_path, monkeypatch):
    monkeypatch.setenv('HGUSER', 'Tester <t@example.com>')
    base = ['--home', str(tmp_path / 'home'), '--os', 'pop', '-q']
    assert main(base + ['config', 'set', 'vcs-preference', 'hg', 'git']) == 0
    assert main(base + ['plugin', 'init', 'mine']) == 0
    made = tmp_path / 'home' / '.config' / 'configsys' / 'plugins' / 'mine'
    assert (made / '.hg').is_dir() and not (made / '.git').exists()
    assert _hg(made, 'log', '-T', '{desc}') == 'initial personal config (configsys plugin init)'


def test_primary_verify_signed_refuses_an_hg_primary_it_cant_check(hgprim, capsys):
    base, clone, remote, seed = hgprim
    assert main(base + ['config', 'set', 'primary-verify', 'signed']) == 0
    _other_pushes(seed, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    capsys.readouterr()
    main(base + ['plugin', 'sync'])
    out = capsys.readouterr().out
    assert 'Mercurial commits carry no signature configsys can check' in out
    assert (clone / 'notes.txt').read_text() == 'one\ntwo\nthree\n'       # nothing moved


def test_set_source_within_hg_repoints_its_default_path(hgprim, tmp_path):
    base, clone, remote, seed = hgprim
    moved = tmp_path / 'moved' / 'prim'
    moved.parent.mkdir()
    shutil.copytree(remote, moved)
    assert main(base + ['plugin', 'set-source', 'prim', str(moved)]) == 0
    assert _hg(clone, 'paths', 'default') == str(moved)
    assert (clone / '.hg').is_dir() and not list(clone.parent.glob('prim.replaced-*'))


def test_update_latest_finds_an_hg_tag(tmp_path, monkeypatch):
    monkeypatch.setenv('HGUSER', 'Tester <t@example.com>')
    remote, seed = tmp_path / 'thing', tmp_path / 'seed'
    _hg(tmp_path, 'init', str(remote))
    _hg(tmp_path, 'clone', '-q', str(remote), str(seed))
    (seed / 'plugin.hu').write_text('{ name: thing  requires-abi: 1  data: [ t.hu ] }\n')
    (seed / 't.hu').write_text('{ }\n')
    _hg(seed, 'addremove', '-q'); _hg(seed, 'commit', '-qm', 'A'); _hg(seed, 'push', '-q')
    base = ['--home', str(tmp_path / 'home'), '--os', 'pop', '-q']
    assert main(base + ['plugin', 'add', str(remote)]) == 0
    _hg(seed, 'tag', 'v1.2.0'); _other_pushes(seed, 't.hu', '{ later: 1 }\n')
    assert main(base + ['plugin', 'update', 'thing', '--latest']) == 0
    cfg = tmp_path / 'home' / '.config' / 'configsys' / 'configsys.hu'
    assert [d['ref'] for d in plugins.declared(cfg)] == ['v1.2.0']
    dest = cfg.parent / 'plugins' / 'thing'
    assert (dest / 't.hu').read_text() == '{ }\n'                          # at the tag, not the tip


def test_dont_push_after_a_combine_puts_head_back(hgprim):
    base, clone, remote, seed = hgprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    _other_pushes(seed, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    (clone / 'mine-only.txt').write_text('untracked, mine\n')
    head = primarygit.head(_ctx(base))
    ok, lines = primarygit.push(_ctx(base), Scripted(confirm=False))
    assert not ok and 'not combined in' in lines[-1], lines
    assert primarygit.head(_ctx(base)) == head
    assert 'four' not in (clone / 'notes.txt').read_text() and 'fzf' in (clone / 'p.hu').read_text()
    assert (clone / 'mine-only.txt').read_text() == 'untracked, mine\n'
    assert 'fzf' not in _remote_file(remote)
    ok, lines = primarygit.push(_ctx(base), Scripted())               # it combines again next time
    assert ok and 'fzf' in _remote_file(remote) and 'four' in _remote_file(remote, 'notes.txt'), lines


def test_a_file_you_deleted_and_they_changed_is_asked_about(hgprim):
    base, clone, remote, seed = hgprim
    (clone / 'notes.txt').unlink()
    assert primarygit._open(clone).commit_paths(['notes.txt'], 'gone', '')[0]
    _other_pushes(seed, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    ui = Scripted('theirs')
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok, lines
    assert [p for _k, p in ui.asked] == ['notes.txt'], ui.asked
    assert _remote_file(remote, 'notes.txt').endswith('four')
    assert (clone / 'notes.txt').read_text().endswith('four\n')


def test_a_pretend_sync_moves_nothing(hgprim, capsys):
    base, clone, remote, seed = hgprim
    _other_pushes(seed, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    head = primarygit.head(_ctx(base))
    before = _hg(clone, 'log', '-T', '{node}\n')
    assert main(base + ['--pretend', 'plugin', 'sync']) == 0
    assert '[pretend]' in capsys.readouterr().out
    assert primarygit.head(_ctx(base)) == head and _hg(clone, 'log', '-T', '{node}\n') == before
    assert (clone / 'notes.txt').read_text() == 'one\ntwo\nthree\n'
