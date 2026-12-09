'''held.py — held changes, for the systems where a commit IS a publish (svn, cvs, p4).

docs/done/vcs-backends-plan.md decisions 2 and 10. On git a configsys edit is a local commit that a
`plugin push` publishes later. Subversion, CVS and Perforce have no local commits: committing sends
it to the server at once. So there configsys HOLDS the change instead — the paths an action wrote,
their content before and after, and the action's message — in `<state>/vcs-held/<plugin>/`, and a
`plugin push` sends every held change in one server commit whose message lists each action. Nothing
leaves the machine before a push, exactly as with git; the ↑ count counts held changes.

`HeldVcs` implements the whole `Vcs` contract over held changes, so primarygit, review.py and
plugins.py drive a centralized primary exactly as they drive git: a held change is a revision
(`held-N`), the server's revision the checkout sits at is the base below the first of them, and the
server's own revisions sit below that. A backend (svn.py, cvs.py, p4.py) supplies only the
primitives that talk to its tool — what the checkout has changed, a file at the base or a server
revision, learning the server's tip, bringing the checkout up to a revision, sending files in one
commit.

A push's combine (another machine pushed first) is settled HERE, in Python, not by the tool's own
update-with-conflicts: each file both sides changed is merged from the three sides (base, held,
the server's tip — vcs.merge3), asked about where they overlap, and only when everything is settled
are those files put back to their base, the checkout brought up to the tip (nothing local in the
way, so the tool's update can't conflict) and the merged content written. A Stop changes nothing.
'''

import hashlib
import json
import os
import time
from pathlib import Path

from .base import Combine, Result, Vcs, is_bytecode

PREFIX = 'held-'                                       # a held change's revision id: held-1, held-2, …
COMBINED = '~c'                                        # head() after a combine `reset_keep` can take back


def held_dir(root):
    '''Where the held changes of the checkout at `root` live: `<state>/vcs-held/<name>/` for a synced
    plugin (`<state>/plugins/<name>`), else beside the checkout (`.<name>.configsys-held`).'''
    root = Path(os.path.abspath(root))
    if root.parent.name == 'plugins':
        return root.parent.parent / 'vcs-held' / root.name
    return root.parent / f'.{root.name}.configsys-held'


def move_held(old_root, new_root):
    '''The checkout at `old_root` was renamed to `new_root`: its held changes go along.'''
    src, dst = held_dir(old_root), held_dir(new_root)
    if src.is_dir() and not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dst)


def drop_held(root):
    '''The checkout at `root` is being deleted: its held changes (already counted as work by
    `primarygit.local_work`, so this runs only when you said --force or there were none) go too.'''
    import shutil
    d = held_dir(root)
    if d.is_dir():
        shutil.rmtree(d)


class HeldStore:
    '''The held changes of one checkout, oldest first, with the bytes they recorded. `changes.json`
    holds the list; each blob is stored once under `blobs/<sha256>`. `remote.json` is what the last
    fetch learned about the server (its tip, the revisions and paths it has that the base lacks).'''

    def __init__(self, root):
        self.dir = held_dir(root)

    # -- the list --------------------------------------------------------------------------------

    def _read(self, name, default):
        try:
            return json.loads((self.dir / name).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return default

    def _write(self, name, data):
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / (name + '.tmp')
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding='utf-8')
        os.replace(tmp, self.dir / name)

    def state(self):
        return self._read('changes.json', {'next': 1, 'changes': []})

    def changes(self):
        '''[{id, subject, body, date, before: {path: blob|None}, after: {path: blob|None}}], oldest
        first.'''
        return self.state()['changes']

    def save(self, changes, next_id=None):
        st = self.state()
        st['changes'] = changes
        if next_id is not None:
            st['next'] = next_id
        if changes:
            self._write('changes.json', st)
        else:
            self.clear()

    def clear(self):
        '''No held change left (pushed, or each undone): the list and its blobs go.'''
        import shutil
        for name in ('changes.json',):
            try:
                (self.dir / name).unlink()
            except OSError:
                pass
        shutil.rmtree(self.dir / 'blobs', ignore_errors=True)

    # -- blobs -----------------------------------------------------------------------------------

    def put(self, data):
        '''Store `data` (bytes, or None for "absent") -> its key (None stays None).'''
        if data is None:
            return None
        key = hashlib.sha256(data).hexdigest()
        path = self.dir / 'blobs' / key
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return key

    def get(self, key):
        if key is None:
            return None
        try:
            return (self.dir / 'blobs' / key).read_bytes()
        except OSError:
            return None

    # -- what the last fetch learned --------------------------------------------------------------

    def remote(self):
        return self._read('remote.json', {})

    def set_remote(self, data):
        self._write('remote.json', data)

    def empty(self):
        return not self.changes()

    # -- the last combine, until it is pushed (so "don't push" can take it back) --------------------

    def combined(self):
        return self._read('combine.json', None)

    def set_combined(self, data):
        if data is None:
            try:
                (self.dir / 'combine.json').unlink()
            except OSError:
                pass
        else:
            self._write('combine.json', data)


