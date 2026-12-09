'''fossil.py — the Fossil backend: `Fossil` (the repository half) and `FossilSync` (the sync half).

A Fossil repository is one SQLite file; a checkout opens it. configsys keeps a clone's repository
file inside its checkout as `.configsys.fossil` (Fossil never lists its own repository among the
checkout's files) and turns autosync off there, so nothing reaches the remote except an explicit
push. `Fossil` runs `fossil` directly (argv lists, never a shell, `--` before file names) in the
checkout, and READS through `fossil sql --readonly` (every value hex-encoded, so no name or comment
can break a row apart).

How git's ideas map:
  * a branch is Fossil's branch (`trunk` is the default); a checkout is always on one;
  * "the remote's tip of a branch as of the last fetch" is its newest check-in that is not waiting
    to be sent (Fossil's `unsent` table holds what was made here and not pushed yet) — a symbolic
    `@remote:<branch>` revision, resolved whenever it is used;
  * commits made here fork freely (`--allow-fork`: the journal commits on top of what you have, as
    git does); a combine is `fossil merge` of the remote's tip, committed by `finish`, with your
    uncommitted edits in `fossil stash` meanwhile (Fossil merges have no merge tool: `.hu`
    conflicts are settled by configsys's structural merge from the three sides, like Jujutsu's);
  * dropping a check-in that was never pushed is `fossil purge checkins`, which keeps it in the
    repository's graveyard (`fossil purge undo` brings it back).
Fossil check-ins aren't checked for signatures (`primary-verify: signed` refuses it — fail closed).
'''

import os
import re
import shlex

from .base import (BRANCHES, HISTORY, LOCAL_COMMITS, REVIEW_DIFF, UNDO_AFTER_PUSH, Combine, Result, Vcs,
                   VcsSync, err, exe, is_bytecode, run)

REPO_FILE = '.configsys.fossil'                        # a clone's repository, inside its checkout
REMOTE = '@remote:'                                    # `@remote:<branch>`: the remote's tip of it
_STASH = 'configsys-push'
_NOT_PATHS = frozenset({'MERGED_WITH', 'BACKOUT', 'CHERRYPICK', 'INTEGRATE'})


def _F():
    return shlex.quote(exe('fossil'))


def lit(text):
    '''`text` as an SQL string literal.'''
    return "'" + str(text).replace("'", "''") + "'"


def _branch_rows(branch):
    return (f"select x.rid from tagxref x join tag t on t.tagid = x.tagid "
            f"where t.tagname = 'branch' and x.tagtype > 0 and x.value = {lit(branch)}")


def _anc(rid):
    '''SQL for the rids of `rid` and every ancestor of it (merge parents included).'''
    return (f'with recursive anc(rid) as (values({int(rid)}) union select p.pid from plink p join anc '
            f'on p.cid = anc.rid) select rid from anc')


def _remote_tip_sql(branch):
    return (f"select e.objid from event e where e.type = 'ci' and e.objid in ({_branch_rows(branch)}) "
            f"and e.objid not in (select rid from unsent) and e.objid not in (select rid from private) "
            f"order by e.mtime desc limit 1")


