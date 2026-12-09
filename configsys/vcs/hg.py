'''hg.py — the Mercurial backend: `Hg` (the repository half) and `HgSync` (the sync half).

`Hg` runs `hg` directly (argv lists, never a shell) in the checkout at `root`, with `HGPLAIN=1` (no
aliases, defaults, colour, pager or localized messages — output a program can read) and without
`HGMERGE` (it would override the merge tool configsys sets per command). File names never reach hg
as patterns: a list goes in a `listfile0:` file, each entry a literal `path:` (hg reads a bare name
as a glob).

How git's ideas map:
  * a branch is hg's named branch (a checkout is always on one — a tag-pinned primary still commits
    locally: hg keeps the new head, nothing is lost, and a push refuses to make a second remote
    head);
  * "the remote's tip of a branch as of the last fetch" is its newest PUBLIC changeset: what came
    from (or went to) a publishing remote is public, what was committed here and not pushed is draft;
  * a combine is a MERGE (never a rebase — hg's rebase strips the originals, so "don't push" could
    not put them back), with `humerge` as the merge tool for `*.hu` (merge-patterns, for that one
    command) and hg's own `:merge` for the rest; your uncommitted edits sit in a named shelve
    meanwhile;
  * dropping a commit that was never pushed is `hg update` to its parent (your edits come along) then
    `hg debugstrip` of it, which keeps a backup bundle under `.hg/strip-backup/`.
Mercurial has no signatures configsys can check (`primary-verify: signed` refuses it — fail closed).

`HgSync` clones / pulls / updates through the runner (--pretend echoes it), never prompting.
'''

import json
import os
import shlex
import tempfile
from pathlib import Path

from .base import (BRANCHES, HISTORY, LOCAL_COMMITS, MERGE_TOOL, REVIEW_DIFF, UNDO_AFTER_PUSH, Combine,
                   Result, Vcs, VcsSync, err, exe, is_bytecode, run)

NULL = '0' * 40
_SHELVE = 'configsys-push'                             # the shelve a combine keeps your edits in


def q(text):
    '''`text` as a revset string literal (never a revset of its own).'''
    return '"' + str(text).replace('\\', '\\\\').replace('"', '\\"') + '"'


def _batch_ssh(ssh):
    return ssh if 'BatchMode' in ssh else f'{ssh} -o BatchMode=yes'


