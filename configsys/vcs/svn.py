'''svn.py — the Subversion backend: `Svn` (the repository half) and `SvnSync` (the sync half).

A Subversion commit goes straight to the server, so configsys's edits are HELD (vcs/held.py):
recorded in `<state>/vcs-held/<plugin>/` and sent in one commit by `plugin push`. `Svn` supplies
held.py's primitives by running `svn` directly (argv lists, never a shell; `--non-interactive`
unless a push may ask; `LC_ALL=C`, so its messages read the same everywhere; `--xml` where it
offers it). A file name always goes with a trailing `@`, so one containing `@` isn't read as a peg
revision.

How git's ideas map:
  * the branch is the checkout's repository-relative URL (`^/trunk`); one under `/tags/` is a pin
    (configsys holds nothing there);
  * a revision is `r<N>`; the base is the checkout's revision, and its own copy of the base's bytes
    (`svn cat -r BASE`) answers "what was it before" without the network;
  * "the remote's tip as of the last fetch" is the newest revision that changed the checkout's URL,
    learned by `fetch` (with the revisions and paths that came in) — the only time configsys asks
    the server outside a sync, a push, `plugin log` and a review;
  * a push is `svn add` / `svn rm` of what the held changes created and deleted, then ONE `svn
    commit` of exactly those paths, then `svn update` to that revision (one revision throughout);
  * undo after a push takes the revision back by a merge (vcs.base.Vcs.revert_by_merge), as a held
    change of its own.
Subversion has no signatures configsys can check (`primary-verify: signed` refuses it — fail closed).
The standard layout (`…/trunk`, `…/branches/<name>`, `…/tags/<name>`) gives a plugin's `ref:` its
meaning: a tag or branch of that name beside the URL's trunk, or a revision (`r123`).

`SvnSync` checks out / updates / switches through the runner (--pretend echoes it), never prompting.
'''

import os
import re
import shlex
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote, unquote

from .base import BRANCHES, HISTORY, REVIEW_DIFF, UNDO_AFTER_PUSH, Result, VcsSync, exe, keep_re, run
from .held import HeldVcs

_REV = re.compile(r'^r(\d+)$')


def _env():
    env = {k: v for k, v in os.environ.items() if not k.startswith('LC_') and k != 'LANG'}
    env['LC_ALL'] = 'C'
    return env


def _xml(text):
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        return None


def layout(url):
    '''(root, kind, name) of a URL in the standard layout — kind 'trunk' | 'branches' | 'tags' — or
    (url, '', '') when it isn't in one.'''
    url = url.rstrip('/')
    parts = url.split('/')
    if parts and parts[-1] == 'trunk':
        return '/'.join(parts[:-1]), 'trunk', 'trunk'
    if len(parts) >= 2 and parts[-2] in ('branches', 'tags'):
        return '/'.join(parts[:-2]), parts[-2], parts[-1]
    return url, '', ''


