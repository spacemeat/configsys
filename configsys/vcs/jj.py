'''jj.py — the Jujutsu backend: `Jj` (the repository half) and `JjSync` (the sync half).

Jujutsu stores its history in git (a plugin clone is colocated: `.jj` beside `.git`, so git tools
see it too — and `vcs-preference:` says which of the two drives it). `Jj` runs `jj` directly (argv
lists, never a shell; `--no-pager --color never`) with an env scrubbed of git's repository-locating
variables (jj runs git to fetch and push). File names reach jj as `root:"…"` filesets — literal
paths, never patterns.

How git's ideas map:
  * the working copy is a commit of its own (`@`); "HEAD" is its parent `@-`, and the uncommitted
    edits are `@`'s changes;
  * a branch is a bookmark: the checkout follows the nearest bookmark at or below `@-`; configsys
    moves it forward over each commit it makes, and the remote's tip is `<bookmark>@origin`;
  * a combine is a MERGE commit (`jj new <head> <remote>`), never a rebase (jj would record a
    rebase's conflicts in every replayed commit, and a conflicted commit can't be pushed); the
    conflicted files are settled in it, then your working-copy commit is put back on top. The
    operation log (`jj op restore`) is the undo for anything that goes wrong;
  * dropping a commit that was never pushed is `jj abandon` (the operation log still has it).
Signatures aren't checked (`primary-verify: signed` refuses a jj primary — fail closed).
'''

import os
import re
import shlex

from .base import (BRANCHES, HISTORY, LOCAL_COMMITS, REVIEW_DIFF, UNDO_AFTER_PUSH, Combine, Vcs,
                   VcsSync, err, exe, run)


def q(text):
    '''`text` as a jj string literal (revsets, filesets, templates).'''
    return '"' + str(text).replace('\\', '\\\\').replace('"', '\\"') + '"'


def fileset(path):
    return f'root:{q(path)}'


def _env(interactive=True):
    from .git import _locating_vars, _scrub
    env = _scrub(os.environ, _locating_vars())
    env.pop('JJ_EDITOR', None)
    if not interactive:
        env.update(GIT_TERMINAL_PROMPT='0', GCM_INTERACTIVE='never')
        ssh = os.environ.get('GIT_SSH_COMMAND') or 'ssh'
        env['GIT_SSH_COMMAND'] = ssh if 'BatchMode' in ssh else f'{ssh} -o BatchMode=yes'
    return env


_IDS_TEMPLATE = shlex.quote('commit_id ++ "\\n"')
_RESOLVE_LINE = re.compile(r'^(.*?)\s{2,}\S.*conflict.*$')


