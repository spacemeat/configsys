'''merge3.py — a three-way line merge in pure Python, for when there is no `git merge-file` to ask.

The structural `.hu` merge (humerge) and a combine's "keep this side" both need a line merge of three
versions of a file: where only one side changed a region, take that side; where both changed it the
same way, take it once; where they changed it differently, it is a CONFLICT — written with git's
markers (`<<<<<<< mine`, `=======`, `>>>>>>> theirs`), or settled toward one side (`prefer`). git
users keep git's own merge-file (vcs.git.Git.merge_file); an hg / jj / fossil primary on a machine
without git uses this.

The regions come from the classic diff3 approach: the stretches where BOTH sides still match the base
(each side's matching blocks against the base, intersected) are stable; whatever lies between two
stable stretches is a region one or both sides changed.
'''

from difflib import SequenceMatcher


def _matches(base, other):
    return SequenceMatcher(None, base, other, autojunk=False).get_matching_blocks()


def _stable(base, a, b):
    '''[(base start, base end, a start, a end, b start, b end)] — the stretches both sides left as the
    base has them, in order, ending with an empty one at the three ends.'''
    out, ia, ib = [], 0, 0
    am, bm = _matches(base, a), _matches(base, b)
    while ia < len(am) and ib < len(bm):
        abase, amatch, alen = am[ia]
        bbase, bmatch, blen = bm[ib]
        lo, hi = max(abase, bbase), min(abase + alen, bbase + blen)
        if lo < hi:
            asub, bsub = amatch + (lo - abase), bmatch + (lo - bbase)
            out.append((lo, hi, asub, asub + hi - lo, bsub, bsub + hi - lo))
        if abase + alen < bbase + blen:
            ia += 1
        else:
            ib += 1
    out.append((len(base), len(base), len(a), len(a), len(b), len(b)))
    return out


def regions(base, a, b):
    '''Yield ('same', lines) for what is settled and ('conflict', base, a, b) for each region the two
    sides changed differently. Inputs are lists of lines.'''
    iz = ia = ib = 0
    for zlo, zhi, alo, ahi, blo, bhi in _stable(base, a, b):
        zs, as_, bs = base[iz:zlo], a[ia:alo], b[ib:blo]
        if as_ or bs or zs:
            if as_ == bs:
                yield 'same', as_
            elif as_ == zs:
                yield 'same', bs                       # only b changed it
            elif bs == zs:
                yield 'same', as_                      # only a changed it
            else:
                yield 'conflict', zs, as_, bs
        if zhi > zlo:
            yield 'same', base[zlo:zhi]
        iz, ia, ib = zhi, ahi, bhi


def merge(base, mine, theirs, labels=('mine', 'base', 'theirs'), *, prefer=None, marker_size=7):
    '''Merge three versions (bytes) -> (conflicts, merged bytes). `prefer` 'ours' / 'theirs' settles
    every conflict toward that side (no markers, conflicts 0). A binary input (a NUL byte) can't be
    line-merged: (-1, b'').'''
    if any(b'\0' in x for x in (base, mine, theirs)):
        return -1, b''
    split = lambda data: data.splitlines(keepends=True)   # noqa: E731
    out, conflicts = [], 0
    width = int(marker_size) if str(marker_size).isdigit() else 7
    for region in regions(split(base), split(mine), split(theirs)):
        if region[0] == 'same':
            out += region[1]
            continue
        _kind, _z, a, b = region
        if prefer == 'ours':
            out += a
            continue
        if prefer == 'theirs':
            out += b
            continue
        conflicts += 1
        for side in (a, b):
            if side and not side[-1].endswith(b'\n'):
                side[-1] += b'\n'                       # a marker always starts its own line
        out += [b'<' * width + b' ' + labels[0].encode() + b'\n', *a, b'=' * width + b'\n', *b,
                b'>' * width + b' ' + labels[2].encode() + b'\n']
    return conflicts, b''.join(out)