def _now():
    return time.strftime('%Y-%m-%d', time.gmtime())


def _read_file(path):
    try:
        return path.read_bytes() if path.is_file() and not path.is_symlink() else (
            os.readlink(path).encode() if path.is_symlink() else None)
    except OSError:
        return None


class HeldVcs(Vcs):
    '''The `Vcs` contract over held changes (see the module docstring). A subclass supplies the
    primitives below the line; everything above it is shared.'''

    capabilities = frozenset()            # a subclass adds HISTORY / REVIEW_DIFF / UNDO_AFTER_PUSH

    def __init__(self, root):
        super().__init__(root)
        self.store = HeldStore(root)

    # ===== primitives a backend supplies =========================================================

    def _base(self):
        '''The server revision the checkout sits at (an id `has_ref` knows), or ''.'''
        raise NotImplementedError

    def _modified(self):
        '''{path: kind} for what the checkout changed against its base — 'M' changed, 'A' new (added
        or not under version control, ignored files aside), 'D' gone — or None when it can't tell.'''
        raise NotImplementedError

    def _base_show(self, path):
        '''The bytes of `path` at the base, or None (not there).'''
        raise NotImplementedError

    def _rev_show(self, rev, path):
        '''The bytes of `path` at server revision `rev`, or None.'''
        return None

    def _is_server_rev(self, rev):
        return False

    def _server_log(self, n):
        '''[(id, short, date, (parent,), subject, body, (files…))] for the server's newest `n`
        revisions at or below the base, newest first ([] when it can't be read).'''
        return []

    def _server_files(self, a, b):
        '''The paths that differ between server revisions `a` and `b`.'''
        return []

    def _remote_fetch(self, url, interactive):
        '''Learn the server's tip: -> (Result, {tip, log: [[id, subject]], files: [...]}).'''
        raise NotImplementedError

    def _pristine(self, paths):
        '''Make `paths` exactly as the base has them (a file not under version control: removed).'''
        raise NotImplementedError

    def _clear(self, paths):
        '''Make way for `_update_to`: nothing local left in `paths` for the update to merge into.'''
        self._pristine(paths)

    def _can_take_back(self):
        '''Can `_update_to` go back to an earlier base (so "don't push" undoes a combine)? A system
        that can't (cvs) says why instead.'''
        return None

    def _update_to(self, rev):
        '''Bring the checkout up to server revision `rev` (nothing local stands in the way). -> Result.'''
        raise NotImplementedError

    def _publish(self, paths, message):
        '''Send `paths` (as they are on disk; a missing one is a deletion) in ONE server commit. ->
        Result. Afterwards the base is the new revision.'''
        raise NotImplementedError

    def _forget(self, path):
        '''`path` is back as the base has it: undo whatever the tool was told about it (p4: no longer
        opened). Nothing by default.'''

    # ===== the held changes as revisions ==========================================================

    def _changes(self):
        return self.store.changes()

    def _ids(self):
        return [c['id'] for c in self._changes()]

    def _is_held(self, rev):
        return isinstance(rev, str) and rev.startswith(PREFIX)

    @staticmethod
    def _n(rev):
        '''A revision without the "combined since" mark head() may carry.'''
        return rev[:-len(COMBINED)] if isinstance(rev, str) and rev.endswith(COMBINED) else rev

    def _held_paths(self):
        out = set()
        for c in self._changes():
            out |= set(c['after'])
        return out

    def _held_content(self, path, upto=None):
        '''(True, bytes|None) — `path` as the held changes up to `upto` (None: all) leave it — or
        (False, None) when none of them touched it.'''
        changes = self._changes()
        if upto is not None:
            ids = [c['id'] for c in changes]
            if upto not in ids:
                return False, None
            changes = changes[:ids.index(upto) + 1]
        for c in reversed(changes):
            if path in c['after']:
                return True, self.store.get(c['after'][path])
        return False, None

    def _expected(self, path):
        '''`path` as committed here: the newest held change's bytes, else the base's.'''
        held, data = self._held_content(path)
        return data if held else self._base_show(path)

    def _current(self, path):
        return _read_file(self.root / path)

    def _parent(self, rev):
        ids = self._ids()
        if rev in ids:
            i = ids.index(rev)
            return ids[i - 1] if i else self._base()
        return None

    # ===== reading the checkout ===================================================================

    def head(self):
        '''The newest held change (else the base) — marked when a combine since can still be taken
        back, so primarygit sees the combine moved it.'''
        ids = self._ids()
        top = ids[-1] if ids else self._base()
        return top + COMBINED if top and self.store.combined() else top

    def has_ref(self, ref):
        ref = self._n(ref)
        if not ref:
            return False
        if self._is_held(ref):
            return ref in self._ids()
        return ref in (self._base(), self.store.remote().get('tip')) or self._is_server_rev(ref)

    def resolve(self, rev):
        return self._n(rev) if self.has_ref(rev) else None

    def dirty(self):
        mods = self._modified()
        if mods is None:
            return None
        held = self._held_paths()
        out = set()
        for path in set(mods) | held:
            if is_bytecode(os.fsencode(path)):
                continue
            if path in held:
                if self._current(path) != self._held_content(path)[1]:
                    out.add(path)                      # changed again, by hand, after configsys held it
            else:
                out.add(path)
        return out

    def untracked(self):
        mods = self._modified() or {}
        held = self._held_paths()
        return sorted(p for p, k in mods.items()
                      if k == 'A' and p not in held and not is_bytecode(os.fsencode(p)))

    def ignored(self):
        return set()

    def in_progress(self):
        return None

    def staged(self):
        return ''

    def tracking(self, branch):
        tip = self.store.remote().get('tip')
        return tip or self._base()

    def _behind(self):
        rem = self.store.remote()
        if not rem.get('tip') or rem.get('base') != self._base():
            return []
        return rem.get('log') or []

    def _outgoing_paths(self):
        return sorted(p for p in self._held_paths() if self._held_content(p)[1] != self._base_show(p))

    def ahead_behind(self, upstream):
        ahead = len(self._changes()) if self._outgoing_paths() else 0
        behind = len(self._behind()) if upstream == self.store.remote().get('tip') else 0
        return ahead, behind

    def incoming(self, upstream):
        rem = self.store.remote()
        if upstream != rem.get('tip') or rem.get('base') != self._base():
            return set()
        return set(rem.get('files') or ())

    def count_head(self):
        return len(self._changes())

    def local_ids(self, upstream):
        return set(self._ids())

    def _lines(self, changes):
        return [f'{c["id"]} {c["subject"]}' for c in reversed(changes)]

    def log_lines(self, base, tip=None):
        base, tip = self._n(base), self._n(tip)
        changes = self._changes()
        if tip is None or self._is_held(tip):
            if tip is not None:
                ids = [c['id'] for c in changes]
                changes = changes[:ids.index(tip) + 1] if tip in ids else []
            if self._is_held(base):
                ids = [c['id'] for c in changes]
                changes = changes[ids.index(base) + 1:] if base in ids else changes
            return self._lines(changes)
        if tip == self.store.remote().get('tip') and base != tip:
            return [f'{rid} {subject}' for rid, subject in reversed(self._behind())]
        return []

    def local_only_lines(self):
        return self._lines(self._changes())

    def log_entries(self, n):
        out = []
        changes = self._changes()
        for i in range(len(changes) - 1, -1, -1):
            c = changes[i]
            parent = changes[i - 1]['id'] if i else self._base()
            out.append((c['id'], c['id'], c['date'], (parent,), c['subject'], c['body'],
                        tuple(sorted(c['after']))))
        if len(out) < n:
            out += self._server_log(n - len(out))
        return out[:n]

    def outgoing_files(self, upstream):
        return self._outgoing_paths()

    def added_files(self, rev):
        for c in self._changes():
            if c['id'] == rev:
                return sorted(p for p in c['after'] if c['before'].get(p) is None and c['after'][p])
        return []

    def show(self, rev, path):
        rev = self._n(rev)
        if rev is None:
            return None
        if self._is_held(rev):
            held, data = self._held_content(path, rev)
            return data if held else self._base_show(path)
        if rev == self._base():
            return self._base_show(path)
        return self._rev_show(rev, path)

    def merge_base(self, a, b):
        a, b = self._n(a), self._n(b)
        chain = [self._base()] + self._ids()
        if a in chain and b in chain:
            return chain[min(chain.index(a), chain.index(b))]
        if a in chain or b in chain:
            return self._base() or None                # the held changes sit on the base
        return None

    def count_between(self, base, tip):
        base, tip = self._n(base), self._n(tip)
        chain = [self._base()] + self._ids()
        if base in chain and tip in chain:
            return max(0, chain.index(tip) - chain.index(base))
        if tip == self.store.remote().get('tip'):
            return len(self._behind())
        return 0

    def diff(self, a, b=None):
        a, b = self._n(a), self._n(b)
        if b is None or self._is_held(b) or b == self._base():
            if b is None:
                mods = self._modified() or {}
                held = self._held_paths()
                paths = held | {p for p, k in mods.items() if k != 'A' or p in held}
            else:
                paths = self._held_paths()
            return self.diff_of(a, b, paths)
        if self._is_server_rev(b):
            return self.diff_of(a, b, set(self._server_files(a, b)))
        return None

    def push_url(self):
        raise NotImplementedError

    def unshared_work(self):
        changes = self._changes()
        if not changes:
            return []
        subjects = ', '.join(c['subject'] for c in changes[-3:])
        return [f'{len(changes)} held change(s) not pushed yet ({subjects}) — kept in {self.store.dir}']

    # ===== committing = holding ===================================================================

    def has_identity(self):
        return True

    def _before(self, path):
        return self._expected(path)

    def commit_paths(self, paths, subject, body, *, hooks=True, ident=()):
        before, after = {}, {}
        for path in paths:
            old, new = self._before(path), self._current(path)
            if old != new:
                before[path], after[path] = self.store.put(old), self.store.put(new)
        if not after:
            return False, 'nothing to commit (no change from what is held)'
        self.store.set_combined(None)                  # a combine with a change on top stays
        st = self.store.state()
        change = {'id': f'{PREFIX}{st["next"]}', 'subject': subject, 'body': body, 'date': _now(),
                  'before': before, 'after': after}
        self.store.save(st['changes'] + [change], st['next'] + 1)
        return True, ''

    def fetch(self, url, interactive):
        r, info = self._remote_fetch(url, interactive)
        if r.ok:
            info['base'] = self._base()
            self.store.set_remote(info)
        return r

    # ===== the primary's flows ====================================================================

    def switch_branch(self, target):
        return False, f'{self.label} checkouts follow the URL they were made from'

    def detach(self, rev):
        pass

    def _message(self, changes):
        if len(changes) == 1:
            return changes[0]['subject'] + ('\n\n' + changes[0]['body'] if changes[0]['body'] else '')
        made = [c['body'] for c in changes if c['body']]
        lines = [f'{len(changes)} changes'] + [''] + [f'- {c["subject"]}' for c in changes]
        if made and all(m == made[0] for m in made) and len(made) == len(changes):
            lines += ['', made[0]]
        return '\n'.join(lines)

    def push(self, branch, interactive):
        changes = self._changes()
        paths = self._outgoing_paths()
        if not paths:
            self.store.clear()
            return Result(0, b'', b'')
        swapped = {}                                   # a held file you edited again: send the held bytes
        for path in paths:
            now, held = self._current(path), self._held_content(path)[1]
            if now != held:
                swapped[path] = now
                self._write(path, held)
        try:
            r = self._publish(paths, self._message(changes))
        finally:
            for path, data in swapped.items():
                self._write(path, data)
        if r.ok:
            self.store.clear()
            self.store.set_remote({})
            self.store.set_combined(None)
        return r

    def set_upstream(self, branch):
        pass

    def reset_keep(self, rev):
        '''Drop the held changes after `rev` (their edits stay in the files, as edits of yours).'''
        rev = self._n(rev) if rev == self.head() and self.store.combined() else rev
        ids = self._ids()
        done = self.store.combined()
        top = ids[-1] if ids else self._base()
        if done and rev == top:
            return self._uncombine(done)
        if rev == self.head():
            return Result(0, b'', b'')
        if rev == self._base():
            self.store.save([])
            return Result(0, b'', b'')
        if rev in ids:
            changes = self._changes()
            self.store.save(changes[:ids.index(rev) + 1])
            return Result(0, b'', b'')
        return Result(1, b'', f'{rev} is not a held change here'.encode())

    def _uncombine(self, done):
        '''Take back the last combine: its files back to the base they were on, the checkout back at
        that base, the held bytes and what the fetch knew as they were.'''
        why = self._can_take_back()
        if why:
            self.store.set_combined(None)
            return Result(1, b'', why.encode())
        paths = sorted(done['files'])
        self._clear(paths)
        r = self._update_to(done['base'])
        if not r.ok:
            return r
        for path, key in done['files'].items():
            self._write(path, self.store.get(key))
        changes = self._changes()
        for c in changes:
            for path, key in done['after'].get(c['id'], {}).items():
                c['after'][path] = key
        self.store.save(changes)
        self.store.set_remote(done.get('remote') or {})
        self.store.set_combined(None)
        return Result(0, b'', b'')

    def _write(self, path, data):
        f = self.root / path
        if data is None:
            if f.exists() or f.is_symlink():
                f.unlink()
            return
        f.parent.mkdir(parents=True, exist_ok=True)
        if f.is_symlink():
            f.unlink()
        f.write_bytes(data)

    def drop_head(self):
        '''Take back the newest held change: each of its files goes back to what it was before it —
        merged over anything that changed it since (a combine) — and the change is gone.'''
        from . import merge3
        changes = self._changes()
        if not changes:
            return Result(1, b'', b'no held change to drop')
        c = changes[-1]
        plan = {}
        for path in c['after']:
            before, after = self.store.get(c['before'][path]), self.store.get(c['after'][path])
            now = self._current(path)
            if now == after:
                plan[path] = before
            elif now == before:
                continue
            elif None in (before, after, now):
                return Result(1, b'', f'{path} changed again since'.encode())
            else:
                rc, merged = merge3.merge(after, now, before)
                if rc:
                    return Result(1, b'', f'{path} changed again since, on the same lines'.encode())
                plan[path] = merged
        for path, data in plan.items():
            self._write(path, data)
        self.store.save(changes[:-1])
        for path in c['after']:
            if path not in self._held_paths() and self._current(path) == self._base_show(path):
                self._forget(path)
        return Result(0, b'', b'')

    def revert(self, rev, subject, body):
        parent = self._parent(rev) if self._is_held(rev) else self._server_parent(rev)
        if parent is None:
            return False, f'{self.label} can\'t take back a change already pushed', 'conflict'
        if self._is_held(rev):
            c = next(c for c in self._changes() if c['id'] == rev)
            paths = sorted(c['after'])
        else:
            paths = self._server_files(parent, rev)
        return self.revert_by_merge(rev, parent, paths, subject, body)

    def _server_parent(self, rev):
        return None

    def discard(self, paths):
        for path in paths:
            held, data = self._held_content(path)
            if held:
                self._write(path, data)
            else:
                self._pristine([path])

    def combine(self, upstream):
        return HeldCombine(self, upstream)

    # ===== the words ==============================================================================

    def abort_hint(self, busy):
        return f'settle it by hand in {self.root}'

    def recover_hint(self):
        return ''

    def reset_hint(self, rev):
        return ''

    def finish_by_hand(self, branch):
        return (f'bring {self.root} up to date with {self.tool}, then send the held files '
                f'({", ".join(self._outgoing_paths()[:5])}) in one commit and remove {self.store.dir}')