class Svn(HeldVcs):
    '''The repository half of Subversion (held changes).'''

    name = 'svn'
    label = 'Subversion'
    tool = 'svn'
    component = 'subversion'
    markers = ('.svn',)
    capabilities = frozenset({BRANCHES, HISTORY, REVIEW_DIFF, UNDO_AFTER_PUSH})

    def svn(self, *args, interactive=False):
        argv = [exe('svn')] + ([] if interactive else ['--non-interactive']) + list(args)
        return run(argv, cwd=str(self.root), env=_env())

    def _info(self, item, target='.'):
        r = self.svn('info', '--show-item', item, '--', target)
        return r.stdout.strip() if r.ok else ''

    # -- held.py's primitives ------------------------------------------------------------------

    def url(self):
        return self._info('url')

    def branch(self):
        rel = self._info('relative-url')
        return '' if not rel or '/tags/' in rel + '/' else rel

    def push_url(self):
        return self.url()

    def _base(self):
        rev = self._info('revision')
        return f'r{rev}' if rev.isdigit() else ''

    def _is_server_rev(self, rev):
        return bool(_REV.match(rev or ''))

    def _status(self, no_ignore=False):
        args = ['status', '--xml'] + (['--no-ignore'] if no_ignore else [])
        r = self.svn(*args)
        doc = _xml(r.stdout) if r.ok else None
        if doc is None:
            return None
        out = []
        for entry in doc.iter('entry'):
            st = entry.find('wc-status')
            if st is None:
                continue
            out.append((entry.get('path'), st.get('item'), st.get('tree-conflicted') == 'true'))
        return out

    def _expand(self, path):
        '''An unversioned directory -> the files under it.'''
        p = self.root / path
        if p.is_dir() and not p.is_symlink():
            return [f.relative_to(self.root).as_posix() for f in sorted(p.rglob('*'))
                    if f.is_file() or f.is_symlink()]
        return [path]

    def _modified(self):
        st = self._status()
        if st is None:
            return None
        kinds = {'modified': 'M', 'replaced': 'M', 'conflicted': 'M', 'added': 'A', 'unversioned': 'A',
                 'deleted': 'D', 'missing': 'D'}
        out = {}
        for path, item, _tree in st:
            kind = kinds.get(item)
            if not kind or path == '.':
                continue
            for p in (self._expand(path) if item in ('unversioned', 'added') else [path]):
                if not (self.root / p).is_dir() or (self.root / p).is_symlink():
                    out[p] = kind
        return out

    def ignored(self):
        st = self._status(no_ignore=True) or []
        out = set()
        for path, item, _tree in st:
            if item == 'ignored':
                out.update(self._expand(path))
        return out

    def in_progress(self):
        st = self._status()
        if st is None:
            return None
        if any(item == 'conflicted' or tree for _p, item, tree in st):
            return 'conflict'
        if any(item == 'incomplete' for _p, item, _t in st):
            return 'interrupted update'
        return None

    def _base_show(self, path):
        r = self.svn('cat', '-r', 'BASE', '--', path + '@')
        return r.out if r.ok else None

    def _rev_url(self, path):
        return self.url().rstrip('/') + '/' + quote(path)

    def _rev_show(self, rev, path):
        m = _REV.match(rev or '')
        if not m:
            return None
        r = self.svn('cat', '-r', m.group(1), '--', f'{self._rev_url(path)}@{m.group(1)}')
        return r.out if r.ok else None

    def _server_files(self, a, b):
        ma, mb = _REV.match(a or ''), _REV.match(b or '')
        if not (ma and mb):
            return []
        url = self.url().rstrip('/')
        r = self.svn('diff', '--summarize', '--xml', '-r', f'{ma.group(1)}:{mb.group(1)}', '--', url)
        doc = _xml(r.stdout) if r.ok else None
        if doc is None:
            return []
        out = []
        for p in doc.iter('path'):
            if p.get('kind') == 'dir':
                continue
            full = (p.text or '').rstrip('/')
            if full.startswith(url + '/'):
                out.append(unquote(full[len(url) + 1:]))
        return sorted(out)

    def _log(self, *args):
        '''[(rev, author, date, message, (repository paths…))] from `svn log --xml -v <args>`.'''
        r = self.svn('log', '--xml', '-v', *args)
        doc = _xml(r.stdout) if r.ok else None
        if doc is None:
            return []
        out = []
        for e in doc.iter('logentry'):
            paths = tuple((p.text or '') for p in e.iter('path') if p.get('kind') != 'dir')
            out.append((int(e.get('revision')), e.findtext('author') or '', (e.findtext('date') or '')[:10],
                        e.findtext('msg') or '', paths))
        return out

    def _rel(self, repo_path):
        '''A path as `svn log -v` gives it (from the repository root) -> relative to the checkout.'''
        rel = self._info('relative-url').lstrip('^')
        rel = unquote(rel).rstrip('/')
        if repo_path.startswith(rel + '/'):
            return repo_path[len(rel) + 1:]
        return None

    def _server_log(self, n):
        base = _REV.match(self._base() or '')
        if not base:
            return []
        out = []
        for rev, _author, date, msg, paths in self._log('-l', str(n), '-r', f'{base.group(1)}:1', '--', '.'):
            subject, _sep, body = msg.strip().partition('\n')
            files = tuple(sorted(p for p in (self._rel(x) for x in paths) if p))
            out.append((f'r{rev}', f'r{rev}', date, (f'r{rev - 1}',), subject, body.strip(), files))
        return out

    def _server_parent(self, rev):
        m = _REV.match(rev or '')
        return f'r{int(m.group(1)) - 1}' if m and int(m.group(1)) > 0 else None

    def _remote_fetch(self, url, interactive):
        url = (url or self.url()).rstrip('/')
        r = self.svn('info', '--show-item', 'last-changed-revision', '--', url, interactive=interactive)
        if not r.ok:
            return r, {}
        changed = r.stdout.strip()
        base = _REV.match(self._base() or '')
        if not changed.isdigit() or not base:
            return Result(1, b'', b'could not read the server\'s revision'), {}
        b, tip = int(base.group(1)), int(changed)
        if tip <= b:
            return r, {'tip': f'r{b}', 'log': [], 'files': []}
        log = [[f'r{rev}', msg.strip().split('\n')[0]] for rev, _a, _d, msg, _p in
               self._log('-r', f'{b + 1}:{tip}', '--', url)]
        return r, {'tip': f'r{tip}', 'log': log, 'files': self._server_files(f'r{b}', f'r{tip}')}

    def _pristine(self, paths):
        if not paths:
            return
        mods = self._modified() or {}
        st = {p: item for p, item, _t in (self._status() or [])}
        revert = [p for p in paths if st.get(p) not in (None, 'unversioned')]
        if revert:
            self.svn('revert', '--', *[p + '@' for p in revert])
        for p in paths:
            if mods.get(p) == 'A' and (self.root / p).exists():
                (self.root / p).unlink()

    def _update_to(self, rev):
        m = _REV.match(rev or '')
        r = self.svn('update', '--accept', 'postpone', *(['-r', m.group(1)] if m else []))
        if r.ok and self.in_progress():
            return Result(1, r.out, b'the update left conflicts (someone committed meanwhile?)')
        return r

    def _publish(self, paths, message):
        mods = self._modified() or {}
        st = {p: item for p, item, _t in (self._status() or [])}
        targets = list(paths)
        for path in paths:
            kind = mods.get(path)
            if kind == 'A' and st.get(path) != 'added':
                parents = []
                parent = Path(path).parent
                while str(parent) not in ('.', '') and not (self.root / parent / '.svn').exists():
                    if self.svn('info', '--', str(parent) + '@').ok:
                        break
                    parents.append(parent.as_posix())
                    parent = parent.parent
                r = self.svn('add', '--parents', '--', path + '@')
                if not r.ok:
                    return r
                targets += [p for p in parents if p not in targets]
            elif kind == 'D' and not (self.root / path).exists() and st.get(path) != 'deleted':
                r = self.svn('rm', '--', path + '@')
                if not r.ok:
                    return r
        r = self.svn('commit', '--depth', 'empty', '--force-log', '-m', message, '--',
                     *[t + '@' for t in targets], interactive=True)
        if r.ok:
            found = re.search(r'Committed revision (\d+)', r.stdout)
            self.svn('update', '--accept', 'postpone', *(['-r', found.group(1)] if found else []))
        return r

    # -- the words -------------------------------------------------------------------------------

    def abort_hint(self, busy):
        if busy == 'conflict':
            return f'settle the conflicts (`svn resolve` in {self.root})'
        return f'`svn cleanup {self.root}`'

    def identity_how(self):
        return 'Subversion takes your name from the server you sign in to'

    def finish_by_hand(self, branch):
        files = ' '.join(shlex.quote(p) for p in self._outgoing_paths()[:8])
        return (f'`svn update` in {self.root}, then `svn commit {files}` (`svn add` new files first), '
                f'and remove {self.store.dir} once it is in')


