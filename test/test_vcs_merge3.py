'''vcs/merge3.py — the pure-Python three-way line merge an hg / jj / fossil primary uses where git isn't
installed: the same answers as `git merge-file` (checked against it on random inputs where git is
here, on inputs whose alignment is unambiguous), git's conflict markers, `prefer` settling a conflict toward one side, binary input refused —
plus humerge falling back to it, and `System.executable` finding a tool configsys installed off PATH.'''

import random
import shutil
import subprocess

import pytest

from configsys import humerge, vcs
from configsys.vcs import merge3

LABELS = ('mine', 'base', 'theirs')


def _m(base, mine, theirs, **kw):
    return merge3.merge(base.encode(), mine.encode(), theirs.encode(), LABELS, **kw)


def test_one_sided_changes_merge_cleanly():
    assert _m('a\nb\nc\n', 'A\nb\nc\n', 'a\nb\nC\n') == (0, b'A\nb\nC\n')
    assert _m('a\nb\n', 'a\nb\n', 'a\nb\nc\n') == (0, b'a\nb\nc\n')
    assert _m('a\nb\nc\n', 'a\nc\n', 'a\nb\nc\nd\n') == (0, b'a\nc\nd\n')


def test_the_same_change_on_both_sides_is_taken_once():
    assert _m('a\nb\n', 'a\nX\n', 'a\nX\n') == (0, b'a\nX\n')


def test_a_real_conflict_gets_gits_markers():
    rc, out = _m('a\nb\nc\n', 'a\nMINE\nc\n', 'a\nTHEIRS\nc\n')
    assert rc == 1
    assert out == b'a\n<<<<<<< mine\nMINE\n=======\nTHEIRS\n>>>>>>> theirs\nc\n'


def test_prefer_settles_a_conflict_toward_one_side():
    assert _m('a\nb\nc\n', 'a\nMINE\nc\n', 'a\nTHEIRS\nc\nd\n', prefer='ours') == (0, b'a\nMINE\nc\nd\n')
    assert _m('a\nb\nc\n', 'a\nMINE\nc\n', 'a\nTHEIRS\nc\nd\n', prefer='theirs') == (0, b'a\nTHEIRS\nc\nd\n')


def test_binary_input_is_refused():
    assert merge3.merge(b'a\0', b'b\0', b'c\0', LABELS) == (-1, b'')


@pytest.mark.real_runner
@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
def test_it_agrees_with_git_merge_file(tmp_path):
    # unique lines: with repeated lines the alignment is ambiguous, and difflib and git's xdiff may
    # each pick a different (equally valid) one
    rng = random.Random(7)
    fresh = iter(range(10 ** 6))
    for _ in range(150):
        base = rng.sample([f'line{i}' for i in range(12)], rng.randint(0, 9))

        def vary(lines):
            out = list(lines)
            for _ in range(rng.randint(0, 3)):
                op = rng.random()
                i = rng.randint(0, len(out))
                if op < 0.4 and out:
                    out[min(i, len(out) - 1)] = f'new{next(fresh)}'
                elif op < 0.7:
                    out.insert(i, f'new{next(fresh)}')
                elif out:
                    del out[min(i, len(out) - 1)]
            return out
        texts = [''.join(f'{w}\n' for w in t) for t in (base, vary(base), vary(base))]
        files = []
        for name, text in zip(('base', 'mine', 'theirs'), texts):
            (tmp_path / name).write_text(text)
            files.append(str(tmp_path / name))
        git = subprocess.run(['git', 'merge-file', '-p', '--ours', '-L', 'mine', '-L', 'base', '-L', 'theirs',
                              files[1], files[0], files[2]], capture_output=True)
        rc, ours = merge3.merge(texts[0].encode(), texts[1].encode(), texts[2].encode(), LABELS, prefer='ours')
        assert rc == 0 and ours == git.stdout, texts


def test_humerge_uses_it_where_git_isnt_installed(tmp_path, monkeypatch):
    paths = []
    for name, text in (('base', 'a\nb\nc\n'), ('mine', 'A\nb\nc\n'), ('theirs', 'a\nb\nC\n')):
        (tmp_path / name).write_text(text)
        paths.append(tmp_path / name)
    real_which = shutil.which
    monkeypatch.setattr(shutil, 'which', lambda t, *a, **k: None if t == 'git' else real_which(t, *a, **k))
    assert humerge._line_merge(*paths) == (0, b'A\nb\nC\n')
    (tmp_path / 'theirs').write_text('a\nB\nc\n')
    (tmp_path / 'mine').write_text('a\nX\nc\n')
    rc, text = humerge._line_merge(*paths)
    assert rc == 1 and b'<<<<<<< this machine' in text and b'>>>>>>> your other machine' in text


def test_a_tool_configsys_installed_off_path_is_found(tmp_path, monkeypatch):
    app = tmp_path / 'apps'
    (app / 'jujutsu').mkdir(parents=True)
    jj = app / 'jujutsu' / 'jj'
    jj.write_text('#!/bin/sh\n')
    monkeypatch.setenv('PATH', str(tmp_path / 'empty'))
    monkeypatch.delenv('HOMEBREW_PREFIX', raising=False)
    assert vcs.SYSTEMS['jj'].executable() is None and vcs.base.exe('jj') == 'jj'
    vcs.use_tool_dirs(tmp_path / 'home', app)
    assert vcs.SYSTEMS['jj'].executable() is None       # not executable: not a tool
    jj.chmod(0o755)
    assert vcs.SYSTEMS['jj'].executable() == str(jj) and vcs.base.exe('jj') == str(jj)
    assert vcs.SYSTEMS['jj'].missing() is None