class Hg(Vcs):
    '''The repository half of Mercurial.'''

    name = 'hg'
    label = 'Mercurial'
    tool = 'hg'
    component = 'mercurial'
    markers = ('.hg',)
    capabilities = frozenset({LOCAL_COMMITS, BRANCHES, MERGE_TOOL, HISTORY, REVIEW_DIFF, UNDO_AFTER_PUSH})

    def env(self):
        env = {k: v for k, v in os.environ.items() if k not in ('HGMERGE', 'HGPLAINEXCEPT')}
        env['HGPLAIN'] = '1'
        return env

    def hg(self, *args, paths=None, env=None, config=()):
        '''Run `hg <args>` in the checkout. `paths` go as literal `path:` entries in a `listfile0:`
        file, never on the command line; an EMPTY `paths` runs nothing (no pattern = every file).'''
        if paths is not None and not paths:
            return Result(0, b'', b'')
        argv = [exe('hg'), '--repository', str(self.root), '--cwd', str(self.root)]
        for c in config:
            argv += ['--config', c]
        listfile = None
        try:
            if paths is not None:
                fd, listfile = tempfile.mkstemp(prefix='configsys-hg-')
                with os.fdopen(fd, 'wb') as f:
                    f.write(b'\0'.join(b'path:' + os.fsencode(p) for p in paths))
                args = (*args, '--', f'listfile0:{listfile}')
            return run(argv + list(args), env=env or self.env())
        finally:
            if listfile:
                os.unlink(listfile)

    def text(self, *args):
        r = self.hg(*args)
        return r.stdout.strip() if r.ok else ''

    def _count(self, revset):
        r = self.hg('log', '-r', revset, '-T', 'x')
        return len(r.out) if r.ok else 0

    def _names(self, *args):
        r = self.hg(*args, '--print0', '--no-status')
        return [os.fsdecode(p) for p in r.out.split(b'\0') if p] if r.ok else []

    def network_config(self, interactive):
        '''`--config` entries for a pull / push: never a prompt, ssh in BatchMode appended to YOUR
        `ui.ssh` (so a key or proxy you configured keeps working).'''
        if interactive:
            return ()
        ssh = self.text('config', 'ui.ssh') or 'ssh'
        return ('ui.interactive=false', f'ui.ssh={_batch_ssh(ssh)}')

    # -- reading the checkout ----------------------------------------------------

    def branch(self):
        return self.text('branch')

    def head(self):
        node = self.text('log', '-r', '.', '-T', '{node}')
        return '' if not node or node == NULL else node

    def has_ref(self, ref):
        return self._count(ref) > 0

    def ahead_behind(self, upstream):
        return self._count(f'only(., {upstream})'), self._count(f'only({upstream}, .)')

    def dirty(self):
        '''Modified, added, removed, missing and unknown paths (never ignored ones, nor untracked
        Python bytecode), or None.'''
        r = self.hg('status', '-mardu', '--print0')
        if not r.ok:
            return None
        out = set()
        for entry in r.out.split(b'\0'):
            if len(entry) < 3:
                continue
            if entry[:2] == b'? ' and is_bytecode(entry[2:]):
                continue
            out.add(os.fsdecode(entry[2:]))
        return out

    def in_progress(self):
        '''An unfinished merge / rebase / graft / unshelve / histedit, else None.'''
        dot = self.root / '.hg'
        for marker, what in (('rebasestate', 'rebase'), ('graftstate', 'graft'),
                             ('shelvedstate', 'unshelve'), ('histedit-state', 'histedit')):
            if (dot / marker).exists():
                return what
        if (dot / 'merge' / 'state2').exists() or (dot / 'merge' / 'state').exists() \
                or self._count('p2()'):
            return 'merge'
        return None

    def ignored(self):
        return set(self._names('status', '-i'))

    def incoming(self, upstream):
        return set(self._names('status', '--rev', f'ancestor(., {upstream})', '--rev', upstream))

    def push_url(self):
        return self.text('paths', 'default-push') or self.text('paths', 'default')

    def unshared_work(self):
        lost = []
        if not self.text('paths', 'default'):
            n = self._count('all()')
            if n:
                lost.append(f'no remote: its {n} commit(s) exist only here')
        else:
            n = self._count('not public()')
            if n:
                lost.append(f'{n} commit(s) not on any remote (not pushed yet)')
        shelves = [s for s in self.text('shelve', '--list', '--quiet').splitlines() if s]
        if shelves:
            lost.append(f'{len(shelves)} shelve(s)')
        return lost

    def fetch(self, url, interactive):
        '''Pull every changeset of `url` (the working files untouched).'''
        return self.hg('pull', '--quiet', url, config=self.network_config(interactive))

    # -- committing ------------------------------------------------------------

    def has_identity(self):
        '''An explicit author: `ui.username`, or HGUSER / EMAIL — hg would otherwise invent
        `<login>@<host>`, which configsys never lets it.'''
        return bool(os.environ.get('HGUSER') or os.environ.get('EMAIL') or self.text('config', 'ui.username'))

    def commit_paths(self, paths, subject, body, *, hooks=True, ident=()):
        add = self.hg('addremove', '--quiet', paths=paths)
        if not add.ok:
            return False, err(add, 200)
        committed = self.hg('commit', '--quiet', '-m', f'{subject}\n\n{body}', paths=paths)
        return committed.ok, err(committed, 200)

    # -- the primary's flows -----------------------------------------------------

    def tracking(self, branch):
        return f'max(public() and branch({q("literal:" + branch)}))'

    def remote_default_branch(self):
        return 'default'

    def count_head(self):
        return self._count('::.')

    def local_ids(self, upstream):
        r = self.hg('log', '-r', f'only(., {upstream})' if upstream else '::.', '-T', '{node}\n')
        return set(r.stdout.split()) if r.ok else set()

    def log_entries(self, n):
        tmpl = ('{node}\\0{node|short}\\0{date|shortdate}\\0{p1node} {p2node}\\0{desc}\\0'
                '{join(files, "\\0")}\\0\\1\\0')
        r = self.hg('log', '-r', 'reverse(::.)', '-l', str(int(n)), '-T', tmpl)
        out = []
        for rec in (r.out.split(b'\0\1\0') if r.ok else []):
            parts = rec.split(b'\0')
            if len(parts) < 6:
                continue
            node, short, date, parents, desc = (p.decode('utf-8', 'surrogateescape') for p in parts[:5])
            subject, _nl, body = desc.partition('\n')
            parents = tuple(p for p in parents.split() if p != NULL)
            files = () if len(parents) > 1 else tuple(os.fsdecode(f) for f in parts[5:] if f)
            out.append((node, short, date, parents, subject, body.lstrip('\n'), files))
        return out

    def log_lines(self, base, tip=None):
        tip = tip or '.'
        span = f'only({tip}, {base})' if base else f'::{tip}'
        r = self.hg('log', '-r', f'reverse({span})', '-T', '{node|short} {desc|firstline}\n')
        return [ln for ln in r.out.decode('utf-8', 'replace').splitlines() if ln.strip()] if r.ok else []

    def local_only_lines(self):
        return self.log_lines(None, None) if not self.text('paths', 'default') else [
            ln for ln in self._lines('reverse(::. and not public())')]

    def _lines(self, revset):
        r = self.hg('log', '-r', revset, '-T', '{node|short} {desc|firstline}\n')
        return [ln for ln in r.out.decode('utf-8', 'replace').splitlines() if ln.strip()] if r.ok else []

    def outgoing_files(self, upstream):
        if upstream:
            return sorted(self._names('status', '--rev', f'ancestor(., {upstream})', '--rev', '.'))
        return sorted(self._names('files', '-r', '.'))

    def added_files(self, rev):
        return self._names('status', '--change', rev, '-a')

    def show(self, rev, path):
        if rev is None:
            return None
        r = self.hg('cat', '-r', rev, paths=[path])
        return r.out if r.ok else None

    def resolve(self, rev):
        node = self.text('log', '-r', f'last({rev})', '-T', '{node}') if rev else ''
        return node if node and node != NULL else None

    def merge_base(self, a, b):
        node = self.text('log', '-r', f'ancestor({a}, {b})', '-T', '{node}')
        return node if node and node != NULL else None

    def count_between(self, base, tip):
        return self._count(f'only({tip}, {base})')

    def diff(self, a, b=None):
        args = ['diff', '--git', '-r', a if a else 'null']
        if b:
            args += ['-r', b]
        r = self.hg(*args)
        return r.out if r.ok else None

    def untracked(self):
        r = self.hg('status', '-u', '--print0', '--no-status')
        return [os.fsdecode(p) for p in (r.out.split(b'\0') if r.ok else []) if p and not is_bytecode(p)]

    def switch_branch(self, target):
        r = self.hg('update', '--check', '-r', f'max(branch({q("literal:" + target)}))')
        return r.ok, err(r)

    def detach(self, rev):
        self.hg('update', '--check', '-r', rev)

    def push(self, branch, interactive):
        return self.hg('push', '--quiet', '-r', '.', '--new-branch', config=self.network_config(interactive))

    def _strip(self, revset):
        return self.hg('debugstrip', '--quiet', '-r', revset)

    def reset_keep(self, rev):
        top = self.head()
        if not top or top == rev:
            return Result(0, b'', b'')
        moved = self.hg('update', '--check', '-r', rev)
        if not moved.ok:
            return moved
        return self._strip(f'only({top}, {rev})')

    def drop_head(self):
        top = self.head()
        moved = self.hg('update', '--check', '-r', 'p1(.)')
        if not moved.ok:
            return moved
        return self._strip(top)

    def revert(self, rev, subject, body):
        return self.revert_by_merge(rev, f'p1({rev})', self._names('status', '--change', rev), subject, body)

    def discard(self, paths):
        self.hg('revert', '--no-backup', '--quiet', paths=paths)

    def _unresolved(self):
        r = self.hg('resolve', '--list', '-Tjson')
        try:
            return sorted(e['path'] for e in json.loads(r.stdout or '[]') if e.get('mergestatus') == 'U')
        except (ValueError, TypeError, KeyError):
            return []

    def combine(self, upstream):
        return HgCombine(self, upstream)

    def scratch(self):
        tmp = self.root / '.hg' / 'configsys-merge'
        tmp.mkdir(exist_ok=True)
        return tmp

    # -- the words for doing it by hand --------------------------------------------------

    def abort_hint(self, busy):
        return f'`hg -R {self.root} {busy} --abort`'

    def identity_how(self):
        return '`hg config --edit` and set `username = Your Name <you@example.com>` under `[ui]`'

    def recover_hint(self):
        return f'a backup bundle of it is in `{self.root}/.hg/strip-backup/` (`hg unbundle` brings it back)'

    def reset_hint(self, rev):
        return f'`hg -R {self.root} update -r {rev[:12]}`'

    def finish_by_hand(self, branch):
        return (f'`cd {self.root} && hg pull && hg merge`, settle the files hg names (`hg resolve`), '
                f'`hg commit`, then `hg push`')


