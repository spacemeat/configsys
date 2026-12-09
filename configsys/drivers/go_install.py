'''go_install.py — the go-install driver: Go tools via `go install <pkg>@<ver>`.

User-space (binaries land in GOBIN, else GOPATH/bin, default ~/go/bin — Driver._gobin), no sudo. Go keeps no registry
of installed tools, so version state is read back from the binary itself with
`go version -m <bin>` (the embedded module version); uninstall is just removing the
binary. No native lock, so lock intent lives in the ledger.

The route `name` is the module PATH (e.g. github.com/x/y/cmd/z); the installed
binary is its last path segment (a major-version suffix dropped: …/foo/v2 installs `foo`). A `version:` spec pins it; otherwise @latest. The
go tool is the driver `requires: go`, satisfied by the `go` toolchain component.

`checkout: true` (binding field): build from a CHECKOUT of the module instead of
`go install <pkg>@<ver>`. `go install pkg@version` refuses a module whose go.mod carries
`replace` directives ("must not contain directives that would cause it to be interpreted
differently than if it were the main module"); built inside its own checkout the module
IS the main module, so they apply. The version is still the proxy's (@latest, or the
`version:` spec): a pseudo-version checks out its commit, a release its `v` tag. Go
(>= 1.24) stamps the main module's version from VCS, so the binary reports the same
pseudo-version the proxy does and get_version / get_latest compare as usual. `name:`
must be the module root (the main package at its top); `repo:` overrides the clone URL
(default https://<name>), and `vcs:` (or the URL's scheme — vcs.upstream) names its system: git
(default), hg, fossil or svn, the ones Go stamps. The tool is a requirement: give the binding
`requires: git` (or `mercurial`, …; `check` warns when it's missing).
'''

import re
import shlex

from .. import vcs
from ..runner import Result
from ._module import ModuleDriver

_GOBIN = '~/go/bin'                       # the default GOBIN, when nothing else says (no `paths`)

# a Go pseudo-version's trailing `<yyyymmddhhmmss>-<12-hex commit>` (v0.0.0-20261020010606-2c8d24d94015)
_PSEUDO_RE = re.compile(r'\d{14}-([0-9a-f]{12})$')


