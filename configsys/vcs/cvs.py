'''cvs.py — the CVS backend: `Cvs` (the repository half) and `CvsSync` (the sync half).

A CVS commit goes straight to the server, so configsys's edits are HELD (vcs/held.py) and sent in one
`cvs commit` by `plugin push`. CVS keeps no repository-wide revisions and no local copy of the files
as checked out, so (docs/todo/vcs-backends-plan.md decision 7) this backend does sync and held
changes: checkout / update, holding, combining and pushing, undo before a push. There is no log of
the server's history (`plugin log` lists the held changes) and a change already pushed can't be
undone by configsys.

How it reads a checkout without asking the server: each directory's `CVS/Entries` names its files,
their revisions and the time each was checked out — a file whose modification time differs from it
has been changed (as CVS itself decides). The base's bytes of a changed file come from the server
(`cvs update -p -r <revision>`), kept once fetched; before configsys writes a file it isn't changed
yet, so `prepare_write` keeps its bytes then, and no server is asked.

The checkout's "revision" is a digest of every file's revision in `CVS/Entries` (`cvs:<digest>`); the
server's tip as of the last fetch is what a dry-run update (`cvs -n -q update`) said would come in,
one entry per file (CVS has no commit to count, so ↓ counts files). A sticky branch tag in `CVS/Tag`
is the branch; a sticky non-branch tag or date is a pin (configsys holds nothing there).

`Cvs` runs `cvs` directly (argv lists, never a shell) with `LC_ALL=C` and without `CVSROOT` (the
checkout names its own) or `CVSREAD` (it would make the files read-only). `CvsSync` checks out and
updates through the runner (--pretend echoes it).
'''

import calendar
import fnmatch
import hashlib
import os
import re
import shlex
import time
from pathlib import Path

from .base import BRANCHES, Result, VcsSync, exe, keep_re, run
from .held import HeldVcs, _read_file

_TOKEN = 'cvs:'
# CVS's own default ignore list (cvs(1), "Ignoring files")
_IGNORE = ('RCS', 'SCCS', 'CVS', 'CVS.adm', 'RCSLOG', 'cvslog.*', 'tags', 'TAGS', '.make.state',
           '.nse_depinfo', '*~', '#*', '.#*', ',*', '_$*', '*$', '*.old', '*.bak', '*.BAK', '*.orig',
           '*.rej', '.del-*', '*.a', '*.olb', '*.o', '*.obj', '*.so', '*.exe', '*.Z', '*.elc', '*.ln',
           'core')


def _env():
    env = {k: v for k, v in os.environ.items()
           if k not in ('CVSROOT', 'CVSREAD', 'LANG') and not k.startswith('LC_')}
    env['LC_ALL'] = 'C'
    return env


def split_source(url):
    '''(CVSROOT, module) of a source `<root>/<module>` (`:pserver:anon@host:/cvsroot/conf`).'''
    url = url.rstrip('/')
    root, _sep, module = url.rpartition('/')
    return root, module


def _stamp(path):
    '''A file's modification time as `CVS/Entries` writes it (asctime, UTC).'''
    return time.asctime(time.gmtime(int(os.stat(path).st_mtime)))