class HgCombine(Combine):
    '''A combine in Mercurial: your edits in the `configsys-push` shelve; `hg merge` of the remote's
    head with `humerge` as `*.hu`'s merge tool and hg's `:merge` for everything else (a conflict is
    left unresolved, never settled by a prompt's default); the merge committed by `finish`.'''

    def __init__(self, repo, upstream):
        super().__init__(repo, upstream)
        self.tmp = repo.scratch()
        self.notes = self.tmp / 'notes'
        self.notes.write_text('', encoding='utf-8')
        self.shelved = False

    def _merge_config(self):
        from .git import humerge_command
        tool = humerge_command(self.notes, '$base $local $other')
        exe, _sp, args = tool.partition(' ')
        return (f'merge-tools.configsys.executable={exe}', f'merge-tools.configsys.args={args}',
                'merge-tools.configsys.premerge=False', 'merge-tools.configsys.binary=False',
                'merge-patterns.**.hu=configsys', 'ui.merge=:merge', 'ui.interactive=false',
                f'ui.origbackuppath={self.tmp / "orig"}')

    def set_aside(self):
        repo = self.repo
        if not repo.dirty():
            return True
        r = repo.hg('shelve', '--unknown', '--quiet', '--name', _SHELVE)
        self.shelved = r.ok
        return r.ok

    def replay(self):
        r = self.repo.hg('merge', '--quiet', '-r', self.upstream, config=self._merge_config())
        conflicted = self.repo._unresolved()
        if r.ok:
            return 'conflicts', [], ''                 # merged cleanly: finish commits it
        if not conflicted:
            return 'failed', [], err(r)
        return 'conflicts', conflicted, ''

    def stage(self, n, path):
        rev = {1: 'ancestor(p1(), p2())', 2: 'p1()', 3: 'p2()'}[n]
        return self.repo.show(rev, path)

    def take(self, path, side):
        from . import merge3
        base, mine, theirs = (self.stage(n, path) for n in (1, 2, 3))
        keep = mine if side == 'ours' else theirs
        target = self.repo.root / path
        if keep is None:
            if target.exists() or target.is_symlink():
                target.unlink()
            self.repo.hg('remove', '--after', '--quiet', paths=[path])
        else:
            data = keep
            if base is not None and mine is not None and theirs is not None:
                rc, merged = merge3.merge(base, mine, theirs, prefer=side)
                if rc == 0:
                    data = merged
            target.write_bytes(data)
            self.repo.hg('add', '--quiet', paths=[path])
        self.repo.hg('resolve', '--mark', '--quiet', paths=[path])

    def write(self, path, data):
        (self.repo.root / path).write_bytes(data)
        self.repo.hg('resolve', '--mark', '--quiet', paths=[path])

    def mark(self, path):
        target = self.repo.root / path
        if not (target.exists() or target.is_symlink()):
            self.repo.hg('remove', '--after', '--quiet', paths=[path])
        self.repo.hg('resolve', '--mark', '--quiet', paths=[path])

    def finish(self, message):
        return self.repo.hg('commit', '--quiet', '-m', message)

    def restore(self, head):
        repo = self.repo
        if repo.in_progress() == 'merge':
            repo.hg('merge', '--abort', '--quiet')
        if repo.head() != head:
            top = repo.head()
            repo.hg('update', '--clean', '--quiet', '-r', head)
            if top and repo._count(f'{top} and not public() and descendants({head}) and not {head}'):
                repo._strip(top)                       # a merge committed here: take it back
        elif repo.dirty():
            repo.hg('update', '--clean', '--quiet', '-r', head)

    def bring_back(self):
        if not self.shelved:
            return None
        self.shelved = False
        r = self.repo.hg('unshelve', '--quiet', '--name', _SHELVE, '--tool', ':fail',
                         config=('ui.interactive=false',))
        if r.ok:
            return None
        if self.repo.in_progress() == 'unshelve':
            self.repo.hg('unshelve', '--abort', '--quiet')
        self.repo.hg('update', '--clean', '--quiet', '-r', '.')
        return f'in hg\'s shelf — `hg -R {self.repo.root} unshelve --name {_SHELVE}`'

    def cleanup(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)