class Jj(Vcs):
    '''The repository half of Jujutsu.'''

    name = 'jj'
    label = 'Jujutsu'
    tool = 'jj'
    component = 'jujutsu'
    markers = ('.jj',)
    capabilities = frozenset({LOCAL_COMMITS, BRANCHES, HISTORY, REVIEW_DIFF, UNDO_AFTER_PUSH})

    def jj(self, *args, env=None):
        return run([exe('jj'), '--repository', str(self.root), '--no-pager', '--color', 'never', *args],
                   cwd=str(self.root), env=env or _env())

    def text(self, *args):
        r = self.jj(*args)
        return r.stdout.strip() if r.ok else ''

    def _log(self, revset, template):
        r = self.jj('log', '--no-graph', '-r', revset, '-T', template)
        return r.stdout if r.ok else ''

    def _count(self, revset):
        return len(self._log(revset, '"x"'))

    def _ids(self, revset):
        return self._log(revset, 'commit_id ++ "\\n"').split()

    def _lines(self, revset):
        out = self._log(revset, 'commit_id.short(12) ++ " " ++ description.first_line() ++ "\\n"')
        return [ln for ln in out.splitlines() if ln.strip()]

    def _change(self, revset):
        return self.text('log', '--no-graph', '-r', revset, '-T', 'change_id')

    def _op(self):
        return self.text('op', 'log', '--no-graph', '--limit', '1', '-T', 'id')

    # -- reading the checkout ----------------------------------------------------

    def branch(self):
        names = self._log('heads(::@- & bookmarks())', 'local_bookmarks.map(|b| b.name()).join(" ")').split()
        return names[0] if names else ''

    def head(self):
        ids = self._ids('@-')
        return ids[0] if ids and set(ids[0]) != {'0'} else ''

    def has_ref(self, ref):
        return self._count(f'present({ref})') > 0

    def ahead_behind(self, upstream):
        return (self._count(f'::@- ~ ::{upstream}'), self._count(f'::{upstream} ~ ::@-'))

    def dirty(self):
        r = self.jj('diff', '-r', '@', '--name-only')
        return {ln for ln in r.stdout.splitlines() if ln} if r.ok else None

    def in_progress(self):
        return 'conflict' if self._count('conflicts() & ::@') else None

    def ignored(self):
        return set()                                   # jj never lists the files it ignores

    def _diff_names(self, frm, to):
        r = self.jj('diff', '--from', frm, '--to', to, '--name-only')
        return [ln for ln in r.stdout.splitlines() if ln] if r.ok else []

    def incoming(self, upstream):
        return set(self._diff_names(f'heads(::@- & ::{upstream})', upstream))

    def push_url(self):
        for ln in self.text('git', 'remote', 'list').splitlines():
            name, _sp, url = ln.partition(' ')
            if name == 'origin':
                return url.strip()
        return ''

    def unshared_work(self):
        lost = []
        if not self.push_url():
            n = self._count('::@- ~ root()')
            if n:
                lost.append(f'no remote: its {n} commit(s) exist only here')
        else:
            n = self._count('(::@- | bookmarks()) ~ ::(remote_bookmarks() | tags()) ~ root()')
            if n:
                lost.append(f'{n} commit(s) not on any remote (not pushed yet)')
        return lost

    def fetch(self, url, interactive):
        return self.jj('git', 'fetch', '--remote', 'origin', '--quiet', env=_env(interactive))

    # -- committing ------------------------------------------------------------

    def has_identity(self):
        return bool(self.text('config', 'get', 'user.name') and self.text('config', 'get', 'user.email'))

    def commit_paths(self, paths, subject, body, *, hooks=True, ident=()):
        if not paths:
            return True, ''
        branch = self.branch()
        committed = self.jj('commit', '--quiet', '-m', f'{subject}\n\n{body}', '--',
                            *(fileset(p) for p in paths))
        if not committed.ok:
            return False, err(committed, 200)
        if branch:
            moved = self.jj('bookmark', 'set', branch, '-r', '@-', '--quiet')
            if not moved.ok:
                return False, err(moved, 200)
        return True, ''

    # -- the primary's flows -----------------------------------------------------

    def tracking(self, branch):
        return f'{q(branch)}@origin'

    def remote_default_branch(self):
        names = self._log('present(trunk())', 'remote_bookmarks.map(|b| b.name()).join(" ")').split()
        return names[0] if names else ''

    def count_head(self):
        return self._count('::@- ~ root()')

    def local_ids(self, upstream):
        return set(self._ids(f'::@- ~ ::{upstream}' if upstream else '::@- ~ root()'))

    def log_entries(self, n):
        tmpl = ('commit_id ++ "\\0" ++ commit_id.short(12) ++ "\\0" ++ author.timestamp().format("%Y-%m-%d")'
                ' ++ "\\0" ++ parents.map(|c| c.commit_id()).join(" ") ++ "\\0" ++ description ++ "\\0"'
                ' ++ self.diff().files().map(|e| e.path()).join("\\0") ++ "\\0\\x01\\0"')
        r = self.jj('log', '--no-graph', '-r', '::@- ~ root()', '--limit', str(int(n)), '-T', tmpl)
        out = []
        for rec in (r.out.split(b'\0\1\0') if r.ok else []):
            parts = rec.split(b'\0')
            if len(parts) < 6:
                continue
            cid, short, date, parents, desc = (p.decode('utf-8', 'surrogateescape') for p in parts[:5])
            subject, _nl, body = desc.rstrip('\n').partition('\n')
            parents = tuple(p for p in parents.split() if set(p) != {'0'})
            files = () if len(parents) > 1 else tuple(os.fsdecode(f) for f in parts[5:] if f)
            out.append((cid.strip(), short, date, parents, subject, body.lstrip('\n'), files))
        return out

    def log_lines(self, base, tip=None):
        tip = tip or '@-'
        return self._lines(f'::{tip} ~ ::{base} ~ root()' if base else f'::{tip} ~ root()')

    def local_only_lines(self):
        return self._lines('::@- ~ ::(remote_bookmarks() | tags()) ~ root()')

    def outgoing_files(self, upstream):
        if upstream:
            return sorted(self._diff_names(f'heads(::@- & ::{upstream})', '@-'))
        r = self.jj('file', 'list', '-r', '@-')
        return sorted(ln for ln in r.stdout.splitlines() if ln) if r.ok else []

    def added_files(self, rev):
        r = self.jj('diff', '-r', rev, '--summary')
        return [ln[2:] for ln in r.stdout.splitlines() if ln.startswith('A ')] if r.ok else []

    def show(self, rev, path):
        if rev is None:
            return None
        r = self.jj('file', 'show', '-r', rev, '--', f'root-file:{q(path)}')
        return r.out if r.ok else None

    def resolve(self, rev):
        ids = self._ids(f'present({rev})') if rev else []
        return ids[0] if len(ids) == 1 else None

    def merge_base(self, a, b):
        ids = self._ids(f'heads(::{a} & ::{b})')
        return ids[0] if ids and set(ids[0]) != {'0'} else None

    def count_between(self, base, tip):
        return self._count(f'::{tip} ~ ::{base}')

    def diff(self, a, b=None):
        r = self.jj('diff', '--git', '--from', a or 'root()', '--to', b or '@')
        return r.out if r.ok else None

    def untracked(self):
        return []                                      # jj tracks new files itself (they're in `@`)

    def switch_branch(self, target):
        track = self.jj('bookmark', 'track', f'{target}@origin', '--quiet')
        moved = self.jj('new', target, '--quiet') if track.ok else track
        return moved.ok, err(moved)

    def detach(self, rev):
        self.jj('new', rev, '--quiet')

    def push(self, branch, interactive):
        return self.jj('git', 'push', '--remote', 'origin', '--bookmark', branch, '--quiet',
                       env=_env(interactive))

    def set_upstream(self, branch):
        self.jj('bookmark', 'track', f'{branch}@origin', '--quiet')

    def reset_keep(self, rev):
        op = getattr(self, '_before_combine', None)
        if op:                                         # put back the whole state before the combine
            self._before_combine = None
            return self.jj('op', 'restore', op, '--quiet')
        branch = self.branch()
        if branch:
            self.jj('bookmark', 'set', branch, '-r', rev, '--allow-backwards', '--quiet')
        return self.jj('rebase', '-r', '@', '-d', rev, '--quiet')

    def drop_head(self):
        branch = self.branch()
        if branch:
            moved = self.jj('bookmark', 'set', branch, '-r', '@--', '--allow-backwards', '--quiet')
            if not moved.ok:
                return moved
        return self.jj('abandon', '@-', '--quiet')

    def revert(self, rev, subject, body):
        return self.revert_by_merge(rev, f'{rev}-', self._diff_names(f'{rev}-', rev), subject, body)

    def discard(self, paths):
        self.jj('restore', '--quiet', '--', *(fileset(p) for p in paths))

    def combine(self, upstream):
        self._before_combine = self._op()
        return JjCombine(self, upstream)

    # -- the words for doing it by hand --------------------------------------------------

    def abort_hint(self, busy):
        return f'`jj -R {self.root} undo`'

    def identity_how(self):
        return ('`jj config set --user user.name "Your Name"` and '
                '`jj config set --user user.email you@example.com`')

    def recover_hint(self):
        return f'`jj -R {self.root} op log` still has it (`jj undo` brings it back)'

    def reset_hint(self, rev):
        return f'`jj -R {self.root} op log`, then `jj op restore` the operation before it'

    def finish_by_hand(self, branch):
        return (f'`cd {self.root} && jj git fetch && jj new {branch} {branch}@origin`, settle the '
                f'conflicted files (`jj resolve`), move the bookmark (`jj bookmark set {branch} -r @`), '
                f'then `jj git push`')