class Fossil(Vcs):
    '''The repository half of Fossil.'''

    name = 'fossil'
    label = 'Fossil'
    tool = 'fossil'
    component = 'fossil'
    markers = ('.fslckout', '_FOSSIL_')
    capabilities = frozenset({LOCAL_COMMITS, BRANCHES, HISTORY, REVIEW_DIFF, UNDO_AFTER_PUSH})

    def fossil(self, *args):
        return run([exe('fossil'), *args], cwd=str(self.root))

    def text(self, *args):
        r = self.fossil(*args)
        return r.stdout.strip() if r.ok else ''

    def _rows(self, sql):
        '''The rows of a read-only query whose columns are all hex(...) — decoded.'''
        r = self.fossil('sql', '--readonly', sql)
        if not r.ok:
            return []
        rows = []
        for ln in r.stdout.splitlines():
            if ln:
                rows.append(tuple(bytes.fromhex(c).decode('utf-8', 'surrogateescape') for c in ln.split('|')))
        return rows

    def _ints(self, sql):
        r = self.fossil('sql', '--readonly', sql)
        return [int(x) for x in r.stdout.split() if x.lstrip('-').isdigit()] if r.ok else []

    def _current(self):
        got = self._ints("select value from localdb.vvar where name = 'checkout'")
        return got[0] if got and got[0] > 0 else None

    def _rid(self, rev):
        '''The rid a revision names: a hash (or prefix), a tag, a branch (its newest check-in),
        `current` / `.`, or `@remote:<branch>`. None when it names nothing.'''
        if not rev:
            return None
        if rev in ('current', '.'):
            return self._current()
        if rev.startswith(REMOTE):
            got = self._ints(_remote_tip_sql(rev[len(REMOTE):]))
        else:
            got = self._ints(f"select symbolic_name_to_rid({lit(rev)}, 'ci')")
        return got[0] if got and got[0] > 0 else None

    def _uuid(self, rid):
        got = self._rows(f'select hex(uuid) from blob where rid = {int(rid)}') if rid else []
        return got[0][0] if got else ''

    def _ancestors(self, rid):
        return set(self._ints(_anc(rid))) if rid else set()

    def _only(self, a, b):
        '''rids reachable from rev `a` and not from rev `b` (b None: all of a's).'''
        ra = self._rid(a)
        if not ra:
            return set()
        return self._ancestors(ra) - self._ancestors(self._rid(b) if b else None)

    def _newest_first(self, rids, limit=None):
        if not rids:
            return []
        lim = f' limit {int(limit)}' if limit else ''
        return self._ints(f"select objid from event where type = 'ci' and objid in "
                          f"({','.join(str(int(r)) for r in rids)}) order by mtime desc{lim}")

    def _lines(self, rids):
        order = self._newest_first(rids)
        if not order:
            return []
        got = {int(r): (u, c) for r, u, c in self._rows(
            f"select hex(e.objid), hex(b.uuid), hex(coalesce(e.ecomment, e.comment, '')) from event e "
            f"join blob b on b.rid = e.objid where e.objid in ({','.join(map(str, order))})")}
        return [f'{got[r][0][:12]} {got[r][1].splitlines()[0] if got[r][1] else ""}'.rstrip()
                for r in order if r in got]

    def _changed(self, a, b=None):
        '''The files that differ from rev `a` to rev `b` (None: the working files).'''
        ua = self._uuid(self._rid(a))
        if not ua:
            return []
        args = ['diff', '--brief', '--from', ua]
        if b:
            ub = self._uuid(self._rid(b))
            if not ub:
                return []
            args += ['--to', ub]
        r = self.fossil(*args)
        out = []
        for ln in (r.stdout.splitlines() if r.ok else []):
            word, _sp, path = ln.partition(' ')
            if path.strip() and word.isupper():
                out.append(path.strip())
        return out

    def _files_at(self, rev):
        u = self._uuid(self._rid(rev))
        r = self.fossil('ls', '-r', u) if u else None
        return [ln for ln in r.stdout.splitlines() if ln] if r is not None and r.ok else []

    def _status(self):
        '''[(status word, path)] of `fossil changes` (merge bookkeeping lines left out).'''
        r = self.fossil('changes')
        out = []
        for ln in (r.stdout.splitlines() if r.ok else []):
            word, _sp, path = ln.partition(' ')
            if word and word not in _NOT_PATHS and path.strip():
                out.append((word, path.strip()))
        return out

    # -- reading the checkout ----------------------------------------------------

    def branch(self):
        return self.text('branch', 'current')

    def head(self):
        return self._uuid(self._current())

    def has_ref(self, ref):
        return self._rid(ref) is not None

    def ahead_behind(self, upstream):
        return len(self._only('current', upstream)), len(self._only(upstream, 'current'))

    def dirty(self):
        r = self.fossil('changes')
        if not r.ok:
            return None
        out = {p for _w, p in self._status()}
        return out | set(self.untracked())

    def in_progress(self):
        return 'merge' if self._ints('select count(*) from localdb.vmerge') not in ([], [0]) else None

    def ignored(self):
        return set()

    def incoming(self, upstream):
        base = self.merge_base('current', upstream)
        return set(self._changed(base, upstream)) if base else set(self._files_at(upstream))

    def push_url(self):
        url = self.text('remote')
        return '' if url in ('', 'off') else url

    def unshared_work(self):
        lost = []
        if not self.push_url():
            n = len(self._ints("select objid from event where type = 'ci'"))
            if n:
                lost.append(f'no remote: its {n} commit(s) exist only here')
        else:
            n = len(self._ints("select rid from unsent where rid in (select objid from event where type = 'ci')"))
            if n:
                lost.append(f'{n} commit(s) not on any remote (not pushed yet)')
        stashes = [ln for ln in self.text('stash', 'list').splitlines() if ln[:1] != ' ' and ':' in ln]
        if stashes:
            lost.append(f'{len(stashes)} stash(es)')
        return lost

    def fetch(self, url, interactive):
        return self.fossil('pull', '--once', url) if url else self.fossil('pull')

    # -- committing ------------------------------------------------------------

    def has_identity(self):
        return bool(self.text('user', 'default') or os.environ.get('FOSSIL_USER') or os.environ.get('USER'))

    def _track(self, paths):
        '''Make each of `paths` what's on disk: a new file added, a removed one forgotten.'''
        tracked = set(self._files_at('current'))
        new = [p for p in paths if p not in tracked and (self.root / p).exists()]
        gone = [p for p in paths if p in tracked and not (self.root / p).exists()]
        for args in (('add', '--', *new) if new else None, ('rm', '--soft', '--', *gone) if gone else None):
            if args:
                r = self.fossil(*args)
                if not r.ok:
                    return r
        return Result(0, b'', b'')

    def commit_paths(self, paths, subject, body, *, hooks=True, ident=()):
        if not paths:
            return True, ''
        tracked = self._track(paths)
        if not tracked.ok:
            return False, err(tracked, 200)
        r = self.fossil('commit', '--nosync', '--allow-fork', '--no-warnings', '-m', f'{subject}\n\n{body}',
                        '--', *paths)
        return r.ok, err(r, 200)

    # -- the primary's flows -----------------------------------------------------

    def tracking(self, branch):
        return f'{REMOTE}{branch}'

    def remote_default_branch(self):
        return 'trunk'

    def count_head(self):
        return len(self._ancestors(self._current()))

    def local_ids(self, upstream):
        rids = self._only('current', upstream)
        return {u for (u,) in self._rows(f"select hex(uuid) from blob where rid in ({','.join(map(str, rids))})")} \
            if rids else set()

    def log_entries(self, n):
        order = self._newest_first(self._ancestors(self._current()), n)
        out = []
        for rid in order:
            row = self._rows(f"select hex(b.uuid), hex(date(e.mtime)), hex(coalesce(e.ecomment, e.comment, '')) "
                             f"from event e join blob b on b.rid = e.objid where e.objid = {rid}")
            if not row:
                continue
            uuid, date, comment = row[0]
            parents = tuple(u for (u,) in self._rows(
                f'select hex(b.uuid) from plink p join blob b on b.rid = p.pid where p.cid = {rid} '
                f'order by p.isprim desc'))
            files = () if len(parents) > 1 else tuple(f for (f,) in self._rows(
                f'select hex(f.name) from mlink m join filename f on f.fnid = m.fnid where m.mid = {rid}'))
            subject, _nl, body = comment.partition('\n')
            out.append((uuid, uuid[:12], date, parents, subject, body.lstrip('\n'), files))
        return out

    def log_lines(self, base, tip=None):
        return self._lines(self._only(tip or 'current', base))

    def local_only_lines(self):
        if not self.push_url():
            return self.log_lines(None)
        unsent = set(self._ints('select rid from unsent'))
        return self._lines(self._ancestors(self._current()) & unsent)

    def outgoing_files(self, upstream):
        if upstream:
            base = self.merge_base('current', upstream)
            if base:
                return sorted(self._changed(base, 'current'))
        return sorted(self._files_at('current'))

    def added_files(self, rev):
        rid = self._rid(rev)
        return [f for (f,) in self._rows(
            f'select hex(f.name) from mlink m join filename f on f.fnid = m.fnid '
            f'where m.mid = {int(rid)} and m.pid = 0')] if rid else []

    def show(self, rev, path):
        u = self._uuid(self._rid(rev)) if rev else ''
        if not u:
            return None
        r = self.fossil('cat', '-r', u, '--', path)
        return r.out if r.ok else None

    def resolve(self, rev):
        return self._uuid(self._rid(rev)) or None

    def merge_base(self, a, b):
        ra, rb = self._rid(a), self._rid(b)
        common = self._ancestors(ra) & self._ancestors(rb)
        best = self._newest_first(common, 1)
        return self._uuid(best[0]) if best else None

    def count_between(self, base, tip):
        return len(self._only(tip, base))

    def diff(self, a, b=None):
        if a:
            paths = self._changed(a, b)
        else:
            paths = self._files_at(b or 'current')
        return self.diff_of(a, b, paths)

    def untracked(self):
        r = self.fossil('extras')
        return [p for p in (r.stdout.splitlines() if r.ok else []) if p and not is_bytecode(os.fsencode(p))]

    def switch_branch(self, target):
        r = self.fossil('update', '--nosync', target)
        return r.ok, err(r)

    def detach(self, rev):
        self.fossil('update', '--nosync', rev)

    def push(self, branch, interactive):
        return self.fossil('push')

    def _purge(self, uuid):
        '''Purge the check-in `uuid` (and its descendants) to the graveyard; checked, since `fossil
        purge` exits 0 when it refuses.'''
        r = self.fossil('purge', 'checkins', uuid)
        if self._rid(uuid):
            return Result(1, r.out, (r.stderr or r.stdout or 'fossil purge refused').encode())
        return Result(0, b'', b'')

    def reset_keep(self, rev):
        top = self.head()
        if not top or top == rev:
            return Result(0, b'', b'')
        drop = self._newest_first(self._only(top, rev))
        moved = self.fossil('update', '--nosync', rev)
        if not moved.ok:
            return moved
        oldest = drop[-1] if drop else None
        return self._purge(self._uuid(oldest)) if oldest else Result(0, b'', b'')

    def drop_head(self):
        top = self.head()
        parent = self._rows(f'select hex(b.uuid) from plink p join blob b on b.rid = p.pid '
                            f'where p.cid = {int(self._current() or 0)} and p.isprim')
        if not top or not parent:
            return Result(1, b'', b'nothing to drop')
        moved = self.fossil('update', '--nosync', parent[0][0])
        if not moved.ok:
            return moved
        return self._purge(top)

    def revert(self, rev, subject, body):
        rid = self._rid(rev)
        parent = self._rows(f'select hex(b.uuid) from plink p join blob b on b.rid = p.pid '
                            f'where p.cid = {int(rid or 0)} and p.isprim')
        if not parent:
            return False, 'it has no parent to go back to', 'conflict'
        return self.revert_by_merge(rev, parent[0][0], self._changed(parent[0][0], rev), subject, body)

    def discard(self, paths):
        self.fossil('revert', '--', *paths)

    def combine(self, upstream):
        return FossilCombine(self, upstream)

    # -- the words for doing it by hand --------------------------------------------------

    def abort_hint(self, busy):
        return f'`cd {self.root} && fossil undo`'

    def identity_how(self):
        return '`fossil user default <your-name>` in the checkout (or set FOSSIL_USER)'

    def recover_hint(self):
        return f'it is in the repository\'s graveyard (`cd {self.root} && fossil purge undo` brings it back)'

    def reset_hint(self, rev):
        return f'`cd {self.root} && fossil update {rev[:12]}`'

    def finish_by_hand(self, branch):
        return (f'`cd {self.root} && fossil pull && fossil merge {branch}`, settle the files Fossil '
                f'marks CONFLICT, `fossil commit`, then `fossil push`')