class HgSync(VcsSync):
    '''The sync half of Mercurial: clone / pull / update through the runner, never prompting.'''

    vcs_class = Hg

    @property
    def dq(self):
        return shlex.quote(str(self.root))

    @staticmethod
    def noninteractive_env():
        env = {k: v for k, v in os.environ.items() if k not in ('HGMERGE', 'HGPLAINEXCEPT')}
        env['HGPLAIN'] = '1'
        return env

    _BATCH = "--noninteractive --config 'ui.ssh=ssh -o BatchMode=yes'"

    def _hg(self, args, **kw):
        return self.runner.run(f'{shlex.quote(exe("hg"))} --repository {self.dq} --cwd {self.dq} {args}',
                               env=kw.pop('env', None) or self.noninteractive_env(), **kw)

    def _log(self, revset):
        r = self._hg(f'log -r {shlex.quote(revset)} -T "{{node}}\\n"', capture=True)
        if r is None or getattr(r, 'pretended', False) or not r.ok:
            return []
        return [ln for ln in (r.stdout or '').split() if ln and ln != NULL]

    # -- upstream builds -------------------------------------------------------------------------

    builds = go_builds = True

    @staticmethod
    def _sh_hg():
        return f'HGPLAIN=1 {shlex.quote(exe("hg"))}'

    @staticmethod
    def sh_is_tree(src):
        return f'[ -d {shlex.quote(str(src))}/.hg ]'

    @staticmethod
    def sh_tree_clean(src, keep):
        src = shlex.quote(str(src))
        return (f'{{ [ ! -d {src}/.hg ] || [ -z "$({HgSync._sh_hg()} --cwd {src} status '
                f'-X {shlex.quote("glob:" + keep)})" ]; }}')

    @staticmethod
    def sh_build_acquire(src, url, ref, *, claim, cloned, adopted, keep, guard_msg, force):
        '''(VcsSync.sh_build_acquire.) A tree configsys made pulls from `url` itself (a changed
        `repo:` needs no re-pointing) and is updated with `--clean` to `ref` — a branch name goes to
        that branch's newest head, `default` for HEAD — then purged (`--all`: ignored files too);
        an adopted tree pulls from its own default path and updates with `--check` (refusing,
        rather than merging into, your uncommitted edits).'''
        src = shlex.quote(str(src))
        hg = f'{HgSync._sh_hg()} --cwd {src}'
        urlq, keepx = shlex.quote(url), shlex.quote('glob:' + keep)
        rev = 'default' if ref == 'HEAD' else ref
        dirty = f'[ -z "$({hg} status -X {keepx})" ]'
        guard = '' if force else f'{{ {dirty} || {{ {guard_msg}; exit 4; }}; }} && '
        pristine = (f'{hg} update --clean --quiet -r {shlex.quote(rev)} && '
                    f'{hg} --config extensions.purge= purge --all -X {keepx}')
        adopted_co = (f'{hg} update --check --quiet' if ref == 'HEAD'
                      else f'{hg} update --check --quiet -r {shlex.quote(ref)}')
        return (f'{claim}{{ [ -d {src}/.hg ] || {{ {HgSync._sh_hg()} clone --quiet --noupdate '
                f'{HgSync._BATCH} -- {urlq} {src} && touch {cloned}; }}; }} && '
                f'if [ -e {adopted} ]; then {hg} pull --quiet {HgSync._BATCH} && {adopted_co}; '
                f'else {hg} pull --quiet {HgSync._BATCH} -- {urlq} && {guard}{pristine}; fi')

    @staticmethod
    def sh_temp_checkout(url, dest, ref):
        return (f'{HgSync._sh_hg()} clone --quiet {HgSync._BATCH} -u {shlex.quote(ref)} '
                f'-- {shlex.quote(url)} {dest}')

    def clone(self, url, env=None):
        return self.runner.run(f'{shlex.quote(exe("hg"))} clone --quiet --noupdate {self._BATCH} -- {shlex.quote(url)} {self.dq}',
                               capture=False, env=env or self.noninteractive_env())

    def update(self, env=None):
        return self._hg(f'pull --quiet {self._BATCH}', capture=False, env=env)

    def push_url(self):
        r = self._hg('paths default-push', capture=True)
        return (r.stdout or '').strip() if r is not None and r.ok else ''

    def set_push_url(self, url):
        return None                                    # hg pushes where it pulls (paths.default)

    def set_origin_hint(self, url):
        return f'set `default = {url}` under [paths] in {self.root}/.hg/hgrc'

    def set_origin(self, url):
        '''Point `paths.default` at `url` (the checkout's `.hg/hgrc`, as `hg clone` writes it).'''
        if getattr(self.runner, 'pretend', False):
            return self.runner.run(f'# set paths.default of {self.dq} to {shlex.quote(url)}', capture=True)
        hgrc = Path(self.root) / '.hg' / 'hgrc'
        try:
            lines = hgrc.read_text(encoding='utf-8').splitlines() if hgrc.exists() else []
        except OSError:
            return Result(1, b'', b'cannot read .hg/hgrc')
        out, in_paths, done = [], False, False
        for ln in lines:
            stripped = ln.strip()
            if stripped.startswith('['):
                if in_paths and not done:
                    out.append(f'default = {url}')
                    done = True
                in_paths = stripped == '[paths]'
            elif in_paths and stripped.split('=', 1)[0].strip() == 'default':
                if not done:
                    out.append(f'default = {url}')
                    done = True
                continue
            out.append(ln)
        if not done:
            if not in_paths:
                out.append('[paths]')
            out.append(f'default = {url}')
        hgrc.write_text('\n'.join(out) + '\n', encoding='utf-8')
        return Result(0, b'', b'')

    def default_branch(self):
        return 'default'

    def _is_branch(self, ref):
        r = self._hg('branches --closed -T "{branch}\\n"', capture=True)
        return r is not None and r.ok and ref in (r.stdout or '').splitlines()

    def follows_branch(self, ref):
        return not ref or self._is_branch(ref)

    def sync_target(self, ref, follow_default):
        if not ref:
            return 'max(branch(default))'
        if self._is_branch(ref):
            return f'max(branch({q("literal:" + ref)}))'
        return ref

    def unsigned_commits(self, since, target):
        '''Mercurial has no signatures configsys can check: every commit is unsigned (fail closed).'''
        nodes = self._log(f'only({target}, {since})' if since else target)
        return [f'{n[:12]} (Mercurial commits carry no signature configsys can check)' for n in nodes]

    def checkout(self, ref, *, follow_default=False):
        '''Update the working files to `ref` as pulled: a branch -> its newest head, a tag / changeset
        -> exactly it, no ref -> the default branch's head. Never forced: uncommitted edits in the way
        -> 'kept'; commits made here that the target doesn't hold -> 'ahead' (the target is behind
        them: nothing to do) or 'diverged' (both sides moved) — moving would hide them.'''
        target = self.sync_target(ref, follow_default)
        if getattr(self.runner, 'pretend', False):
            self._hg(f'update --check -r {shlex.quote(target)}', capture=True)
            return 'ok'
        want = self._log(f'last({target})')
        if not want:
            return 'failed'
        want = want[0]
        here = self._log('.')
        if here and here[0] == want:
            return 'ok'
        if here:
            mine = self._log(f'only(., {want}) and not public()')
            if mine:
                return 'ahead' if not self._log(f'only({want}, .)') else 'diverged'
        r = self._hg(f'update --check -r {want}', capture=True)
        if r is None or r.ok:
            return 'ok'
        said = f'{r.stdout or ""}{r.stderr or ""}'
        return 'kept' if 'uncommitted changes' in said else 'failed'

    def _pulled(self, url, env):
        '''hg can't list a remote's refs without its changesets: pull them into the synced copy at
        `root` (its working files untouched), when there is one. False = nothing to read.'''
        if not (Path(self.root) / '.hg').is_dir():
            return False
        r = self._hg(f'pull --quiet {self._BATCH} -- {shlex.quote(url)}', capture=True, env=env)
        return r is not None and r.ok and not getattr(r, 'pretended', False)

    def remote_tags(self, url, env=None):
        if not self._pulled(url, env):
            return None
        r = self._hg('tags -T "{tag}\\n"', capture=True, env=env)
        return [t for t in (r.stdout or '').splitlines() if t and t != 'tip'] if r is not None and r.ok else None

    def remote_branches(self, url, env=None):
        r = self._hg('branches -T "{branch}\\n"', capture=True, env=env)
        return set((r.stdout or '').splitlines()) if r is not None and r.ok else None

    def fetch_rev(self, url, ref, env=None, *, cache=False):
        f = self._hg(f'pull --quiet {self._BATCH} -r {shlex.quote(ref)} -- {shlex.quote(url)}',
                     capture=True, env=env)
        if f is None or not f.ok:
            return None
        found = self._log(f'last({ref})')
        return found[0] if found else None

    def init_commit(self, message):
        '''`plugin init`: a new repository with everything in it committed. The commit's result.'''
        self.runner.run(f'{shlex.quote(exe("hg"))} init {self.dq}', capture=False, env=self.noninteractive_env())
        self._hg('addremove --quiet', capture=False)
        return self._hg(f'commit --quiet -m {shlex.quote(message)}', capture=False)


Hg.sync_class = HgSync
