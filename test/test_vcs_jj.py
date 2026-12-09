'''A primary — and an ordinary plugin — kept in Jujutsu (docs/done/vcs-backends-plan.md phase 2): its
remote is an ordinary git repository (jj speaks git), cloned colocated with `jj git clone`, configsys's
edits committed by the journal and the bookmark moved over them, published by `plugin push` (a merge
commit with another machine's push — `.hu` files key by key, other files asked about), taken back by
`plugin undo`, listed by `plugin log`, compared by the review. `vcs-preference: [ jj git ]` makes jj
drive the colocated checkout. Real `jj` in temp dirs; skipped where it isn't installed (the podman
harness `test/run-vcs-in-podman.sh` has it).'''

import os
import shutil
import subprocess

import pytest

from configsys import plugins, primarygit, review, vcs
from configsys.app import Context, build_parser, main

from fakes import BASE_P, PLUGIN_HU, git as _git

pytestmark = [pytest.mark.skipif(shutil.which('jj') is None or shutil.which('git') is None,
                                 reason='jj not available'),
              pytest.mark.real_runner]


def _jj(cwd, *a):
    return subprocess.run(['jj', '--no-pager', '--color', 'never', *a], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def _ctx(base):
    return Context(build_parser().parse_args(base + ['inspect']))


@pytest.fixture(autouse=True)
def _identity(monkeypatch):
    monkeypatch.setenv('JJ_USER', 'Tester')
    monkeypatch.setenv('JJ_EMAIL', 't@example.com')
    for k, v in (('GIT_AUTHOR_NAME', 'Other'), ('GIT_AUTHOR_EMAIL', 'o@example.com'),
                 ('GIT_COMMITTER_NAME', 'Other'), ('GIT_COMMITTER_EMAIL', 'o@example.com')):
        monkeypatch.setenv(k, v)


@pytest.fixture
def jjprim(tmp_path):
    '''A bare git remote `<tmp>/prim.git` seeded (plain git) from `<tmp>/seed`, blessed as the primary
    of `<tmp>/home` with `vcs-preference: [ jj git ]`. -> (base argv, the jj clone, the remote, seed).'''
    remote, seed = tmp_path / 'prim.git', tmp_path / 'seed'
    _git(tmp_path, 'init', '-q', '--bare', '-b', 'main', str(remote))
    _git(tmp_path, 'clone', '-q', str(remote), str(seed))
    (seed / 'plugin.hu').write_text(PLUGIN_HU)
    (seed / 'p.hu').write_text(BASE_P)
    (seed / 'notes.txt').write_text('one\ntwo\nthree\n')
    _git(seed, 'add', '-A'); _git(seed, 'commit', '-qm', 'A'); _git(seed, 'push', '-q', 'origin', 'HEAD:main')
    home = tmp_path / 'home'
    base = ['--home', str(home), '--os', 'pop', '-q']
    assert main(base + ['config', 'set', 'vcs-preference', 'jj', 'git']) == 0
    assert main(base + ['plugin', 'bless', str(remote)]) == 0
    return base, home / '.config' / 'configsys' / 'plugins' / 'prim', remote, seed


def _other_pushes(seed, path, text):
    _git(seed, 'pull', '-q', '--rebase', 'origin', 'main')
    (seed / path).write_text(text)
    _git(seed, 'commit', '-qam', f'other: {path}'); _git(seed, 'push', '-q', 'origin', 'HEAD:main')


def _remote_file(remote, path='p.hu'):
    return _git(remote, 'show', f'main:{path}')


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
    assert _jj(clone, 'diff', '-r', '@', '--name-only') == ''
    assert primarygit._open(clone).in_progress() is None


def test_bless_clones_it_colocated_with_jj(jjprim):
    base, clone, remote, seed = jjprim
    assert (clone / '.jj').is_dir() and (clone / '.git').exists()
    assert vcs.detect(clone) == 'jj' and (clone / 'p.hu').read_text() == BASE_P
    assert vcs.detect(clone, ['git']) == 'git'          # the preference decides who drives it
    assert primarygit.state(_ctx(base)) == primarygit.PrimaryState('prim', 'main')


def test_the_journal_commits_configsys_edits_and_push_publishes_them(jjprim, capsys):
    base, clone, remote, seed = jjprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    assert 'recorded in your primary (prim)' in capsys.readouterr().out
    assert 'Made by configsys' in _jj(clone, 'log', '--no-graph', '-r', '@-', '-T', 'description')
    assert _jj(clone, 'log', '--no-graph', '-r', 'main', '-T', 'description.first_line()').startswith('picks add')
    assert primarygit.state(_ctx(base)).ahead == 1 and 'fzf' not in _remote_file(remote)
    assert main(base + ['plugin', 'push']) == 0
    assert 'fzf' in _remote_file(remote)
    assert primarygit.state(_ctx(base)).ahead == 0
    _clean(clone)


def test_push_combines_with_another_machines_push_key_by_key(jjprim):
    base, clone, remote, seed = jjprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    _other_pushes(seed, 'p.hu', BASE_P.replace('desk: [ jq ]', 'desk: [ jq tmux ]'))
    primarygit.fetch(_ctx(base))
    assert primarygit.state(_ctx(base)).behind == 1
    ui = Scripted()
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok, lines
    text = _remote_file(remote)
    assert 'fzf' in text and 'tmux' in text and ui.asked == []
    assert len(_git(remote, 'log', '-1', '--format=%P', 'main').split()) == 2      # a merge
    _clean(clone)


def test_a_conflict_is_asked_and_settled_toward_the_side_you_pick(jjprim):
    base, clone, remote, seed = jjprim
    (clone / 'notes.txt').write_text('one\nMINE\nthree\n')
    assert primarygit._open(clone).commit_paths(['notes.txt'], 'mine', '')[0]
    _other_pushes(seed, 'notes.txt', 'one\nTHEIRS\nthree\nfour\n')
    ui = Scripted('mine')
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok, lines
    assert ui.asked == [('file', 'notes.txt')]
    assert _remote_file(remote, 'notes.txt') == 'one\nMINE\nthree\nfour'
    _clean(clone)


def test_stop_leaves_everything_as_it_was(jjprim):
    base, clone, remote, seed = jjprim
    (clone / 'notes.txt').write_text('one\nMINE\nthree\n')
    assert primarygit._open(clone).commit_paths(['notes.txt'], 'mine', '')[0]
    (clone / 'p.hu').write_text(BASE_P + '// a hand edit\n')            # uncommitted (in @)
    head = primarygit.head(_ctx(base))
    _other_pushes(seed, 'notes.txt', 'one\nTHEIRS\nthree\n')
    ok, lines = primarygit.push(_ctx(base), Scripted('stop'))
    assert not ok and any('nothing was pushed' in ln for ln in lines)
    assert primarygit.head(_ctx(base)) == head
    assert (clone / 'notes.txt').read_text() == 'one\nMINE\nthree\n'
    assert (clone / 'p.hu').read_text().endswith('// a hand edit\n')
    assert _remote_file(remote, 'notes.txt') == 'one\nTHEIRS\nthree'
    assert primarygit._open(clone).in_progress() is None


def test_hand_edits_stay_out_unless_you_include_them(jjprim):
    base, clone, remote, seed = jjprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    (clone / 'notes.txt').write_text('one\ntwo\nthree\nmine\n')
    ui = Scripted(include=False)
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok and ui.asked == [('include', ('notes.txt',))], (ui.asked, lines)
    assert 'mine' not in _remote_file(remote, 'notes.txt') and 'fzf' in _remote_file(remote)
    assert _jj(clone, 'diff', '-r', '@', '--name-only') == 'notes.txt'


def test_hand_edits_come_back_on_top_of_a_combine(jjprim):
    base, clone, remote, seed = jjprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    (clone / 'notes.txt').write_text('one\ntwo\nthree\nmine\n')
    _other_pushes(seed, 'p.hu', BASE_P.replace('desk: [ jq ]', 'desk: [ jq tmux ]'))
    ok, lines = primarygit.push(_ctx(base), Scripted(include=False))
    assert ok, lines
    assert 'tmux' in _remote_file(remote) and 'mine' not in _remote_file(remote, 'notes.txt')
    assert (clone / 'notes.txt').read_text().endswith('mine\n') and 'tmux' in (clone / 'p.hu').read_text()
    assert _jj(clone, 'diff', '-r', '@', '--name-only') == 'notes.txt'
    assert primarygit.state(_ctx(base)).ahead == 0 and primarygit.state(_ctx(base)).behind == 0


def test_undo_drops_an_unpushed_edit_and_reverts_a_pushed_one(jjprim):
    base, clone, remote, seed = jjprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    name, changes = primarygit.history(_ctx(base))
    assert name == 'prim' and changes[0].by_configsys and not changes[0].pushed
    assert changes[1].subject == 'A' and changes[1].pushed and not changes[1].by_configsys
    ok, lines = primarygit.undo(_ctx(base))
    assert ok and 'simply gone' in lines[0] and 'op log' in lines[0], lines
    assert 'fzf' not in (clone / 'p.hu').read_text()
    assert main(base + ['picks', 'add', 'btop', '--machine', 'desk']) == 0
    assert main(base + ['plugin', 'push']) == 0
    ok, lines = primarygit.undo(_ctx(base))
    assert ok and 'with a new commit' in lines[0], lines
    assert 'desk: [ jq ]' in (clone / 'p.hu').read_text()
    _clean(clone)


def test_the_review_shows_what_comes_in_and_what_goes_out(jjprim):
    base, clone, remote, seed = jjprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    _other_pushes(seed, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    primarygit.fetch(_ctx(base))
    rv = review.primary(clone)
    assert not rv.error, rv.error
    ins = [s for s in rv.sections if s.direction == review.IN][0]
    outs = [s for s in rv.sections if s.direction == review.OUT][0]
    assert [f.path for f in ins.files] == ['notes.txt']
    assert [f.path for f in outs.files] == ['p.hu'] and len(outs.commits) == 1


def test_a_pretend_push_previews_without_touching_anything(jjprim, capsys):
    base, clone, remote, seed = jjprim
    assert main(base + ['picks', 'add', 'fzf']) == 0
    capsys.readouterr()
    head = primarygit.head(_ctx(base))
    assert main(base + ['--pretend', 'plugin', 'push']) == 0
    out = capsys.readouterr().out
    assert '[pretend] would push 1 change' in out and 'nothing sent' in out
    assert primarygit.head(_ctx(base)) == head and 'fzf' not in _remote_file(remote)


def test_a_jj_plugin_syncs_and_updates(tmp_path):
    remote, seed = tmp_path / 'thing.git', tmp_path / 'seed'
    _git(tmp_path, 'init', '-q', '--bare', '-b', 'main', str(remote))
    _git(tmp_path, 'clone', '-q', str(remote), str(seed))
    (seed / 'plugin.hu').write_text('{ name: thing  requires-abi: 1  data: [ t.hu ] }\n')
    (seed / 't.hu').write_text('{ }\n')
    _git(seed, 'add', '-A'); _git(seed, 'commit', '-qm', 'A'); _git(seed, 'push', '-q', 'origin', 'HEAD:main')
    base = ['--home', str(tmp_path / 'home'), '--os', 'pop', '-q']
    assert main(base + ['plugin', 'add', str(remote), '--vcs', 'jj']) == 0
    dest = tmp_path / 'home' / '.config' / 'configsys' / 'plugins' / 'thing'
    assert (dest / '.jj').is_dir()
    decl = [{'source': str(remote), 'ref': None, 'vcs': 'jj'}]
    _other_pushes(seed, 't.hu', '{ profiles: { x: [ git ] } }\n')
    out = plugins.sync(_ctx(base).runner, dest.parent, decl)
    assert out == [('thing', 'updated')] and 'profiles' in (dest / 't.hu').read_text()
    (dest / 't.hu').write_text('{ mine: 1 }\n')
    _other_pushes(seed, 't.hu', '{ theirs: 1 }\n')
    out = plugins.sync(_ctx(base).runner, dest.parent, decl)
    assert out == [('thing', 'kept')] and (dest / 't.hu').read_text() == '{ mine: 1 }\n'


def test_plugin_init_makes_a_jj_repository_when_you_prefer_it(tmp_path):
    base = ['--home', str(tmp_path / 'home'), '--os', 'pop', '-q']
    assert main(base + ['config', 'set', 'vcs-preference', 'jj', 'git']) == 0
    assert main(base + ['plugin', 'init', 'mine']) == 0
    made = tmp_path / 'home' / '.config' / 'configsys' / 'plugins' / 'mine'
    assert (made / '.jj').is_dir()
    assert _jj(made, 'log', '--no-graph', '-r', 'main', '-T', 'description.first_line()') == \
        'initial personal config (configsys plugin init)'
    assert os.environ.get('JJ_USER') == 'Tester'


def test_dont_push_after_a_combine_puts_head_back(jjprim):
    base, clone, remote, seed = jjprim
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


def test_a_file_you_deleted_and_they_changed_is_asked_about(jjprim):
    base, clone, remote, seed = jjprim
    (clone / 'notes.txt').unlink()
    assert primarygit._open(clone).commit_paths(['notes.txt'], 'gone', '')[0]
    _other_pushes(seed, 'notes.txt', 'one\ntwo\nthree\nfour\n')
    ui = Scripted('theirs')
    ok, lines = primarygit.push(_ctx(base), ui)
    assert ok, lines
    assert [p for _k, p in ui.asked] == ['notes.txt'], ui.asked
    assert _remote_file(remote, 'notes.txt').endswith('four')
    assert (clone / 'notes.txt').read_text().endswith('four\n')