class FossilCombine(Combine):
    '''A combine in Fossil: your uncommitted edits in `fossil stash`; `fossil merge` of the remote's
    tip into the checkout (conflicted files carry markers and read CONFLICT); the merge committed by
    `finish`; `fossil undo` / a purge put things back on the way out.'''

    def __init__(self, repo, upstream):
        super().__init__(repo, upstream)
        self.head = repo.head()
        self.theirs = repo.resolve(upstream)
        self.stashed = None                            # the stash id holding your edits

    def set_aside(self):
        repo = self.repo
        if not repo._status():
            return True
        r = repo.fossil('stash', 'save', '-m', _STASH)
        found = re.search(r'stash (\d+) saved', r.stdout)
        self.stashed = found.group(1) if r.ok and found else None
        return bool(self.stashed)

    def replay(self):
        repo = self.repo
        if not self.theirs:
            return 'failed', [], 'the remote has nothing to combine with'
        r = repo.fossil('merge', '--nosync', self.theirs)
        if not r.ok:
            return 'failed', [], err(r)
        conflicted = [p for w, p in repo._status() if w == 'CONFLICT']
        return 'conflicts', conflicted + [p for p in self._delete_vs_change() if p not in conflicted], ''

    def _delete_vs_change(self):
        '''Files one side deleted and the other changed — `fossil merge` settles those silently (a
        deletion here wins over their edit), so configsys asks about them like any conflict.'''
        repo = self.repo
        base = repo.merge_base(self.head, self.theirs)
        if not base:
            return []
        mine, theirs = set(repo._changed(base, self.head)), set(repo._changed(base, self.theirs))
        out = []
        for path in sorted(mine & theirs):
            sides = [repo.show(rev, path) for rev in (self.head, self.theirs)]
            if (sides[0] is None) != (sides[1] is None):
                out.append(path)
        return out

    def stage(self, n, path):
        rev = {1: self.repo.merge_base(self.head, self.theirs), 2: self.head, 3: self.theirs}[n]
        return self.repo.show(rev, path)

    def take(self, path, side):
        from . import merge3
        base, mine, theirs = (self.stage(n, path) for n in (1, 2, 3))
        keep = mine if side == 'ours' else theirs
        target = self.repo.root / path
        if keep is None:
            if target.exists() or target.is_symlink():
                target.unlink()
            self.repo._track([path])
            return
        data = keep
        if base is not None and mine is not None and theirs is not None:
            rc, merged = merge3.merge(base, mine, theirs, prefer=side)
            if rc == 0:
                data = merged
        target.write_bytes(data)
        self.repo._track([path])

    def write(self, path, data):
        (self.repo.root / path).write_bytes(data)

    def mark(self, path):
        self.repo._track([path])

    def finish(self, message):
        return self.repo.fossil('commit', '--nosync', '--allow-fork', '--no-warnings', '-m', message)

    def restore(self, head):
        repo = self.repo
        if repo.in_progress():
            repo.fossil('undo')                        # back to before the merge, added files and all
            if repo.in_progress():
                repo.fossil('revert')
        top = repo.head()
        if top and top != head:
            repo.fossil('update', '--nosync', head)
            unsent = set(repo._ints('select rid from unsent'))
            mine = repo._only(top, head) & unsent
            if mine:
                repo._purge(repo._uuid(repo._newest_first(mine)[-1]))

    def bring_back(self):
        if not self.stashed:
            return None
        sid, self.stashed = self.stashed, None
        repo = self.repo
        r = repo.fossil('stash', 'apply', sid)
        if r.ok and not [p for w, p in repo._status() if w == 'CONFLICT']:
            repo.fossil('stash', 'drop', sid)
            return None
        repo.fossil('undo')
        return f'in Fossil\'s stash — `cd {repo.root} && fossil stash pop {sid}`'