class Cvs(HeldVcs):
    '''The repository half of CVS (held changes).'''

    name = 'cvs'
    label = 'CVS'
    tool = 'cvs'
    component = 'cvs'
    markers = ('CVS',)
    capabilities = frozenset({BRANCHES})

    def cvs(self, *args, interactive=False):
        return run([exe('cvs'), '-q', *args], cwd=str(self.root), env=_env())

    # -- reading CVS/ ------------------------------------------------------------------------------

    def _admin(self, name, d=None):
        try:
            return ((d or self.root) / 'CVS' / name).read_text(encoding='utf-8', errors='replace').strip()
        except OSError:
            return ''

    def _entries(self):
        '''{path: (revision, timestamp)} for every file `CVS/Entries` names, through every checked-out
        directory; and the set of those directories.'''
        files, dirs = {}, set()
        stack = [Path('.')]
        while stack:
            rel = stack.pop()
            d = self.root / rel
            text = self._admin('Entries', d)
            if not (d / 'CVS').is_dir():
                continue
            dirs.add(rel.as_posix())
            for line in text.splitlines():
                if line.startswith('D/'):
                    name = line.split('/')[1]
                    if name and (d / name / 'CVS').is_dir():
                        stack.append(rel / name)
                elif line.startswith('/'):
                    parts = line.split('/')
                    if len(parts) >= 4:
                        files[(rel / parts[1]).as_posix()] = (parts[2], parts[3])
        return files, dirs

    def _ignored_name(self, d, name):
        pats = list(_IGNORE)
        try:
            pats += (d / '.cvsignore').read_text(encoding='utf-8', errors='replace').split()
        except OSError:
            pass
        if '!' in pats:
            pats = pats[pats.index('!') + 1:]
        return any(fnmatch.fnmatchcase(name, p) for p in pats)

    def _unknown(self, entries, dirs):
        '''Files on disk no `CVS/Entries` names (not ignored) — and every file of a directory CVS
        doesn't know.'''
        out = []
        for drel in sorted(dirs):
            d = self.root / drel
            try:
                names = sorted(os.listdir(d))
            except OSError:
                continue
            for name in names:
                rel = (Path(drel) / name).as_posix()
                p = d / name
                if name == 'CVS' or self._ignored_name(d, name):
                    continue
                if p.is_dir() and not p.is_symlink():
                    if rel in dirs:
                        continue
                    out += [f.relative_to(self.root).as_posix() for f in sorted(p.rglob('*'))
                            if (f.is_file() or f.is_symlink()) and 'CVS' not in f.relative_to(p).parts]
                elif rel not in entries:
                    out.append(rel)
        return out

    def _changed(self, path, rev, ts):
        p = self.root / path
        if '+' in ts or ts.startswith('Result of merge'):
            return True
        try:
            if _stamp(p) == ts:
                return False
        except OSError:
            return True
        cached = self._cached(path, rev)
        return cached is None or cached != _read_file(p)

    def _modified(self):
        entries, dirs = self._entries()
        if not dirs:
            return None
        out = {}
        for path, (rev, ts) in entries.items():
            p = self.root / path
            if rev == '0':
                out[path] = 'A'
            elif rev.startswith('-') or not (p.exists() or p.is_symlink()):
                out[path] = 'D'
            elif self._changed(path, rev, ts):
                out[path] = 'M'
        for path in self._unknown(entries, dirs):
            out[path] = 'A'
        return out

    def in_progress(self):
        entries, _dirs = self._entries()
        if any('+' in ts for _rev, ts in entries.values()):
            return 'conflict'
        return None

    # -- the base ------------------------------------------------------------------------------------

    def _base(self):
        entries, dirs = self._entries()
        if not dirs:
            return ''
        h = hashlib.sha1()
        for path in sorted(entries):
            h.update(f'{path}\0{entries[path][0]}\n'.encode('utf-8', 'surrogateescape'))
        return _TOKEN + h.hexdigest()[:12]

    def _is_server_rev(self, rev):
        return isinstance(rev, str) and rev.startswith(_TOKEN)

    def _cache_path(self, path, rev):
        return self.store.dir / 'base' / rev / path

    def _cached(self, path, rev):
        try:
            return self._cache_path(path, rev).read_bytes()
        except OSError:
            return None

    def _keep(self, path, rev, data):
        if data is None:
            return
        f = self._cache_path(path, rev)
        if not f.exists():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(data)

    def _base_show(self, path):
        entries, _dirs = self._entries()
        if path not in entries:
            return None
        rev, ts = entries[path]
        if rev == '0':
            return None
        rev = rev.lstrip('-')
        cached = self._cached(path, rev)
        if cached is not None:
            return cached
        p = self.root / path
        if p.is_file() and not self._changed(path, rev, ts):
            return _read_file(p)
        r = self.cvs('update', '-p', '-r', rev, '--', path)
        if not r.ok:
            return None
        self._keep(path, rev, r.out)
        return r.out

    def prepare_write(self, path):
        '''Keep the bytes of each file under `path` that isn't changed yet (so its base needs no
        server later).'''
        p = Path(path)
        entries, _dirs = self._entries()
        files = [p] if p.is_file() else [f for f in p.rglob('*') if f.is_file()] if p.is_dir() else []
        for f in files:
            try:
                rel = f.relative_to(self.root).as_posix()
            except ValueError:
                continue
            if rel not in entries:
                continue
            rev, ts = entries[rel]
            if rev[:1] not in ('0', '-') and not self._changed(rel, rev, ts):
                self._keep(rel, rev, _read_file(f))

    def _rev_show(self, rev, path):
        rem = self.store.remote()
        if rev != rem.get('tip') or path in (rem.get('gone') or ()):
            return None
        r = self.cvs('update', '-p', '--', path)
        return r.out if r.ok else None

    def _server_files(self, a, b):
        rem = self.store.remote()
        if b == rem.get('tip') and a == rem.get('base'):
            return list(rem.get('files') or ())
        return []

    # -- the server ------------------------------------------------------------------------------

    def _remote_fetch(self, url, interactive):
        base = self._base()
        r = self.cvs('-n', 'update', '-d')
        if not r.ok:
            return r, {}
        incoming, gone = set(), set()
        for line in (r.stdout + '\n' + r.stderr).splitlines():
            m = re.match(r'^[UPC] (.+)$', line)
            if m:
                incoming.add(m.group(1))
                continue
            m = re.match(r'^Merging differences between \S+ and \S+ into (.+)$', line)
            if m:
                incoming.add(m.group(1))
                continue
            m = re.search(r"[`']?([^`' ]+)'? is no longer in the repository", line)
            if m:
                incoming.add(m.group(1))
                gone.add(m.group(1))
        files = sorted(incoming)
        if not files:
            return r, {'tip': base, 'log': [], 'files': []}
        tip = _TOKEN + 'tip-' + hashlib.sha1((base + '\0' + '\0'.join(files)).encode()).hexdigest()[:12]
        return r, {'tip': tip, 'log': [[tip, f'{f} changed on the server'] for f in files], 'files': files,
                   'gone': sorted(gone)}

    def _clear(self, paths):
        for path in paths:
            p = self.root / path
            if p.exists() or p.is_symlink():
                p.unlink()                             # a lost file: the update brings it back, newest

    def _pristine(self, paths):
        entries, _dirs = self._entries()
        for path in paths:
            p = self.root / path
            if path not in entries or entries[path][0] == '0':
                if p.exists() or p.is_symlink():
                    p.unlink()
                continue
            rev, ts = entries[path]
            data = self._base_show(path)
            if data is None:
                continue
            self._write(path, data)
            try:
                when = calendar.timegm(time.strptime(ts))
                os.utime(p, (when, when))              # as checked out, as CVS sees it
            except (ValueError, OSError):
                pass

    def _can_take_back(self):
        return 'CVS can\'t move a checkout back to the revisions it had (an update only goes forward)'

    def _update_to(self, rev):
        r = self.cvs('update', '-d', '-P')
        conflicts = [ln[2:] for ln in r.stdout.splitlines() if ln.startswith('C ')]
        if r.ok and conflicts:
            return Result(1, r.out, f'the update left conflicts in {", ".join(conflicts)}'.encode())
        return r

    def _publish(self, paths, message):
        entries, dirs = self._entries()
        for path in paths:
            p = self.root / path
            if path not in entries and (p.exists() or p.is_symlink()):
                parts = Path(path).parts
                for i in range(1, len(parts)):
                    drel = Path(*parts[:i]).as_posix()
                    if drel not in dirs:
                        r = self.cvs('add', '--', drel)
                        if not r.ok:
                            return r
                        dirs.add(drel)
                r = self.cvs('add', '--', path)
                if not r.ok:
                    return r
            elif path in entries and not (p.exists() or p.is_symlink()):
                r = self.cvs('remove', '--', path)
                if not r.ok:
                    return r
        return self.cvs('commit', '-m', message, '--', *paths)

    # -- the checkout ----------------------------------------------------------------------------

    def branch(self):
        tag = self._admin('Tag')
        if not tag:
            return 'HEAD'
        return tag[1:] if tag[0] == 'T' else ''

    def push_url(self):
        root, repo = self._admin('Root'), self._admin('Repository')
        if not root:
            return ''
        path = root.rsplit(':', 1)[-1]
        if repo.startswith(path.rstrip('/') + '/'):
            repo = repo[len(path.rstrip('/')) + 1:]
        return f'{root}/{repo}'

    # -- the words -------------------------------------------------------------------------------

    def abort_hint(self, busy):
        return f'settle the conflict markers by hand in {self.root}'

    def identity_how(self):
        return 'CVS takes your name from the server you sign in to'

    def finish_by_hand(self, branch):
        files = ' '.join(shlex.quote(p) for p in self._outgoing_paths()[:8])
        return (f'`cvs update` in {self.root}, then `cvs commit {files}` (`cvs add` new files first), '
                f'and remove {self.store.dir} once it is in')