class GoInstall(ModuleDriver):
    name = 'go-install'
    TOOL = 'go'
    LIST_CMD = '{tool} version -m {gobin}'
    BIN_DIR = _GOBIN

    def tool(self, rc=None):
        # Prefer a configsys-managed Go toolchain (the `go` tarball, under $CONFIGSYS_SDK_DIR/go at
        # either scope — Driver._go_sdk_bindirs) over a system `go`. The non-interactive runner shell
        # doesn't source the PATH glue, so a bare `go install` would run an old /usr/bin/go and choke
        # on a modern module's go.mod ("invalid go version '1.25.0'"). If no tarball go is installed,
        # the dirs simply don't exist and PATH falls through to the system go. The READS (`go version
        # -m`) need it too: with go ONLY from the tarball (a go>=X floor's advice), a bare `go` isn't
        # found and every go-installed tool read "not installed".
        return f'PATH="{":".join(self._go_sdk_bindirs())}:$PATH" go'

    def _gobin_sh(self):
        '''The GOBIN dir as shell text: `~/go/bin` for the unresolved default, else quoted.'''
        gobin = self._gobin()
        return shlex.quote(str(gobin)) if gobin is not None else _GOBIN

    def installed_index(self):
        r = self.runner.run(self.LIST_CMD.format(tool=self.tool(), gobin=self._gobin_sh()))
        if not r.ok:
            return None
        return self.parse_list(r.stdout or '')

    @staticmethod
    def module(rc):
        # the module path, sans any @version the user wrote — also the index key: installed_index is
        # keyed by each binary's embedded install `path`
        return rc.name.split('@', 1)[0]

    _path = module

    def _bin(self, rc):
        # installed binary = last path segment, a major-version suffix dropped (…/foo/v2 -> foo)
        return re.sub(r'/v\d+$', '', self._path(rc)).rsplit('/', 1)[-1]

    def _at(self, rc, version=None):
        v = version or self.resolve_version(rc) or 'latest'
        return f'{self._path(rc)}@{v}'

    # -- read -------------------------------------------------------------

    def parse_list(self, stdout):
        '''{module-path: version} from ONE `go version -m <GOBIN>` over every installed binary — the
        base batch_index enumerates once instead of a `go version -m <bin>` call per tool during
        inspect. Go keeps no registry, so this reads each binary's embedded module info: a block
        headed by "<bin>: goX.Y" carries `\tpath\t<pkg>` (the install path = index_key) and
        `\tmod\t<module>\t<version>`.'''
        idx = {}
        path = None
        for line in stdout.splitlines():
            if line and line == line.lstrip():
                path = None                           # a new "<bin>: goX.Y" header — reset the block
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[0] == 'path':
                path = parts[1]
            elif len(parts) >= 3 and parts[0] == 'mod' and path is not None:
                idx[path] = parts[2].lstrip('v')      # key by the install path, matching index_key
        return idx

    def get_version(self, rc):
        ver, hit = self.batched_version(rc)          # answer from the one `go version -m` when batched
        if hit:
            return ver
        r = self.runner.run(f'{self.tool()} version -m {self._gobin_sh()}/{shlex.quote(self._bin(rc))}')
        if not r.ok or not r.stdout:
            return None
        # a `mod\t<module>\t<version>` line carries the module's version
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[0] == 'mod':
                return parts[2].lstrip('v')
        return None

    def get_latest(self, rc):
        '''What `go install …@latest` would install: an explicit `version:` spec wins, else the Go
        module proxy's @latest for this package's module (cached like any discovered version).'''
        if self._disco_spec(rc):
            return self.resolve_version(rc)
        from .. import versions
        return versions.discover({'goproxy': self._path(rc)}, self.paths, offline=self._offline())

    def _fresh_latest(self, rc):
        '''@latest asked of the proxy NOW (not the cached discovery) — what `go install …@latest`
        would fetch, so a checkout upgrade never rebuilds a stale cached version.'''
        if self._disco_spec(rc):
            return self.resolve_version(rc, refresh=not self._offline())
        from .. import versions
        return versions.discover({'goproxy': self._path(rc)}, self.paths,
                                 refresh=not self._offline(), offline=self._offline())

    # -- mutate -----------------------------------------------------------

    def _go_install(self, spec):
        # run `go install` with a configsys-managed go (if any) ahead of the system one on PATH
        return self.runner.run(f'{self.tool()} install {shlex.quote(spec)}',
                               capture=False)

    @staticmethod
    def _checkout(rc):
        '''`checkout:` as a boolean — route values arrive as strings ('true'), so `checkout: false` must
        not read as set.'''
        v = rc.fields.get('checkout')
        return v is True or str(v).strip().lower() in ('true', 'yes', 'on', '1')

    def _checkout_install(self, rc, version):
        '''`checkout: true`: clone the module, check out `version` (a pseudo-version's commit, else
        the `v` tag), and `go install .` inside it — see the module docstring. The clone lives in a
        mktemp dir, removed afterwards whatever the outcome.'''
        if not version:
            return Result.fail(f'{rc.comp}: no version to build — the Go module proxy lookup for '
                               f'{self._path(rc)}@latest failed (offline?)')
        name, url = vcs.upstream(rc.fields.get('repo') or f'https://{self._path(rc)}', rc.fields.get('vcs'))
        why = vcs.build_refusal(name, go=True)
        if why:
            return Result.fail(f'{rc.comp}: {why}')
        sync = vcs.BACKENDS[name].sync_class
        version = str(version)
        m = _PSEUDO_RE.search(version)
        ref = sync.go_ref(m.group(1)) if m else ('v' + version.lstrip('v'))
        checkout = '"$tmp/src"'
        cmd = (f'tmp=$(mktemp -d) || exit 1; '
               f'{sync.sh_temp_checkout(url, checkout, ref)} && '
               f'( cd "$tmp/src" && {self.tool()} install . ); '
               f'rc=$?; rm -rf "$tmp"; exit $rc')
        return self.runner.run(cmd, capture=False)

    def install(self, rc):
        if self._checkout(rc):
            return self._checkout_install(rc, self._fresh_latest(rc))
        return self._go_install(self._at(rc))

    def uninstall(self, rc):
        return self.runner.run(f'rm -f {self._gobin_sh()}/{shlex.quote(self._bin(rc))}', capture=False)

    def upgrade(self, rc):
        if self._checkout(rc):
            return self._checkout_install(rc, self._fresh_latest(rc))
        # a route `version:` spec is honored, as install does (drivers-lang-21) — asked fresh; with
        # none, `@latest` IS the proxy's latest
        return self._go_install(self._at(rc, self._fresh_latest(rc) if self._disco_spec(rc) else None))

    def set_version(self, rc, version):
        if self._checkout(rc):
            return self._checkout_install(rc, version)
        return self._go_install(self._at(rc, version))

    def location(self, rc):
        gobin = self._gobin()
        return self.display_path(gobin) if gobin is not None else _GOBIN
