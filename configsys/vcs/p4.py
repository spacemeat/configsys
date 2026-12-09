'''p4.py — the Perforce backend: `P4` (the repository half) and `P4Sync` (the sync half).

A Perforce submit goes straight to the server, so configsys's edits are HELD (vcs/held.py) and sent
by `plugin push` in one numbered changelist: the held files are opened into it (`p4 reconcile` over
the recorded paths only — never the whole workspace) and submitted. A push reads `p4 changes` for
the server's tip; a revision is `@<change>`; the base is the newest change the workspace has synced.

A plugin's workspace is a CLIENT configsys makes per plugin per machine (docs/done/vcs-backends-plan.md
decision 6): `configsys-<plugin>-<machine>`, rooted at the plugin dir, viewing the source's depot
path, with `Host:` set so Perforce refuses it on another box and `Options: allwrite` so configsys's
writers find the files writable. So it needs this machine's name (`machine:` set — two boxes left at
the default `this-machine` would share one client). The checkout's `.p4config` names its server and
client (and that configsys created the client: `plugin remove` deletes only such a one). A source is
`p4:<P4PORT><depot path>` — `p4:ssl:perforce.example.com:1666//depot/conf`.

`P4` runs `p4 -p <port> -c <client>` directly (argv lists, never a shell), never `P4CLIENT` /
`P4PORT` / `P4CONFIG` from the environment; `-G` (Python marshal) where it reads, `-s` (tagged
error lines — p4 exits 0 after many refusals) where it writes. Credentials stay Perforce's own: a
missing ticket is an error that says `p4 login`; configsys never sets `P4PASSWD`. File names reach p4
with its wildcard characters escaped (`@` `#` `%` `*`).

`P4Sync` makes the client and syncs through the runner (--pretend echoes it).
'''

import marshal
import os
import re
import shlex
import socket
import subprocess

from .base import BRANCHES, HISTORY, REVIEW_DIFF, UNDO_AFTER_PUSH, Result, VcsSync, exe, run
from .held import HeldVcs

CONFIG = '.p4config'
_REV = re.compile(r'^@(\d+)$')
_MACHINE = [None]                                      # this box's `machine:` (set when the config loads)


def use_machine(name):
    _MACHINE[0] = name or None


def _env():
    return {k: v for k, v in os.environ.items() if k not in ('P4CLIENT', 'P4PORT', 'P4CONFIG')}


def escape(path):
    '''A local path as a p4 file argument: its wildcard characters escaped.'''
    return path.replace('%', '%25').replace('@', '%40').replace('#', '%23').replace('*', '%2A')


def parse_source(url):
    '''(P4PORT, depot path) of `p4:<port>//depot/...` (an explicit `p4+` prefix allowed).'''
    s = url[len('p4+'):] if url.startswith('p4+') else url
    s = s[len('p4:'):] if s.startswith('p4:') else s
    port, sep, depot = s.partition('//')
    return port, ('//' + depot.rstrip('/')) if sep else ''


def client_name(plugin, machine):
    '''`configsys-<plugin>-<machine>`, in the characters a client name may hold.'''
    return re.sub(r'[^A-Za-z0-9._-]', '-', f'configsys-{plugin}-{machine}')


def read_config(root):
    '''{P4PORT, P4CLIENT, depot, created} from the checkout's `.p4config`.'''
    out = {}
    try:
        text = (root / CONFIG).read_text(encoding='utf-8')
    except OSError:
        return out
    for line in text.splitlines():
        if line.startswith('# configsys: '):
            key, _sep, val = line[len('# configsys: '):].partition('=')
            out[key.strip()] = val.strip() or True
        elif '=' in line and not line.startswith('#'):
            key, _sep, val = line.partition('=')
            out[key.strip()] = val.strip()
    return out


def config_text(port, client, depot, created):
    return (f'P4PORT={port}\nP4CLIENT={client}\n# configsys: depot={depot}\n'
            + ('# configsys: created=yes\n' if created else ''))


def _decode(d):
    return {(k.decode() if isinstance(k, bytes) else k):
            (v if (k in (b'data',) or not isinstance(v, bytes)) else v.decode('utf-8', 'surrogateescape'))
            for k, v in d.items()}