class CvsSync(VcsSync):
    '''The sync half of CVS: checkout / update through the runner.'''

    vcs_class = Cvs

    @property
    def dq(self):
        return shlex.quote(str(self.root))

    @staticmethod
    def noninteractive_env():
        return _env()

    def _cvs(self, args, cwd=None, **kw):
        where = shlex.quote(str(cwd or self.root))
        return self.runner.run(f'cd {where} && {shlex.quote(exe("cvs"))} -q {args}',
                               env=kw.pop('env', None) or _env(), **kw)

    def _repo(self):
        return Cvs(self.root)

    # -- upstream builds -------------------------------------------------------------------------

    builds = True
    go_builds = False

    @staticmethod
    def _sh_cvs():
        return f'LC_ALL=C {shlex.quote(exe("cvs"))}'

    @staticmethod
    def sh_is_tree(src):
        return f'[ -d {shlex.quote(str(src))}/CVS ]'

    @staticmethod
    def _sh_dirty(srcq, keep):
        '''Edits, conflicts and files CVS doesn't know (not its ignored ones), as text — a dry-run
        update (`-n`) reports them without moving anything.'''
        return (f"$(cd {srcq} && {CvsSync._sh_cvs()} -n -q update 2>/dev/null | grep -E '^[MARC?] ' "
                f'| grep -E -v {shlex.quote(keep_re(keep))})')

    @staticmethod
    def sh_tree_clean(src, keep):
        srcq = shlex.quote(str(src))
        return f'{{ [ ! -d {srcq}/CVS ] || [ -z "{CvsSync._sh_dirty(srcq, keep)}" ]; }}'

    @staticmethod
    def sh_build_acquire(src, url, ref, *, claim, cloned, adopted, keep, guard_msg, force):
        '''(VcsSync.sh_build_acquire.) `url` is `<CVSROOT>/<module>`. A tree configsys made is
        updated with `-C` (your edits replaced by the repository's copies) to the trunk (`-A`) or the
        ref's tag / branch, then every file CVS doesn't track — ignored ones too — is removed but
        `keep` (`_sh_clean`); an adopted tree gets a plain `update -d -P`. CVS can't re-point a tree
        at another module: a tree from elsewhere is cloned afresh (`tree_moved`).'''
        root, module = split_source(url)
        cvs, srcq = CvsSync._sh_cvs(), shlex.quote(str(src))
        parent, name = shlex.quote(str(Path(src).parent)), shlex.quote(Path(src).name)
        sticky = '-A' if ref == 'HEAD' else f'-r {shlex.quote(ref)}'
        pick = '' if ref == 'HEAD' else f'-r {shlex.quote(ref)} '
        guard = ('' if force else
                 f'{{ [ -z "{CvsSync._sh_dirty(srcq, keep)}" ] || {{ {guard_msg}; exit 4; }}; }} && ')
        pristine = f'{guard}( cd {srcq} && {cvs} -q update -C -d -P {sticky} ) && {CvsSync._sh_clean(srcq, keep)}'
        adopted_co = f'( cd {srcq} && {cvs} -q update -d -P {pick}) '
        return (f'{claim}{{ [ -d {srcq}/CVS ] || {{ mkdir -p {parent} && ( cd {parent} && {cvs} -q '
                f'-d {shlex.quote(root)} checkout -P -d {name} {pick}-- {shlex.quote(module)} ) && '
                f'touch {cloned}; }}; }} && '
                f'if [ -e {adopted} ]; then {adopted_co}; else {pristine}; fi')

    @staticmethod
    def _sh_clean(srcq, keep):
        '''Remove every file CVS doesn't track under the tree, ignored ones too: each directory's
        names against its `CVS/Entries` (`/<file>/…`, `D/<dir>/…`), recursing into the tracked
        directories (CVS has no clean, and `-I !` doesn't override a directory's `.cvsignore`).
        `keep` — configsys's own markers — and the `CVS` admin dirs stay.'''
        return ('cfs_cvs_clean() { [ -f "$1/CVS/Entries" ] || return 1; '   # never a dir CVS doesn't keep
                'for f in "$1"/* "$1"/.[!.]* "$1"/..?*; do '
                '{ [ -e "$f" ] || [ -L "$f" ]; } || continue; n=${f##*/}; '
                f'case "$n" in CVS|{keep}) continue;; esac; '
                'if awk -F/ -v n="$n" \'($1 == "" || $1 == "D") && $2 == n { f = 1 } END { exit !f }\' '
                '"$1/CVS/Entries"; then if [ ! -L "$f" ] && [ -d "$f/CVS" ]; then cfs_cvs_clean "$f" || return 1; fi; '
                f'else rm -rf -- "$f" || return 1; fi; done; }}; cfs_cvs_clean {srcq}')

    @staticmethod
    def sh_temp_checkout(url, dest, ref):
        root, module = split_source(url)
        pick = '' if ref == 'HEAD' else f'-r {shlex.quote(ref)} '
        return (f'cfs_d={dest} && mkdir -p "$(dirname "$cfs_d")" && ( cd "$(dirname "$cfs_d")" && '
                f'{CvsSync._sh_cvs()} -q -d {shlex.quote(root)} checkout -P -d "$(basename "$cfs_d")" '
                f'{pick}-- {shlex.quote(module)} )')

    @staticmethod
    def tree_moved(src, url):
        root, module = split_source(url)
        here = Path(src) / 'CVS'
        try:
            have_root = (here / 'Root').read_text().strip()
            have_mod = (here / 'Repository').read_text().strip()
        except OSError:
            return False
        if have_mod.startswith('/'):                       # an old cvs writes the full repository path
            have_mod = have_mod[len(root.rpartition(':')[2].rstrip('/')) + 1:]
        return have_root != root or have_mod != module

    def clone(self, url, env=None):
        root, module = split_source(url)
        parent = shlex.quote(str(self.root.parent))
        return self.runner.run(
            f'mkdir -p {parent} && cd {parent} && {shlex.quote(exe("cvs"))} -q -d {shlex.quote(root)} '
            f'checkout -P -d {shlex.quote(self.root.name)} -- {shlex.quote(module)}',
            capture=False, env=env or _env())

    def update(self, env=None):
        return None                                    # a cvs update moves the files: checkout does it

    def push_url(self):
        return self._repo().push_url() if (self.root / 'CVS').is_dir() else ''

    def set_push_url(self, url):
        return None

    def set_origin_hint(self, url):
        root, _module = split_source(url)
        return f'write `{root}` into every CVS/Root file under {self.root}'

    def set_origin(self, url):
        '''Point every `CVS/Root` of the checkout at `url`'s root (same module, another way in).'''
        root, _module = split_source(url)
        if getattr(self.runner, 'pretend', False):
            return self.runner.run(f'# set CVS/Root of {self.dq} to {shlex.quote(root)}', capture=True)
        try:
            for admin in self.root.rglob('CVS'):
                if (admin / 'Root').is_file():
                    (admin / 'Root').write_text(root + '\n', encoding='utf-8')
        except OSError as e:
            return Result(1, b'', str(e).encode())
        return Result(0, b'', b'')

    def default_branch(self):
        return 'HEAD'

    def _names(self, url, env=None):
        '''{tag name: is a branch} from `cvs rlog -h` of the module.'''
        root, module = split_source(url)
        r = self.runner.run(f'{shlex.quote(exe("cvs"))} -q -d {shlex.quote(root)} rlog -h -- '
                            f'{shlex.quote(module)}', capture=True, env=env or _env())
        if r is None or not r.ok or getattr(r, 'pretended', False):
            return None
        out, inside = {}, False
        for line in (r.stdout or '').splitlines():
            if line.startswith('symbolic names:'):
                inside = True
                continue
            if inside and line.startswith('\t'):
                name, _sep, rev = line.strip().partition(': ')
                parts = rev.split('.')
                out[name] = out.get(name, False) or (len(parts) > 2 and parts[-2] == '0') or len(parts) % 2 == 1
                continue
            inside = False
        return out

    def follows_branch(self, ref):
        if not ref or ref == 'HEAD':
            return True
        names = self._names(self._repo().push_url()) or {}
        return names.get(ref, False)

    def sync_target(self, ref, follow_default):
        return ref or 'HEAD'

    def unsigned_commits(self, since, target):
        '''CVS has no signatures configsys can check: whatever would come in is unsigned.'''
        return [f'{target} (CVS commits carry no signature configsys can check)'] if target else []

    def checkout(self, ref, *, follow_default=False):
        '''Put the checkout at `ref` as the server has it: no ref / `HEAD` -> the trunk's newest, a
        branch -> its newest, a tag -> exactly it. Never over local work: held changes -> 'ahead' /
        'diverged'; your own edits to a file the update would change -> 'kept'.'''
        repo = self._repo()
        want = ref if ref and ref != 'HEAD' else ''
        sticky = repo._admin('Tag')
        here = sticky[1:] if sticky else ''
        flag = f'-r {shlex.quote(want)}' if want else '-A'
        if getattr(self.runner, 'pretend', False):
            self._cvs(f'update -d -P {flag}', capture=True)
            return 'ok'
        moving = want != here
        r, info = repo._remote_fetch('', False)
        incoming = set(info.get('files') or ()) if r.ok else set()
        if not moving and not repo.store.empty():
            return 'diverged' if incoming else 'ahead'
        dirty = repo.dirty() or set()
        if dirty and (moving or dirty & incoming):
            return 'kept'
        if not moving and not incoming:
            return 'ok'
        r = self._cvs(f'update -d -P {flag}', capture=True)
        if r is None or not r.ok:
            return 'failed'
        return 'kept' if repo.in_progress() else 'ok'

    def remote_tags(self, url, env=None):
        names = self._names(url, env)
        return None if names is None else sorted(n for n, branch in names.items() if not branch)

    def remote_branches(self, url, env=None):
        names = self._names(url, env)
        return None if names is None else {'HEAD'} | {n for n, branch in names.items() if branch}

    def fetch_rev(self, url, ref, env=None, *, cache=False):
        repo = self._repo()
        if (ref or 'HEAD') != (repo.branch() or 'HEAD'):
            return None
        r, info = repo._remote_fetch(url, False)
        if r.ok:
            info['base'] = repo._base()
            repo.store.set_remote(info)
        return info.get('tip') if r.ok else None


Cvs.sync_class = CvsSync