class JjCombine(Combine):
    '''A combine in Jujutsu: a merge commit of the checkout's head and the remote's tip
    (`jj new <head> <upstream>`), whose conflicted files are settled in the working copy; `finish`
    describes it, moves the bookmark to it and puts your working-copy commit back on top. The
    operation log restores everything on the way out.'''

    def __init__(self, repo, upstream):
        super().__init__(repo, upstream)
        self.op = repo._before_combine
        self.head = repo.head()
        self.branch = repo.branch()
        self.wc = repo._change('@')                    # the working-copy change with your edits
        self.merge = None                              # change ids: they follow every rewrite

    def replay(self):
        repo = self.repo
        made = repo.jj('new', self.head, self.upstream, '--quiet')
        if not made.ok:
            return 'failed', [], err(made)
        self.merge = repo._change('@')
        r = repo.jj('resolve', '--list')
        conflicted = []
        for ln in (r.stdout.splitlines() if r.ok else []):
            m = _RESOLVE_LINE.match(ln)
            if m:
                conflicted.append(m.group(1))
        return 'conflicts', conflicted, ''

    def stage(self, n, path):
        rev = {1: f'heads(::{self.head} & ::{self.upstream})', 2: self.head, 3: self.upstream}[n]
        return self.repo.show(rev, path)

    def take(self, path, side):
        from . import merge3
        base, mine, theirs = (self.stage(n, path) for n in (1, 2, 3))
        keep = mine if side == 'ours' else theirs
        target = self.repo.root / path
        if keep is None:
            if target.exists() or target.is_symlink():
                target.unlink()
            return
        data = keep
        if base is not None and mine is not None and theirs is not None:
            rc, merged = merge3.merge(base, mine, theirs, prefer=side)
            if rc == 0:
                data = merged
        target.write_bytes(data)

    def write(self, path, data):
        (self.repo.root / path).write_bytes(data)

    def mark(self, path):
        pass                                           # jj takes the file as it is now

    def finish(self, message):
        repo = self.repo
        r = repo.jj('describe', '-m', message, '--quiet')
        if not r.ok:
            return r
        if self.branch:
            r = repo.jj('bookmark', 'set', self.branch, '-r', '@', '--quiet')
            if not r.ok:
                return r
        return repo.jj('new', '@', '--quiet')          # the merge is now the head (`@-`)

    def restore(self, head):
        if self.op:
            self.repo.jj('op', 'restore', self.op, '--quiet')
            self.merge = None

    def bring_back(self):
        '''After `finish`: your working-copy commit back on top of the merge (empty: a fresh one).'''
        repo = self.repo
        if not self.merge or not self.wc:
            return None
        self.merge, merge = None, self.merge
        wc = f'present({self.wc})'
        if not repo._count(f'{wc} & ~empty()'):        # nothing of yours (an empty one jj dropped)
            if repo._count(wc):
                repo.jj('abandon', self.wc, '--quiet')
            return None
        moved = repo.jj('rebase', '-r', self.wc, '-d', merge, '--quiet')
        if moved.ok and not repo._count(f'{self.wc} & conflicts()'):
            repo.jj('edit', self.wc, '--quiet')
            return None
        if moved.ok:
            repo.jj('new', merge, '--quiet')           # it conflicts: leave it as a commit of its own
        return f'in a jj commit of its own ({self.wc[:12]}) — `jj -R {repo.root} edit {self.wc[:12]}`'