class P4(HeldVcs):
    '''The repository half of Perforce (held changes in a numbered changelist at push).'''

    name = 'p4'
    label = 'Perforce'
    tool = 'p4'
    component = 'perforce'
    markers = (CONFIG,)
    capabilities = frozenset({BRANCHES, HISTORY, REVIEW_DIFF, UNDO_AFTER_PUSH})

    def __init__(self, root):
        super().__init__(root)
        self.conf = read_config(self.root)
        self.port = self.conf.get('P4PORT', '')
        self.client = self.conf.get('P4CLIENT', '')
        self.depot = self.conf.get('depot', '')

    def _argv(self, *args):
        return [exe('p4'), '-p', self.port, '-c', self.client, *args]

    def p4(self, *args, input=None):
        return run(self._argv('-s', *args), cwd=str(self.root), env=_env(), input=input)

    def ok(self, r):
        '''A `-s` run that worked: exit 0 and no `error:` line.'''
        return r.ok and not any(ln.startswith('error:') for ln in r.stdout.splitlines())

    def g(self, *args, input=None):
        '''`p4 -G <args>` -> [dict] (str keys; `data` stays bytes), errors included as code 'error'.'''
        try:
            cp = subprocess.run(self._argv('-G', *args), capture_output=True, cwd=str(self.root),
                                env=_env(), input=input, stdin=subprocess.DEVNULL if input is None else None)
        except OSError:
            return []
        out, data = [], cp.stdout
        import io
        f = io.BytesIO(data)
        while True:
            try:
                out.append(_decode(marshal.load(f)))
            except (EOFError, ValueError, TypeError):
                break
        return out

    def _spec(self, path):
        return f'//{self.client}/{escape(path)}'

    def _rel_client(self, client_path):
        pre = f'//{self.client}/'
        return client_path[len(pre):].replace('%40', '@').replace('%23', '#').replace('%2A', '*') \
            .replace('%25', '%') if client_path.startswith(pre) else None

    def _rel_depot(self, depot_path):
        pre = self.depot.rstrip('/') + '/'
        return depot_path[len(pre):].replace('%40', '@').replace('%23', '#').replace('%2A', '*') \
            .replace('%25', '%') if depot_path.startswith(pre) else None

    # -- held.py's primitives ------------------------------------------------------------------

    def branch(self):
        return self.depot

    def push_url(self):
        return f'p4:{self.port}{self.depot}' if self.port and self.depot else ''

    def _base(self):
        rows = [r for r in self.g('changes', '-m1', '-s', 'submitted', f'//{self.client}/...#have')
                if r.get('code') == 'stat']
        return f'@{rows[0]["change"]}' if rows else '@0'

    def _is_server_rev(self, rev):
        return bool(_REV.match(rev or ''))

    def _opened(self):
        out = {}
        for r in self.g('opened', f'//{self.client}/...'):
            if r.get('code') != 'stat':
                continue
            rel = self._rel_client(r.get('clientFile', '')) or self._rel_depot(r.get('depotFile', ''))
            if rel:
                out[rel] = r.get('action', '')
        return out

    def _modified(self):
        if not self.client:
            return None
        kinds = {'edit': 'M', 'integrate': 'M', 'add': 'A', 'branch': 'A', 'move/add': 'A',
                 'delete': 'D', 'move/delete': 'D'}
        out = {}
        rows = self.g('status', f'//{self.client}/...')
        if any(r.get('code') == 'error' and 'not on client' not in r.get('data', b'').decode('utf-8', 'replace')
               and 'no file(s) to reconcile' not in r.get('data', b'').decode('utf-8', 'replace')
               and 'up-to-date' not in r.get('data', b'').decode('utf-8', 'replace') for r in rows):
            return None
        for r in rows:
            if r.get('code') != 'stat':
                continue
            rel = self._rel_depot(r.get('depotFile', ''))
            if rel is None and r.get('clientFile', '').startswith(str(self.root)):
                rel = os.path.relpath(r['clientFile'], self.root)
            if rel and rel != CONFIG:
                out[rel] = kinds.get(r.get('action', ''), 'M')
        for rel, action in self._opened().items():
            out[rel] = kinds.get(action, 'M')
        return out

    def in_progress(self):
        rows = [r for r in self.g('resolve', '-n', f'//{self.client}/...') if r.get('code') == 'stat']
        return 'resolve' if rows else None

    def _print(self, spec):
        rows = self.g('print', spec)
        if not rows or rows[0].get('code') != 'stat' or rows[0].get('action', '').endswith('delete'):
            return None
        return b''.join(r.get('data', b'') for r in rows[1:] if r.get('code') in ('text', 'binary', 'unicode',
                                                                                   'utf16', 'utf8'))

    def _base_show(self, path):
        return self._print(self._spec(path) + '#have')

    def _rev_show(self, rev, path):
        m = _REV.match(rev or '')
        return self._print(f'{self._spec(path)}@{m.group(1)}') if m else None

    def _server_files(self, a, b):
        ma, mb = _REV.match(a or ''), _REV.match(b or '')
        if not (ma and mb) or int(mb.group(1)) <= int(ma.group(1)):
            return []
        rows = self.g('files', f'{self.depot}/...@{int(ma.group(1)) + 1},@{mb.group(1)}')
        return sorted({rel for rel in (self._rel_depot(r.get('depotFile', '')) for r in rows
                                       if r.get('code') == 'stat') if rel})

    def _p4changes(self, spec, n=None):
        args = ['changes', '-l', '-s', 'submitted'] + (['-m', str(n)] if n else []) + [spec]
        return [r for r in self.g(*args) if r.get('code') == 'stat']

    def _server_log(self, n):
        base = _REV.match(self._base() or '')
        if not base or base.group(1) == '0':
            return []
        out = []
        for row in self._p4changes(f'{self.depot}/...@1,@{base.group(1)}', n):
            num = int(row['change'])
            desc = row.get('desc', '').strip()
            subject, _sep, body = desc.partition('\n')
            files = []
            for d in self.g('describe', '-s', str(num)):
                files += [d[k] for k in d if k.startswith('depotFile')]
            import time
            date = time.strftime('%Y-%m-%d', time.gmtime(int(row.get('time', '0') or 0)))
            rels = tuple(sorted(p for p in (self._rel_depot(f) for f in files) if p))
            out.append((f'@{num}', f'@{num}', date, (f'@{num - 1}',), subject, body.strip(), rels))
        return out

    def _server_parent(self, rev):
        m = _REV.match(rev or '')
        return f'@{int(m.group(1)) - 1}' if m and int(m.group(1)) > 0 else None

    def _remote_fetch(self, url, interactive):
        rows = self.g('changes', '-m1', '-s', 'submitted', f'{self.depot}/...')
        errs = [r for r in rows if r.get('code') == 'error']
        if errs:
            return Result(1, b'', errs[0].get('data', b'')), {}
        base = _REV.match(self._base() or '')
        b = int(base.group(1)) if base else 0
        tip = int(rows[0]['change']) if rows else 0
        if tip <= b:
            return Result(0, b'', b''), {'tip': f'@{b}', 'log': [], 'files': []}
        log = [[f'@{r["change"]}', r.get('desc', '').strip().split('\n')[0]]
               for r in reversed(self._p4changes(f'{self.depot}/...@{b + 1},@{tip}'))]
        return Result(0, b'', b''), {'tip': f'@{tip}', 'log': log,
                                     'files': self._server_files(f'@{b}', f'@{tip}')}

    def _pristine(self, paths):
        if not paths:
            return
        opened = self._opened()
        mods = self._modified() or {}
        back = [p for p in paths if p in opened]
        if back:
            self.p4('revert', *[escape(p) for p in back])
        for p in paths:
            if p in opened:
                if opened[p] in ('add', 'move/add', 'branch') and (self.root / p).exists():
                    (self.root / p).unlink()
                continue
            if mods.get(p) == 'A':
                if (self.root / p).exists() or (self.root / p).is_symlink():
                    (self.root / p).unlink()
            elif p in mods:
                self.p4('sync', '-f', f'{escape(p)}#have')

    def _update_to(self, rev):
        m = _REV.match(rev or '')
        r = self.p4('sync', f'//{self.client}/...' + (f'@{m.group(1)}' if m else '#head'))
        bad = [ln for ln in r.stdout.splitlines()
               if ln.startswith('error:') and 'up-to-date' not in ln and 'no such file' not in ln]
        bad += [ln for ln in r.stdout.splitlines() if "can't " in ln or 'must resolve' in ln]
        if bad:
            return Result(1, r.out, bad[0].encode())
        return Result(0, r.out, b'')

    def _forget(self, path):
        if path in self._opened():
            self.p4('revert', escape(path))

    def prepare_write(self, path):
        '''A read-only file (a workspace configsys didn't make: no `allwrite`) is opened for edit.'''
        from pathlib import Path
        p = Path(path)
        files = [p] if p.is_file() else [f for f in p.rglob('*') if f.is_file()] if p.is_dir() else []
        ro = [f for f in files if not os.access(f, os.W_OK)]
        if ro:
            self.p4('edit', *[escape(str(f.relative_to(self.root))) for f in ro])

    def _new_change(self, message):
        desc = '\n'.join('\t' + ln for ln in (message.splitlines() or ['configsys']))
        spec = f'Change: new\nClient: {self.client}\nStatus: new\nDescription:\n{desc}\n'
        r = self.p4('change', '-i', input=spec.encode('utf-8'))
        found = re.search(r'Change (\d+) created', r.stdout)
        return (found.group(1), r) if found else (None, r)

    def _publish(self, paths, message):
        num, r = self._new_change(message)
        if num is None:
            return Result(1, r.out, (r.stdout or 'could not make a changelist').encode())
        args = [escape(p) for p in paths]
        opened = self._opened()
        moved = [escape(p) for p in paths if p in opened]
        if moved:
            self.p4('reopen', '-c', num, *moved)
        rec = self.p4('reconcile', '-c', num, *args)
        if not self.ok(rec) and not all('no file(s) to reconcile' in ln or not ln.startswith('error:')
                                        for ln in rec.stdout.splitlines()):
            self.p4('revert', '-k', '-c', num, f'//{self.client}/...')
            self.p4('change', '-d', num)
            return Result(1, rec.out, rec.stdout.encode())
        sub = self.p4('submit', '-c', num)
        if not self.ok(sub):
            self.p4('revert', '-k', '-c', num, f'//{self.client}/...')
            self.p4('change', '-d', num)
            return Result(1, sub.out, sub.stdout.encode())
        return Result(0, sub.out, b'')

    # -- committing: who you are -----------------------------------------------------------------

    def has_identity(self):
        return self.ok(self.p4('login', '-s'))

    def identity_how(self):
        return '`p4 set P4USER=<you>`, then `p4 login`'

    # -- the words -------------------------------------------------------------------------------

    def abort_hint(self, busy):
        return f'`p4 resolve` (or `p4 revert`) the files waiting in {self.root}'

    def finish_by_hand(self, branch):
        files = ' '.join(shlex.quote(p) for p in self._outgoing_paths()[:8])
        return (f'`p4 sync` in {self.root}, then `p4 reconcile {files}` and `p4 submit`, and remove '
                f'{self.store.dir} once it is in')