class FossilSync(VcsSync):
    '''The sync half of Fossil: clone (the repository file inside the checkout, autosync off) / pull /
    update through the runner.'''

    vcs_class = Fossil

    @property
    def dq(self):
        return shlex.quote(str(self.root))

    def _fossil(self, args, **kw):
        return self.runner.run(f'cd {self.dq} && {_F()} {args}', **kw)

    def _repo(self):
        return Fossil(self.root)

    # -- upstream builds -------------------------------------------------------------------------

    builds = go_builds = True

    @staticmethod
    def sh_is_tree(src):
        src = shlex.quote(str(src))
        return f'{{ [ -e {src}/.fslckout ] || [ -e {src}/_FOSSIL_ ]; }}'

    @staticmethod
    def _sh_dirty(src):
        '''The edits and the files Fossil doesn't track (dotfiles — configsys's markers, the
        repository file — and ignored files aside), as text: empty = clean.'''
        return f'$(cd {shlex.quote(str(src))} && {_F()} changes && {_F()} extras)'

    @staticmethod
    def sh_tree_clean(src, keep):
        return f'{{ ! {FossilSync.sh_is_tree(src)} || [ -z "{FossilSync._sh_dirty(src)}" ]; }}'

    @staticmethod
    def sh_build_acquire(src, url, ref, *, claim, cloned, adopted, keep, guard_msg, force):
        '''(VcsSync.sh_build_acquire.) The clone's repository file lives inside the tree
        (`.configsys.fossil`, autosync off, as a plugin clone's does; its default user `configsys`,
        so a pull never asks who you are). A tree configsys made pulls
        from `url` (which fossil then remembers — a changed `repo:` re-points it), `checkout --force`d to `ref` (`trunk` for HEAD) and
        cleaned of every file Fossil doesn't track — ignored ones and dotfiles too — but `keep` and
        its own repository file; an adopted tree pulls and runs a plain `fossil update`.'''
        is_tree = FossilSync.sh_is_tree(src)
        guard = ('' if force else
                 f'{{ [ -z "{FossilSync._sh_dirty(src)}" ] || {{ {guard_msg}; exit 4; }}; }} && ')
        src = shlex.quote(str(src))
        repo = f'{src}/{REPO_FILE}'
        urlq = shlex.quote(url)
        rev = 'trunk' if ref == 'HEAD' else ref
        spare = shlex.quote(f'{keep},{REPO_FILE}')
        pristine = (f'( cd {src} && {_F()} pull {urlq} ) && '    # a URL given to pull is remembered: re-pointed
                    f'{guard}( cd {src} && {_F()} checkout --force -- {shlex.quote(rev)} && '
                    f"{_F()} clean --force --dotfiles --emptydirs --ignore '' --keep {spare} --disable-undo )")
        adopted_co = (f'( cd {src} && {_F()} pull && {_F()} update'
                      + ('' if ref == 'HEAD' else f' -- {shlex.quote(ref)}') + ' )')
        return (f'{claim}{{ {is_tree} || {{ mkdir -p {src} && '
                f'{_F()} clone --admin-user configsys -- {urlq} {repo} && '
                f'{_F()} user default configsys -R {repo} && {_F()} settings autosync off -R {repo} && '
                f'( cd {src} && {_F()} open --force --nosync -- {REPO_FILE} ) && touch {cloned}; }}; }} && '
                f'if [ -e {adopted} ]; then {adopted_co}; else {pristine}; fi')

    @staticmethod
    def sh_temp_checkout(url, dest, ref):
        return (f'mkdir -p {dest} && {_F()} clone -- {shlex.quote(url)} {dest}/{REPO_FILE} && '
                f'( cd {dest} && {_F()} open --nosync -- {REPO_FILE} {shlex.quote(ref)} )')

    def clone(self, url, env=None):
        repo = shlex.quote(str(self.root / REPO_FILE))
        return self.runner.run(
            f'mkdir -p {self.dq} && {_F()} clone -- {shlex.quote(url)} {repo} && '
            f'{_F()} settings autosync off -R {repo} && cd {self.dq} && {_F()} open --force --nosync -- {repo}',
            capture=False, env=env)

    def update(self, env=None):
        return self._fossil('pull', capture=False, env=env)

    def push_url(self):
        return ''

    def set_push_url(self, url):
        return None

    def set_origin_hint(self, url):
        return f'cd {self.root} && fossil remote {url}'

    def set_origin(self, url):
        return self._fossil(f'remote -- {shlex.quote(url)}', capture=True)

    def default_branch(self):
        return 'trunk'

    def _branches(self):
        return {b for (b,) in self._repo()._rows(
            "select distinct hex(x.value) from tagxref x join tag t on t.tagid = x.tagid "
            "where t.tagname = 'branch' and x.tagtype > 0")}

    def _is_branch(self, ref):
        return bool(ref) and ref in self._branches()

    def follows_branch(self, ref):
        return not ref or self._is_branch(ref)

    def sync_target(self, ref, follow_default):
        if not ref:
            return f'{REMOTE}trunk'
        return f'{REMOTE}{ref}' if self._is_branch(ref) else ref

    def unsigned_commits(self, since, target):
        repo = self._repo()
        rids = repo._only(target, since)
        return [f'{repo._uuid(r)[:12]} (Fossil check-ins carry no signature configsys can check)'
                for r in repo._newest_first(rids)]

    def checkout(self, ref, *, follow_default=False):
        '''Update the working files to `ref` as pulled: a branch -> the remote's newest check-in on it, a
        tag / check-in -> exactly it, no ref -> trunk's. Never over your work: uncommitted edits ->
        'kept' (Fossil would merge them forward); check-ins made here the target lacks -> 'ahead' /
        'diverged'.'''
        target = self.sync_target(ref, follow_default)
        if getattr(self.runner, 'pretend', False):
            self._fossil(f'update --nosync {shlex.quote(target)}', capture=True)
            return 'ok'
        repo = self._repo()
        want = repo.resolve(target)
        if not want:
            return 'failed'
        here = repo.head()
        if here == want:
            return 'ok'
        unsent = set(repo._ints('select rid from unsent'))
        if here and repo._only('current', want) & unsent:
            return 'ahead' if not repo._only(want, 'current') else 'diverged'
        if repo._status():
            return 'kept'
        r = self._fossil(f'update --nosync -- {want}', capture=True)
        return 'ok' if r is None or r.ok else 'failed'

    def _pulled(self, env):
        if not (self.root / REPO_FILE).exists() and not (self.root / '.fslckout').exists():
            return False
        r = self._fossil('pull', capture=True, env=env)
        return r is not None and r.ok and not getattr(r, 'pretended', False)

    def remote_tags(self, url, env=None):
        if not self._pulled(env):
            return None
        return sorted({t[4:] for (t,) in self._repo()._rows(
            "select distinct hex(t.tagname) from tag t join tagxref x on x.tagid = t.tagid "
            "where t.tagname like 'sym-%' and x.tagtype = 1")})

    def remote_branches(self, url, env=None):
        return self._branches() if (self.root / '.fslckout').exists() else None

    def fetch_rev(self, url, ref, env=None, *, cache=False):
        if not self._pulled(env):
            return None
        return self._repo().resolve(f'{REMOTE}{ref}' if self._is_branch(ref) else ref)

    def init_commit(self, message):
        repo = shlex.quote(str(self.root / REPO_FILE))
        self.runner.run(f'{_F()} init -- {repo} && {_F()} settings autosync off -R {repo} && '
                        f'cd {self.dq} && {_F()} open --force --nosync -- {repo}', capture=False)
        self._fossil('addremove', capture=False)
        return self._fossil(f'commit --nosync --no-warnings -m {shlex.quote(message)}', capture=False)


Fossil.sync_class = FossilSync