class JjSync(VcsSync):
    '''The sync half of Jujutsu: clone (colocated) / fetch / move to a ref through the runner.'''

    vcs_class = Jj
    build_refusal = ('a Jujutsu upstream is a git repository, and jj keeps no build tree pristine — '
                     'build it with `vcs: git`')

    @property
    def dq(self):
        return shlex.quote(str(self.root))

    @staticmethod
    def noninteractive_env():
        return _env(interactive=False)

    def _jj(self, args, **kw):
        return self.runner.run(f'{shlex.quote(exe("jj"))} --repository {self.dq} --no-pager --color never {args}',
                               env=kw.pop('env', None) or self.noninteractive_env(), **kw)

    def _ids(self, revset):
        r = self._jj(f'log --no-graph -r {shlex.quote(revset)} -T {_IDS_TEMPLATE}', capture=True)
        if r is None or getattr(r, 'pretended', False) or not r.ok:
            return []
        return (r.stdout or '').split()

    def clone(self, url, env=None):
        return self.runner.run(f'{shlex.quote(exe("jj"))} git clone --colocate --quiet -- {shlex.quote(url)} {self.dq}',
                               capture=False, env=env or self.noninteractive_env())

    def update(self, env=None):
        return self._jj('git fetch --quiet', capture=False, env=env)

    def push_url(self):
        return ''

    def set_push_url(self, url):
        return None

    def set_origin_hint(self, url):
        return f'jj -R {self.root} git remote set-url origin {url}'

    def set_origin(self, url):
        return self._jj(f'git remote set-url origin {shlex.quote(url)}', capture=True)

    def default_branch(self):
        r = self._jj('log --no-graph -r "present(trunk())" -T '
                     + shlex.quote('remote_bookmarks.map(|b| b.name()).join(" ")'), capture=True)
        names = (r.stdout or '').split() if r is not None and r.ok else []
        return names[0] if names else None

    def _is_branch(self, ref):
        return bool(ref) and bool(self._ids(f'present({q(ref)}@origin)'))

    def follows_branch(self, ref):
        return not ref or self._is_branch(ref)

    def sync_target(self, ref, follow_default):
        if not ref:
            return 'trunk()'
        return f'{q(ref)}@origin' if self._is_branch(ref) else ref

    def unsigned_commits(self, since, target):
        nodes = self._ids(f'::{target} ~ ::{since}' if since else target)
        return [f'{n[:12]} (Jujutsu commits carry no signature configsys can check)' for n in nodes]

    def checkout(self, ref, *, follow_default=False):
        '''Move the working copy onto `ref` as fetched: a branch -> its bookmark tracked and the working
        copy on top of it, a tag / commit -> on top of exactly it, no ref -> the remote's default
        branch. Never over your work: uncommitted edits -> 'kept'; commits made here the target lacks
        -> 'ahead' / 'diverged'.'''
        if getattr(self.runner, 'pretend', False):
            self._jj(f'new {shlex.quote(self.sync_target(ref, follow_default))}', capture=True)
            return 'ok'
        if not ref and follow_default:
            ref = self.default_branch()
        branch = ref if self._is_branch(ref) else None
        if branch:
            self._jj(f'bookmark track {shlex.quote(branch + "@origin")} --quiet', capture=True)
            target = q(branch)
        else:
            target = ref or 'trunk()'
        want = self._ids(f'present({target})')
        if len(want) != 1:
            return 'failed'
        here = self._ids('@-')
        if here and here[0] == want[0]:
            return 'ok'
        if branch and not self._ids(f'present({q(branch)}@origin) & ::{target}'):
            return 'diverged'                          # the local bookmark and the remote's moved apart
        if self._ids('@ & ~empty()'):
            return 'kept'                              # uncommitted edits: leave the working copy alone
        mine = self._ids(f'::@- ~ ::{target} ~ ::(remote_bookmarks() | tags())')
        if mine:
            return 'ahead' if not self._ids(f'::{target} ~ ::@-') else 'diverged'
        r = self._jj(f'new {shlex.quote(want[0])} --quiet', capture=True)
        return 'ok' if r is None or r.ok else 'failed'

    def remote_tags(self, url, env=None):
        if not (self.root / '.jj').is_dir():
            return None
        f = self._jj('git fetch --quiet', capture=True, env=env)
        if f is None or not f.ok or getattr(f, 'pretended', False):
            return None
        r = self._jj('tag list -T ' + shlex.quote('name ++ "\\n"'), capture=True, env=env)
        return [t for t in (r.stdout or '').splitlines() if t] if r is not None and r.ok else None

    def remote_branches(self, url, env=None):
        r = self._jj('bookmark list --all-remotes -T ' + shlex.quote('if(remote, name ++ "\\n")'),
                     capture=True, env=env)
        return set((r.stdout or '').splitlines()) - {''} if r is not None and r.ok else None

    def fetch_rev(self, url, ref, env=None, *, cache=False):
        f = self._jj('git fetch --quiet', capture=True, env=env)
        if f is None or not f.ok:
            return None
        found = self._ids(f'present({q(ref)}@origin)') or self._ids(f'present({ref})')
        return found[0] if len(found) == 1 else None

    def init_commit(self, message):
        self.runner.run(f'{shlex.quote(exe("jj"))} git init --colocate {self.dq}', capture=False, env=self.noninteractive_env())
        r = self._jj(f'commit --quiet -m {shlex.quote(message)}', capture=False)
        self._jj('bookmark create main -r @- --quiet', capture=False)
        return r


Jj.sync_class = JjSync