class P4Sync(VcsSync):
    '''The sync half of Perforce: the client made and synced through the runner.'''

    vcs_class = P4
    build_refusal = ("configsys doesn't build from a Perforce depot (each build tree would need a client "
                     "of its own on every machine)")

    @property
    def dq(self):
        return shlex.quote(str(self.root))

    @staticmethod
    def noninteractive_env():
        return _env()

    def _repo(self):
        return P4(self.root)

    def _p4(self, args, repo=None, **kw):
        repo = repo or self._repo()
        return self.runner.run(f'cd {self.dq} && {shlex.quote(exe("p4"))} -s -p {shlex.quote(repo.port)} '
                               f'-c {shlex.quote(repo.client)} {args}', env=kw.pop('env', None) or _env(), **kw)

    @staticmethod
    def refusal(dest):
        '''Why a new Perforce workspace can't be made here, else None.'''
        if (dest / CONFIG).exists():
            return None
        if not _MACHINE[0]:
            return ('Perforce needs this machine\'s name for its client (two machines left at the default '
                    'would share one) — name it with `configsys machine use <name>`')
        return None

    def clone(self, url, env=None):
        port, depot = parse_source(url)
        machine = _MACHINE[0]
        if not depot or not machine:
            return self.runner.run('echo "configsys: a Perforce source is p4:<P4PORT>//<depot path>, and '
                                   'this machine needs a name (machine:)" >&2; false', capture=False)
        client = client_name(self.root.name, machine)
        spec = (f'Client: {client}\nRoot: {self.root}\nHost: {socket.gethostname()}\n'
                f'Options: allwrite noclobber nocompress unlocked nomodtime rmdir\nLineEnd: local\n'
                f'Description:\n\tMade by configsys for the {self.root.name} plugin on {machine}.\n'
                f'View:\n\t"{depot}/..." "//{client}/..."\n')
        p4 = shlex.quote(exe('p4'))
        q = shlex.quote
        return self.runner.run(
            f'mkdir -p {self.dq} && printf %s {q(spec)} | {p4} -q -p {q(port)} client -i && '
            f'printf %s {q(config_text(port, client, depot, True))} > {q(str(self.root / CONFIG))} && '
            f'cd {self.dq} && {p4} -q -p {q(port)} -c {q(client)} sync -q && '
            f'echo "  configsys created the Perforce client {client} (removed with the plugin)"',
            capture=False, env=env or _env())

    def update(self, env=None):
        return None                                    # a p4 sync moves the files: checkout does it

    def forget(self):
        '''Before the checkout is deleted: drop the client, when configsys made it.'''
        repo = self._repo()
        if not repo.conf.get('created') or not repo.client:
            return None
        self._p4(f'revert -k {shlex.quote("//" + repo.client + "/...")}', repo, capture=True)
        return self.runner.run(f'{shlex.quote(exe("p4"))} -s -p {shlex.quote(repo.port)} client -d '
                               f'{shlex.quote(repo.client)}', capture=True, env=_env())

    def push_url(self):
        return self._repo().push_url()

    def set_push_url(self, url):
        return None

    def set_origin_hint(self, url):
        return f'edit P4PORT in {self.root / CONFIG} and the View of client {self._repo().client}'

    def set_origin(self, url):
        '''Point the workspace at `url`: its server in `.p4config`, its client's view at the depot path.'''
        repo = self._repo()
        port, depot = parse_source(url)
        if getattr(self.runner, 'pretend', False):
            return self.runner.run(f'# point {self.dq} at {shlex.quote(url)}', capture=True)
        if depot != repo.depot:
            spec = run(repo._argv('client', '-o'), env=_env()).stdout
            spec = re.sub(r'(?ms)^View:\n.*', f'View:\n\t"{depot}/..." "//{repo.client}/..."\n', spec)
            r = run([exe('p4'), '-s', '-p', port, '-c', repo.client, 'client', '-i'], env=_env(),
                    input=spec.encode('utf-8'))
            if not repo.ok(r):
                return r
        (self.root / CONFIG).write_text(config_text(port, repo.client, depot, repo.conf.get('created')),
                                        encoding='utf-8')
        return Result(0, b'', b'')

    def default_branch(self):
        return ''

    def follows_branch(self, ref):
        return not ref

    def sync_target(self, ref, follow_default):
        if not ref:
            return '#head'
        return f'@{ref.lstrip("@")}'

    def unsigned_commits(self, since, target):
        '''Perforce has no signatures configsys can check: whatever would come in is unsigned.'''
        return [f'{target} (Perforce changes carry no signature configsys can check)'] if target else []

    def checkout(self, ref, *, follow_default=False):
        '''Sync the workspace to `ref` — none: the newest change; `@N` / `N`: that change; a label —
        never over local work: held changes -> 'ahead' / 'diverged', your own edits to a file the sync
        would change -> 'kept'.'''
        target = self.sync_target(ref, follow_default)
        repo = self._repo()
        spec = shlex.quote(f'//{repo.client}/...{target}')
        if getattr(self.runner, 'pretend', False):
            self._p4(f'sync {spec}', repo, capture=True)
            return 'ok'
        r, info = repo._remote_fetch('', False)
        incoming = set(info.get('files') or ()) if r.ok else set()
        pinned = bool(ref)
        if not pinned and not repo.store.empty():
            return 'diverged' if incoming else 'ahead'
        dirty = repo.dirty() or set()
        if dirty and (pinned or dirty & incoming):
            return 'kept'
        if not pinned and not incoming:
            return 'ok'
        if pinned:
            r = self._p4(f'sync {spec}', repo, capture=True)
            bad = r is None or not r.ok or any(
                ln.startswith('error:') and 'up-to-date' not in ln or "can't " in ln
                for ln in (r.stdout or '').splitlines())
            return 'failed' if bad else 'ok'
        return 'ok' if repo._update_to('').ok else 'failed'

    def remote_tags(self, url, env=None):
        port, depot = parse_source(url)
        r = self.runner.run(f'{shlex.quote(exe("p4"))} -p {shlex.quote(port)} labels '
                            f'{shlex.quote(depot + "/...")}', capture=True, env=env or _env())
        if r is None or not r.ok or getattr(r, 'pretended', False):
            return None
        return [ln.split()[1] for ln in (r.stdout or '').splitlines() if ln.startswith('Label ')]

    def remote_branches(self, url, env=None):
        return set()

    def fetch_rev(self, url, ref, env=None, *, cache=False):
        if ref:
            return None
        r, info = self._repo()._remote_fetch(url, False)
        return info.get('tip') if r.ok else None


P4.sync_class = P4Sync