class HeldCombine(Combine):
    '''A held primary's combine with what the server got since its base: every file both sides
    changed is merged from base / held / the server's tip, asked about where they overlap, and only
    `finish` touches the checkout (see the module docstring). No tool state is ever left half done.'''

    def __init__(self, repo, upstream):
        super().__init__(repo, upstream)
        self.result = {}                               # path -> settled bytes (None: deleted)
        self.sides = {}                                # path -> (base, mine, theirs)
        self.base = repo._base()

    def replay(self):
        repo = self.repo
        incoming = repo.incoming(self.upstream)
        if not incoming and not repo._behind():
            return 'failed', [], 'nothing to combine with (fetch first)'
        conflicted = []
        for path in sorted(incoming & repo._held_paths()):
            base = repo._base_show(path)
            mine = repo._held_content(path)[1]
            theirs = repo._rev_show(self.upstream, path)
            self.sides[path] = (base, mine, theirs)
            if mine == theirs or theirs == base:
                self.result[path] = mine
            elif mine == base:
                self.result[path] = theirs
            elif None in (base, mine, theirs):
                conflicted.append(path)                # deleted on one side, changed (or added) on the other
            else:
                merged = self._merged(path, base, mine, theirs)
                if merged is not None:
                    self.result[path] = merged
                else:
                    conflicted.append(path)
        return 'conflicts', conflicted, ''

    def _merged(self, path, base, mine, theirs):
        '''The clean merge of the three sides, or None (a conflict: the file is left with the line
        merge's markers in it, for "edit it yourself"). A `.hu` file merges key by key (humerge), as
        git's merge driver does — a line merge could join two edits into broken humon.'''
        from . import merge3
        if path.endswith('.hu'):
            try:
                from .. import humerge
                res = humerge.merge(base.decode('utf-8'), mine.decode('utf-8'), theirs.decode('utf-8'))
                if not res.conflicts and res.text is not None:
                    return res.text.encode('utf-8')
            except Exception:                          # noqa: BLE001 — unmergeable: settled as a file
                pass
        rc, merged = merge3.merge(base, mine, theirs)
        if rc == 0 and not path.endswith('.hu'):
            return merged
        if rc > 0:
            self.repo._write(path, merged)             # markers, for an edit by hand
        return None

    def stage(self, n, path):
        sides = self.sides.get(path)
        return sides[n - 1] if sides else None

    def take(self, path, side):
        from . import merge3
        base, mine, theirs = self.sides[path]
        keep = mine if side == 'ours' else theirs
        if keep is not None and None not in (base, mine, theirs):
            rc, merged = merge3.merge(base, mine, theirs, prefer=side)
            if rc == 0:
                keep = merged
        self.result[path] = keep
        self.repo._write(path, keep)                  # what primarygit reads back is the file

    def write(self, path, data):
        self.result[path] = data
        self.repo._write(path, data)

    def mark(self, path):
        self.result[path] = self.repo._current(path)

    def finish(self, message):
        repo = self.repo
        settled = dict(self.result)
        touched = sorted(settled)
        changes = repo._changes()
        repo.store.set_combined({
            'base': self.base, 'remote': repo.store.remote(),
            'files': {p: repo.store.put(self.sides[p][1]) for p in touched},
            'after': {c['id']: {p: c['after'][p] for p in touched if p in c['after']} for c in changes}})
        repo._clear(touched)
        r = repo._update_to(self.upstream)
        if not r.ok:
            for path, (base, mine, theirs) in self.sides.items():
                repo._write(path, mine)
            repo.store.set_combined(None)
            return r
        for path, data in settled.items():
            repo._write(path, data)
            for c in reversed(changes):
                if path in c['after']:
                    c['after'][path] = repo.store.put(data)
                    break
        repo.store.save(changes)
        repo.store.set_remote({})
        if not repo._outgoing_paths():
            repo.store.clear()                         # everything held was already on the server
            repo.store.set_combined(None)
        return Result(0, b'', b'')

    def restore(self, head):
        repo = self.repo
        for path, (base, mine, theirs) in self.sides.items():
            if repo._current(path) != mine:
                repo._write(path, mine)