class SvnSync(VcsSync):
    '''The sync half of Subversion: checkout / update / switch through the runner, never prompting.'''

    vcs_class = Svn

    @property
    def dq(self):
        return shlex.quote(str(self.root))

    @staticmethod
    def noninteractive_env():
        return _env()

    def _svn(self, args, **kw):
        return self.runner.run(f'{shlex.quote(exe("svn"))} --non-interactive {args}',
                               env=kw.pop('env', None) or _env(), **kw)

    def _repo(self):
        return Svn(self.root)

    default_branch_names = ('main', 'master', 'default', 'trunk')

    # -- upstream builds -------------------------------------------------------------------------

    builds = go_builds = True

    @staticmethod
    def _sh_svn():
        return f'LC_ALL=C {shlex.quote(exe("svn"))} --non-interactive'

    @staticmethod
    def _sh_target(url, ref):
        '''(shell setting CFS_SVN_URL — a command to chain with `&&` — and the `-r N` flag or ''),
        or None when `ref` names nothing here: a revision (`r123` / `123`), HEAD (the URL itself), or
        a branch or tag beside the URL's `trunk` (standard layout; a branch when there is one).'''
        if re.match(r'^r?\d+$', ref):
            return f'CFS_SVN_URL={shlex.quote(url)}', f'-r {ref.lstrip("r")}'
        if ref == 'HEAD':
            return f'CFS_SVN_URL={shlex.quote(url)}', ''
        root, kind, _name = layout(url)
        if not kind:
            return None
        branch, tag = shlex.quote(f'{root}/branches/{ref}'), shlex.quote(f'{root}/tags/{ref}')
        return (f'{{ if {SvnSync._sh_svn()} info -- {branch} >/dev/null 2>&1; then CFS_SVN_URL={branch}; '
                f'else CFS_SVN_URL={tag}; fi; }}'), ''

    @staticmethod
    def _sh_unplaced(url, ref):
        return (f'{{ echo "configsys: Subversion ref {ref!r} is neither a revision nor a branch or tag '
                f'(the repository {url} has no trunk/branches/tags layout)" >&2; exit 2; }}')

    @staticmethod
    def sh_is_tree(src):
        return f'[ -d {shlex.quote(str(src))}/.svn ]'

    @staticmethod
    def _sh_dirty(src, keep):
        return f'$({SvnSync._sh_svn()} status {src} | grep -E -v {shlex.quote(keep_re(keep))})'

    @staticmethod
    def sh_tree_clean(src, keep):
        src = shlex.quote(str(src))
        return f'{{ [ ! -d {src}/.svn ] || [ -z "{SvnSync._sh_dirty(src, keep)}" ]; }}'

    @staticmethod
    def sh_build_acquire(src, url, ref, *, claim, cloned, adopted, keep, guard_msg, force):
        '''(VcsSync.sh_build_acquire.) A tree configsys made is reverted, rid of every unversioned
        and ignored file (`svn cleanup --remove-unversioned --remove-ignored`; `keep` is moved aside
        meanwhile — cleanup can't spare a name) and switched to the ref's URL / revision; an adopted
        tree is updated (switched, for a branch or tag ref), never cleaned. A tree from another
        repository is cloned afresh (`tree_moved`).'''
        target = SvnSync._sh_target(url, ref)
        if target is None:
            return SvnSync._sh_unplaced(url, ref)
        setu, rev = target
        svn, srcq = SvnSync._sh_svn(), shlex.quote(str(src))
        guard = ('' if force else
                 f'{{ [ -z "{SvnSync._sh_dirty(srcq, keep)}" ] || {{ {guard_msg}; exit 4; }}; }} && ')
        cleanup = (f'cfs_k=$(mktemp -d) && find {srcq} -maxdepth 1 -name {shlex.quote(keep)} '
                   f'-exec mv {{}} "$cfs_k"/ \\; && {{ {svn} cleanup --remove-unversioned --remove-ignored '
                   f'{srcq}; cfs_r=$?; find "$cfs_k" -mindepth 1 -maxdepth 1 -exec mv {{}} {srcq}/ \\; ; '
                   f'rmdir "$cfs_k"; [ $cfs_r -eq 0 ]; }}')
        pristine = (f'{guard}{svn} revert -R -q {srcq} && {cleanup} && '
                    f'{svn} switch -q --ignore-ancestry {rev} "$CFS_SVN_URL" {srcq}')
        moves = ref != 'HEAD' and not re.match(r'^r?\d+$', ref)
        adopted_co = (f'{svn} switch -q {rev} "$CFS_SVN_URL" {srcq}' if moves
                      else f'{svn} update -q {rev} {srcq}')
        return (f'{claim}{setu} && {{ [ -d {srcq}/.svn ] || {{ {svn} checkout -q {rev} "$CFS_SVN_URL" '
                f'{srcq} && touch {cloned}; }}; }} && '
                f'if [ -e {adopted} ]; then {adopted_co}; else {pristine}; fi')

    @staticmethod
    def sh_temp_checkout(url, dest, ref):
        target = SvnSync._sh_target(url, ref)
        if target is None:
            return SvnSync._sh_unplaced(url, ref)
        setu, rev = target
        return f'{setu} && {SvnSync._sh_svn()} checkout -q {rev} "$CFS_SVN_URL" {dest}'

    @staticmethod
    def go_ref(commit):
        return f'r{int(commit)}'                        # Go pads a Subversion revision to 12 digits

    @staticmethod
    def tree_moved(src, url):
        root = Svn(src)._info('repos-root-url') if (Path(src) / '.svn').is_dir() else ''
        return bool(root) and not (url.rstrip('/') + '/').startswith(root.rstrip('/') + '/')

    def clone(self, url, env=None):
        return self._svn(f'checkout --quiet -- {shlex.quote(url)} {self.dq}', capture=False, env=env)

    def update(self, env=None):
        return None                                    # an svn update moves the files: checkout does it

    def push_url(self):
        return self._repo().url() if (self.root / '.svn').exists() else ''

    def set_push_url(self, url):
        return None

    def set_origin_hint(self, url):
        return f'cd {self.root} && svn relocate {url}'

    def set_origin(self, url):
        return self._svn(f'relocate -- {shlex.quote(url)} {self.dq}', capture=True)

    def default_branch(self):
        return 'trunk'

    def _target_url(self, ref):
        '''(URL, revision or None) a sync of `ref` moves the checkout to.'''
        url = self._repo().url() if (self.root / '.svn').exists() else ''
        root, kind, _name = layout(url)
        if ref and re.match(r'^r?\d+$', ref):
            return url, ref.lstrip('r')
        if not ref or ref == 'trunk':
            return (root + '/trunk' if kind else url), None
        if not kind:
            return url, None
        for where in ('branches', 'tags'):
            cand = f'{root}/{where}/{ref}'
            r = self._svn(f'info --show-item kind -- {shlex.quote(cand)}', capture=True)
            if r is not None and r.ok and not getattr(r, 'pretended', False) and 'dir' in (r.stdout or ''):
                return cand, None
        return f'{root}/tags/{ref}', None

    def follows_branch(self, ref):
        if not ref or ref == 'trunk':
            return True
        if re.match(r'^r?\d+$', ref):
            return False
        return '/branches/' in self._target_url(ref)[0]

    def sync_target(self, ref, follow_default):
        url, rev = self._target_url(ref)
        return f'{url}@{rev}' if rev else url

    def unsigned_commits(self, since, target):
        '''Subversion has no signatures configsys can check: whatever would come in is unsigned.'''
        return [f'{target} (Subversion commits carry no signature configsys can check)'] if target else []

    def checkout(self, ref, *, follow_default=False):
        '''Put the checkout at `ref` as the server has it: a branch / trunk -> its newest revision, a
        tag / revision -> exactly it. Never over local work: held changes -> 'ahead' (nothing new on
        the server) or 'diverged' (`plugin push` combines them); your own edits to a file the update
        would change -> 'kept'.'''
        url, rev = self._target_url(ref)
        repo = self._repo()
        here = repo.url()
        pretend = getattr(self.runner, 'pretend', False)
        verb = 'update' if url.rstrip('/') == here.rstrip('/') else 'switch'
        cmd = (f'update --accept postpone{f" -r {rev}" if rev else ""}' if verb == 'update'
               else f'switch --accept postpone -- {shlex.quote(url + (f"@{rev}" if rev else ""))}')
        if pretend:
            self._svn(f'{cmd} {self.dq}' if verb == 'update' else cmd, capture=True)
            return 'ok'
        r, info = repo._remote_fetch(url if verb == 'update' else here, False)
        incoming = set(info.get('files') or ()) if r.ok else set()
        behind = bool(info.get('log')) if r.ok else False
        if verb == 'update' and not repo.store.empty():
            return 'diverged' if behind else 'ahead'
        dirty = repo.dirty() or set()
        if dirty and (verb == 'switch' or dirty & incoming):
            return 'kept'
        if verb == 'update' and not rev and not behind:
            return 'ok'
        r = self._svn(f'{cmd} {self.dq}' if verb == 'update' else f'{cmd} {self.dq}', capture=True)
        if r is None or not r.ok:
            return 'failed'
        return 'kept' if repo.in_progress() else 'ok'

    def remote_tags(self, url, env=None):
        root, kind, _n = layout(url)
        r = self._svn(f'list -- {shlex.quote(root + "/tags")}', capture=True, env=env)
        if r is None or not r.ok or getattr(r, 'pretended', False):
            return None
        return [ln.rstrip('/') for ln in (r.stdout or '').splitlines() if ln.endswith('/')]

    def remote_branches(self, url, env=None):
        root, kind, _n = layout(url)
        out = {'trunk'} if kind else set()
        r = self._svn(f'list -- {shlex.quote(root + "/branches")}', capture=True, env=env)
        if r is not None and r.ok and not getattr(r, 'pretended', False):
            out |= {ln.rstrip('/') for ln in (r.stdout or '').splitlines() if ln.endswith('/')}
        return out

    def fetch_rev(self, url, ref, env=None, *, cache=False):
        '''The server's newest revision of the line the checkout follows (`ref` naming it, or none),
        for a review; None for another line (a review reads the checkout's own URL).'''
        repo = self._repo()
        target, rev = self._target_url(ref)
        if target.rstrip('/') != repo.url().rstrip('/'):
            return None
        if rev:
            return f'r{rev}'
        r, info = repo._remote_fetch(target, False)
        return info.get('tip') if r.ok else None


Svn.sync_class = SvnSync
