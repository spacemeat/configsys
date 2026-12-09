'''base.py — the version-control backend contract (docs/plugins.md §8a; the plan's history:
docs/done/vcs-backends-plan.md).

Every version-control operation configsys performs goes through a backend: one class per system
(git, Mercurial, Jujutsu, Fossil, Subversion, CVS and Perforce in core; a trusted code plugin adds
another with `register_vcs`). A backend has two halves, so a caller depends only on the half it
needs:

  * `Vcs` — the REPOSITORY half, bound to a checkout at `root`: what configsys reads and commits in
    the primary (status, branch, ahead/behind, commit exactly these paths, identity, what deleting the
    checkout would lose) and what a review reads. It runs the tool DIRECTLY (argv lists, never a
    shell; an env scrubbed of whatever could point the tool at another repository) and is never used
    under --pretend — the journal and the push flow already stop there.
  * `VcsSync` — the SYNC half, bound to a checkout at `root` and a runner: cloning, updating and
    checking out a ref for a plugin sync, reading a remote's refs, the review cache — every write
    through `runner.run`, so --pretend echoes it. Its classmethods build the SHELL fragments an
    upstream build (the source / go-install / aur drivers) splices into its one script.

`capabilities` says which features the system can back, so a caller asks before offering one and
says plainly when the primary's system can't (fail closed where it guards trust — a system that
can't verify signatures never passes `primary-verify: signed`).

`SYSTEMS` describes every system configsys knows by sight — its tool, the catalog component that
installs it, the entries that mark its checkouts, the URL schemes that name it — whether or not a
backend drives it yet (`vcs.BACKENDS`). So an hg checkout reads as "Mercurial, which configsys can't
drive yet", never as "not a checkout". Which system a repo uses (docs/done/vcs-backends-plan.md,
decisions 4–5):

  * an existing checkout — read from disk (`present`); two at once (jj colocated with `.git`) are
    settled by `vcs-preference:` (`detect`);
  * a source not cloned yet — an explicit `vcs:` on its plugins entry, else a scheme that names a
    system (`hg+https://…`, `svn://…`, `:pserver:…`), else a local path's checkout, else a git-hosted
    address (`github:`, `git@host:`, `….git`) goes to the first system in the preference that speaks
    git, else the first in the preference (`for_source`). Automatic choices only pick a system a
    backend drives; an explicit one that isn't driven yet is reported as such (`unsupported`).

THE FROZEN PLUGIN SURFACE (docs/plugins.md §7b; pinned by test/test_abi_surface.py). A code plugin
subclasses `Vcs` and `VcsSync` and registers the pair with `register_vcs` (configsys.plugins
re-exports `Vcs`, `VcsSync`, `Combine` and `register_vcs`). Promised members, within ABI 1:

  * `Vcs` class attributes: name, label, tool, component, markers, url_prefixes, speaks_git,
    capabilities, sync_class; the capability names LOCAL_COMMITS, BRANCHES, SIGNATURES, MERGE_TOOL,
    HISTORY, REVIEW_DIFF, UNDO_AFTER_PUSH. `Vcs.REQUIRED` lists the methods a backend must
    implement (branch, head, has_ref, ahead_behind, dirty, ignored, incoming, in_progress,
    push_url, unshared_work, has_identity, commit_paths, fetch, tracking, count_head, local_ids,
    log_entries, log_lines, outgoing_files, added_files, show, resolve, merge_base, count_between,
    diff, untracked, local_only_lines, switch_branch, detach, push, reset_keep, drop_head, revert,
    combine, discard, abort_hint, identity_how, reset_hint, finish_by_hand); the optional ones with
    a working default: available, holds, can, sync, remote_default_branch, staged, set_upstream,
    recover_hint, prepare_write, head_signed, signatures, signature_hint, diff_of,
    revert_by_merge.
  * `VcsSync`: vcs_class; `VcsSync.REQUIRED` (clone, update, checkout, set_origin,
    set_origin_hint, remote_tags, remote_branches, default_branch, follows_branch, sync_target,
    fetch_rev); optional: refusal, forget, noninteractive_env, unsigned_commits (default: fail
    closed — everything unsigned), push_url, set_push_url, ensure_branch, init_commit (a system
    with LOCAL_COMMITS implements it: `plugin init`), here_rev, remote_refs_need_checkout,
    default_branch_names; the build half — builds, go_builds, build_refusal, BUILD_METHODS
    (sh_is_tree, sh_tree_clean, sh_build_acquire, sh_temp_checkout, required when `builds`),
    go_ref, tree_moved.
  * `Combine` (what `Vcs.combine` returns): set_aside, replay, type_renames, type_kinds,
    keep_type, stage, take, write, mark, finish, restore, bring_back, cleanup.
  * helpers a backend may call: Result, run, err, exe, keep_re, is_bytecode.

Underscore members stay internal. A new promise about an existing member needs no ABI bump.
'''

import os
import shutil
from dataclasses import dataclass
from pathlib import Path


# What a backend can back (Vcs.capabilities)
LOCAL_COMMITS = 'local-commits'      # commit without the network; publish later (else: held changes)
BRANCHES = 'branches'                # a checkout follows a named branch
SIGNATURES = 'signatures'            # verify a commit's signature (primary-verify / primary-trust: signed)
MERGE_TOOL = 'merge-tool'            # a per-command merge hook the structural .hu merge plugs into
HISTORY = 'history'                  # repository-wide history (plugin log)
REVIEW_DIFF = 'review-diff'          # a diff between two revisions without a checkout (plugin diff)
UNDO_AFTER_PUSH = 'undo-after-push'  # undo a change already published

CAPABILITIES = frozenset({LOCAL_COMMITS, BRANCHES, SIGNATURES, MERGE_TOOL, HISTORY, REVIEW_DIFF,
                          UNDO_AFTER_PUSH})


@dataclass(frozen=True)
class System:
    '''One version-control system as configsys knows it by sight (no backend needed).'''
    name: str                 # the `vcs:` value
    label: str                # what people call it
    tool: str                 # its executable
    component: str            # the catalog component that installs the tool
    markers: tuple            # entries in a checkout's root that say this system drives it
    native: tuple = ()        # URL prefixes the tool itself takes (kept as they are)
    speaks_git: bool = False  # can clone and push a git remote (jj)

    def explicit(self, source):
        '''`source` written as `<name>+<url>` (`hg+https://…`)?'''
        return source.startswith(self.name + '+') and '://' in source

    def names(self, source):
        return self.explicit(source) or source.startswith(self.native)

    def tool_url(self, source):
        '''The URL the tool is handed: an explicit `<name>+` prefix dropped unless the tool takes it
        itself (`svn+ssh://`).'''
        if self.explicit(source) and not source.startswith(self.native):
            return source[len(self.name) + 1:]
        return source

    def executable(self):
        '''Where the tool is: on PATH, else in Homebrew's bin, else where configsys's own install of
        its component put it (`<app dir>/<component>[/bin]` — a release tarball isn't on PATH until
        your shell's glue runs). None when it's nowhere.'''
        found = shutil.which(self.tool)
        if found:
            return found
        dirs = []
        try:
            from ..drivers.brew import brew_prefix
            prefix = brew_prefix(_TOOL_HOME[0])
            if prefix:
                dirs.append(Path(prefix) / 'bin')
        except Exception:                              # noqa: BLE001 — no brew driver: no brew dir
            pass
        if _TOOL_HOME[1]:
            dirs += [Path(_TOOL_HOME[1]) / self.component, Path(_TOOL_HOME[1]) / self.component / 'bin']
        for d in dirs:
            cand = d / self.tool
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        return None

    def installed(self):
        return self.executable() is not None

    def missing(self):
        '''One sentence when the tool can't be found (naming the component that installs it), else None.'''
        if self.installed():
            return None
        return (f"{self.label} (`{self.tool}`) isn't installed — `configsys install {self.component}`, "
                f'or install it any way you like')

    def holds(self, root):
        root = Path(root)
        marks = self.markers
        if self.name == 'p4' and os.environ.get('P4CONFIG'):
            marks = marks + (os.environ['P4CONFIG'],)    # p4 names a workspace by its config file
        return any((root / m).exists() for m in marks)


SYSTEMS = {s.name: s for s in (
    System('git', 'git', 'git', 'git', ('.git',), ('git://',)),
    System('jj', 'Jujutsu', 'jj', 'jujutsu', ('.jj',), (), speaks_git=True),
    System('hg', 'Mercurial', 'hg', 'mercurial', ('.hg',)),
    System('fossil', 'Fossil', 'fossil', 'fossil', ('.fslckout', '_FOSSIL_')),
    System('svn', 'Subversion', 'svn', 'subversion', ('.svn',), ('svn://', 'svn+ssh://')),
    System('p4', 'Perforce', 'p4', 'perforce', ('.p4config',), ('p4:',)),
    System('cvs', 'CVS', 'cvs', 'cvs', ('CVS',), (':pserver:', ':ext:', ':local:', ':gserver:')),
)}
DEFAULT_PREFERENCE = ('git', 'jj', 'hg', 'fossil', 'svn', 'p4', 'cvs')


_PREFERENCE = [None]                                   # the loaded config's vcs-preference:
_TOOL_HOME = [None, None]                              # (configsys's home, its app dir), from Context


def use_tool_dirs(home, app_dir):
    '''Where `System.executable` looks past PATH: configsys's home (for `~/.linuxbrew`) and its app
    dir (set when the config loads).'''
    _TOOL_HOME[:] = [home, app_dir]


def exe(name):
    '''The command to run system `name`'s tool by: its full path when it isn't on PATH.'''
    s = SYSTEMS[name]
    return s.executable() or s.tool


def use_preference(preference):
    '''The `vcs-preference:` every lookup not handed one uses (set when the config loads), so a
    colocated checkout (jj over git) reads as the same system everywhere.'''
    _PREFERENCE[0] = list(preference) if preference else None


_REGISTERED = []                                       # systems a plugin added (register_vcs), in order


def known():
    '''Every system configsys knows, in the default order: core's, then the registered ones.'''
    return list(DEFAULT_PREFERENCE) + [n for n in _REGISTERED if n not in DEFAULT_PREFERENCE]


def preference_order(preference=None):
    '''Every known system, `preference` (else the loaded config's) first (unknown names skipped),
    then the default order.'''
    if preference is None:
        preference = _PREFERENCE[0]
    seen = []
    for n in list(preference or ()) + known():
        if n in SYSTEMS and n not in seen:
            seen.append(n)
    return seen


def unknown_preferences(preference):
    '''The names in a `vcs-preference:` list configsys doesn't know.'''
    return [str(n) for n in (preference or ()) if n not in SYSTEMS]


def driven(name):
    from . import BACKENDS
    return name in BACKENDS


def present(root):
    '''The systems whose markers are in the checkout at `root`, in the default order.'''
    return [n for n in known() if SYSTEMS[n].holds(root)]


def detect(root, preference=None):
    '''The system driving the checkout at `root`, or None. Two at once (jj colocated with git, hg-git)
    -> the first in `preference` that a backend drives; else the first present.'''
    here = present(root)
    if len(here) < 2:
        return here[0] if here else None
    for n in preference_order(preference):
        if n in here and driven(n):
            return n
    return [n for n in preference_order(preference) if n in here][0]


def _git_hosted(source):
    return (source.startswith(('github:', 'gitlab:', 'git@', 'git://'))
            or source.rstrip('/').endswith('.git'))


def _fossil_file(path):
    '''Is `path` a Fossil repository file (an SQLite database holding Fossil's tables)?'''
    import sqlite3
    from urllib.parse import quote
    try:
        with open(path, 'rb') as f:
            if f.read(16) != b'SQLite format 3\0':
                return False
        db = sqlite3.connect(f'file:{quote(str(path))}?mode=ro&immutable=1', uri=True)
        try:
            names = {r[0] for r in db.execute("select name from sqlite_master where type = 'table'")}
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        return False
    return {'blob', 'delta', 'rcvfrom', 'plink'} <= names


def for_source(source, declared=None, preference=None, local_path=None):
    '''(system name, how it was decided) for a source not cloned yet (or being re-cloned). `declared`
    is the plugins entry's `vcs:`; `local_path` the directory a local-path source names. `how` is
    'declared' | 'scheme' | 'checkout' | 'git-hosted' | 'preference'.'''
    if declared:
        return str(declared), 'declared'
    for n in known():
        if SYSTEMS[n].names(source):
            return n, 'scheme'
    if local_path is not None:
        found = detect(local_path, preference)
        if found:
            return found, 'checkout'
        if _fossil_file(local_path):
            return 'fossil', 'checkout'                # a Fossil repository is one file
    order = [n for n in preference_order(preference) if driven(n)] or ['git']
    if _git_hosted(source):
        return next((n for n in order if n == 'git' or SYSTEMS[n].speaks_git), 'git'), 'git-hosted'
    return order[0], 'preference'


def keep_re(keep):
    '''A `keep` glob as an extended regex matching a status line whose path ends in such a name
    (for tools whose status output can't exclude it themselves: `? .configsys-x`, `?   /t/.configsys-x`).'''
    out = ''.join('[^/]*' if c == '*' else '[^/]' if c == '?' else
                  ('\\' + c if c in '.^$+(){}[]|\\' else c) for c in keep)
    return f'(^|[/[:space:]]){out}$'


def upstream(url, declared=None):
    '''(system name, the URL its tool is handed) for an upstream a build fetches (a source binding's
    `repo:`, a go-install checkout's): an explicit `vcs:` (`declared`), else the URL's own scheme
    (`hg+https://…`, `svn://…`, `:pserver:…`), else git. Route data is portable, so a machine's
    `vcs-preference:` never changes how an upstream is fetched (unlike a plugin source).'''
    url = str(url)
    name = str(declared) if declared else next(
        (n for n in known() if SYSTEMS[n].names(url)), 'git')
    system = SYSTEMS.get(name)
    return name, (system.tool_url(url) if system else url)


def build_refusal(name, *, go=False):
    '''One sentence when an upstream build can't fetch with system `name` (unknown, no backend, or a
    backend that doesn't build — `go`: a go-install checkout, which Go's own version stamping must
    understand too), else None.'''
    why = unsupported(name)
    if why:
        return why
    from . import BACKENDS
    sync = BACKENDS[name].sync_class
    if not sync.builds:
        return sync.build_refusal
    if go and not sync.go_builds:
        return f'Go builds no module from a {SYSTEMS[name].label} repository'
    return None


def unsupported(name):
    '''One sentence when configsys can't drive `name` (unknown, or no backend yet), else None.'''
    if name not in SYSTEMS:
        return f"`vcs: {name}` isn't a version-control system configsys knows ({', '.join(SYSTEMS)})"
    if not driven(name):
        return f"configsys can't drive {SYSTEMS[name].label} repositories yet"
    return None


class Result:
    '''One run of a version-control tool: `out` is the raw bytes; `stdout` decodes them losslessly
    (surrogateescape, so a non-UTF-8 name round-trips through `os.fsencode`).'''

    def __init__(self, returncode, out, err):
        self.returncode, self.out = returncode, out or b''
        self.stdout = self.out.decode('utf-8', 'surrogateescape')
        self.stderr = (err or b'').decode('utf-8', 'replace')

    @property
    def ok(self):
        return self.returncode == 0


def err(r, most=160):
    '''What a failed run said, trimmed for a one-line note.'''
    return ((r.stderr or r.stdout or '') if r is not None else '').strip()[:most]


def is_bytecode(path):
    '''A status path (bytes) that is Python bytecode: under a `__pycache__/` dir, or *.pyc —
    importing a code plugin can leave some, and it is nobody's work.'''
    return path.endswith(b'.pyc') or b'__pycache__' in path.rstrip(b'/').split(b'/')


def run(argv, *, cwd=None, env=None, input=None):
    '''Run a tool directly (argv, never a shell) -> Result. stdin is closed unless `input` is given.'''
    import subprocess
    try:
        cp = subprocess.run(argv, input=input, capture_output=True, env=env, cwd=cwd,
                            stdin=subprocess.DEVNULL if input is None else None)
    except OSError as e:                               # the tool vanished: a failed run, never a crash
        return Result(127, b'', str(e).encode())
    return Result(cp.returncode, cp.stdout, cp.stderr)


class Combine:
    '''One combine of the primary's own changes with what its remote brought in (`plugin push`), as a
    backend runs it — `primarygit._combine` drives it and asks the questions. The steps, in order:
    `set_aside()` your uncommitted edits; `replay()`; for each conflicted path `stage(n, path)` (1 the
    common base, 2 this machine's, 3 the other machine's) and one of `take` / `write` / `mark`; then
    `finish(message)`; on any way out that isn't a combined result `restore(head)`; always
    `bring_back()` the edits and `cleanup()`. `notes` is the file the structural `.hu` merge appends
    what's worth telling you to (primarygit._driver_notes reads it).'''

    def __init__(self, repo, upstream):
        self.repo, self.upstream = repo, upstream
        self.notes = None

    def set_aside(self):
        '''Put your uncommitted edits aside. False = couldn't (nothing was combined).'''
        return True

    def replay(self):
        '''Combine. -> (status, conflicted paths, what the tool said): 'clean' (combined, nothing more
        to do), 'conflicts' (a combine in progress: settle each path, then finish — the list may be
        empty), 'failed' (nothing combined; the caller restores).'''
        raise NotImplementedError

    def type_renames(self, conflicted):
        '''{parked name: path} for paths whose TYPE differs between the sides (git only), else {}.'''
        return {}

    def type_kinds(self, path, twin):
        '''(base kind, mine kind, theirs kind) of a type-change pair, or None.'''
        return None

    def keep_type(self, path, twin, side):
        return False

    def stage(self, n, path):
        '''The bytes of conflicted `path` on side `n` (1 base, 2 mine, 3 theirs), or None (absent).'''
        raise NotImplementedError

    def take(self, path, side):
        '''Settle `path` toward `side` ('ours' | 'theirs'): changes that don't overlap come from both
        sides; where they overlap, `side` wins; a side that deleted it deletes it.'''
        raise NotImplementedError

    def write(self, path, data):
        '''Settle `path` as exactly `data` (bytes).'''
        raise NotImplementedError

    def mark(self, path):
        '''`path` was settled by hand (edited in place): take it as it is now.'''
        raise NotImplementedError

    def finish(self, message):
        '''Record the combined result. -> Result.'''
        raise NotImplementedError

    def restore(self, head):
        '''Undo whatever the combine did: no half-done operation left, the checkout back at `head`.'''
        raise NotImplementedError

    def bring_back(self):
        '''Bring the set-aside edits back. None when they're back (or there were none), else where they
        are kept and the command that brings them back ("in git's stash — `git -C … stash pop`").'''
        return None

    def cleanup(self):
        pass


class Vcs:
    '''The repository half of one version-control system, bound to the checkout at `root`.'''

    name = ''                 # the `vcs:` value (`git`)
    label = ''                # what people call it (`git`, `Mercurial`)
    tool = ''                 # the executable (`git`)
    component = ''            # the catalog component that installs it (`git`, `mercurial`)
    markers = ()              # entries in a checkout's root that say this system drives it
    url_prefixes = ()         # URL prefixes its tool takes as they are (`svn://`) — a registered system's
    speaks_git = False        # it clones and pushes a git remote (jj) — a registered system's
    capabilities = frozenset()
    sync_class = None         # this system's VcsSync

    REQUIRED = ('branch', 'head', 'has_ref', 'ahead_behind', 'dirty', 'ignored', 'incoming',
                'in_progress', 'push_url', 'unshared_work', 'has_identity', 'commit_paths', 'fetch',
                'tracking', 'count_head', 'local_ids', 'log_entries', 'log_lines', 'outgoing_files',
                'added_files', 'show', 'resolve', 'merge_base', 'count_between', 'diff', 'untracked',
                'local_only_lines', 'switch_branch', 'detach', 'push', 'reset_keep', 'drop_head',
                'revert', 'combine', 'discard', 'abort_hint', 'identity_how', 'reset_hint',
                'finish_by_hand')

    def __init__(self, root):
        self.root = Path(root)

    # -- the system ------------------------------------------------------------

    @classmethod
    def available(cls):
        '''Is the tool on PATH? (configsys uses whatever is installed; it need not be a component.)'''
        return shutil.which(cls.tool) is not None

    @classmethod
    def holds(cls, root):
        '''Does this system drive the checkout at `root`?'''
        return any((Path(root) / m).exists() for m in cls.markers)

    @classmethod
    def can(cls, capability):
        return capability in cls.capabilities

    def sync(self, runner):
        '''This checkout's sync half, through `runner`.'''
        return self.sync_class(self.root, runner)

    # -- reading the checkout ----------------------------------------------------

    def branch(self):
        '''The branch the checkout follows, or '' (detached / no branches).'''
        raise NotImplementedError

    def head(self):
        '''The current revision's id, or ''.'''
        raise NotImplementedError

    def has_ref(self, ref):
        raise NotImplementedError

    def ahead_behind(self, upstream):
        '''(changes here not on `upstream`, changes on `upstream` not here); (0, 0) if unknown.'''
        raise NotImplementedError

    def dirty(self):
        '''The set of repo-relative paths with uncommitted changes, or None when it can't tell.'''
        raise NotImplementedError

    def ignored(self):
        '''The set of ignored, untracked paths.'''
        raise NotImplementedError

    def incoming(self, upstream):
        '''The paths `upstream` changed since it and the checkout diverged.'''
        raise NotImplementedError

    def in_progress(self):
        '''The name of an unfinished multi-step operation (merge, rebase, …), else None.'''
        raise NotImplementedError

    def push_url(self):
        '''Where a push goes, or ''.'''
        raise NotImplementedError

    def unshared_work(self):
        '''Lines naming what exists only in this checkout beyond uncommitted edits (commits no remote
        has, stashes, no remote at all) — `primarygit.local_work`'s system-specific part.'''
        raise NotImplementedError

    # -- committing ------------------------------------------------------------

    def has_identity(self):
        '''Can the tool name an author for a commit here?'''
        raise NotImplementedError

    def fetch(self, url, interactive):
        '''Bring the remote's history in (refs only — the working files untouched), so `ahead_behind`
        and `incoming` see it. `interactive`: the tool may ask for credentials. -> a Result.'''
        raise NotImplementedError

    def commit_paths(self, paths, subject, body, *, hooks=True, ident=()):
        '''Commit exactly `paths` (repo-relative, literal). (ok, the tool's complaint).'''
        raise NotImplementedError

    def prepare_write(self, path):
        '''configsys is about to write `path` (absolute; a file or a tree) in this checkout — called by
        `primarygit.will_write` before the write. Nothing by default; a held system without a local
        copy of the base remembers the bytes (cvs), Perforce opens the file for edit.'''

    def head_signed(self):
        '''Does the current revision carry a good signature from a trusted key? False when the
        system can't tell (fail closed).'''
        return False

    def signatures(self, base, tip):
        '''[(good, 'short subject')] for each revision `tip` has that `base` lacks (every one when
        `base` is None), newest first; None when it can't be read. A system that can't verify
        signatures reports every one as not good (fail closed).'''
        lines = self.log_lines(base, tip)
        return None if lines is None else [(False, ln) for ln in lines]

    # -- the primary's flows: its remote, history, push, combine, undo (primarygit) -------------------
    # A revision is an opaque string this backend reads back (`origin/main`, a hash, a revset).

    def tracking(self, branch):
        '''The revision naming the remote's tip of `branch` as of the last fetch (it may not exist —
        `has_ref` says).'''
        raise NotImplementedError

    def remote_default_branch(self):
        '''The remote's default branch (as of the last fetch), or ''.'''
        return ''

    def count_head(self):
        '''How many revisions the checkout's history holds (all of them go out on a first push).'''
        raise NotImplementedError

    def local_ids(self, upstream):
        '''The ids of the revisions here that `upstream` lacks (all of them when it's None).'''
        raise NotImplementedError

    def log_entries(self, n):
        '''[(id, short id, date YYYY-MM-DD, (parent ids…), subject, body, (files…))] for the last `n`
        revisions of the checkout's history, newest first; a merge lists no files.'''
        raise NotImplementedError

    def log_lines(self, base, tip=None):
        '''['<short id> <subject>'] for the revisions `tip` (None: the checkout's) has that `base`
        lacks (all of them when `base` is None), newest first; [] when it can't be read.'''
        raise NotImplementedError

    def outgoing_files(self, upstream):
        '''The paths a push would change on `upstream` (every tracked path when it's None).'''
        raise NotImplementedError

    def added_files(self, rev):
        '''The paths revision `rev` added.'''
        raise NotImplementedError

    def show(self, rev, path):
        '''The bytes of `path` at revision `rev` (None: nothing), or None when absent there.'''
        raise NotImplementedError

    def staged(self):
        '''Changes staged by hand (a system with an index), else ''.'''
        return ''

    def resolve(self, rev):
        '''The full id of revision `rev`, or None.'''
        raise NotImplementedError

    def merge_base(self, a, b):
        '''Where `a` and `b` last agreed, or None (no common history).'''
        raise NotImplementedError

    def count_between(self, base, tip):
        '''How many revisions `tip` has that `base` lacks.'''
        raise NotImplementedError

    def diff(self, a, b=None):
        '''A git-style unified diff (`diff --git a/x b/x`, `new file` / `deleted file` lines) from
        revision `a` (None: nothing) to `b` (None: the working files), as bytes; None if it failed.'''
        raise NotImplementedError

    def untracked(self):
        '''The untracked, not-ignored paths (bytecode aside).'''
        raise NotImplementedError

    def local_only_lines(self):
        '''['<short id> <subject>'] for revisions here that no remote (nor tag) has.'''
        raise NotImplementedError

    def switch_branch(self, target):
        '''Follow `target` (the remote's, as fetched): (ok, why).'''
        raise NotImplementedError

    def detach(self, rev):
        '''Put the checkout back at `rev`, following no branch.'''
        raise NotImplementedError

    def push(self, branch, interactive):
        '''Publish the checkout's history to `branch` on its remote. -> Result.'''
        raise NotImplementedError

    def set_upstream(self, branch):
        '''After a first push: the checkout tracks `branch` on its remote.'''

    def reset_keep(self, rev):
        '''Move the checkout's branch back to `rev`, keeping uncommitted edits. -> Result.'''
        raise NotImplementedError

    def drop_head(self):
        '''Drop the newest revision (never pushed), keeping uncommitted edits. -> Result.'''
        raise NotImplementedError

    def revert(self, rev, subject, body):
        '''Take back revision `rev` with a new one. -> (ok, why, where it failed: 'conflict' |
        'commit' | None).'''
        raise NotImplementedError

    def combine(self, upstream):
        '''A `Combine` of the checkout's history with `upstream`.'''
        raise NotImplementedError

    def discard(self, paths):
        '''Throw away the uncommitted changes to `paths` (put them back as committed).'''
        raise NotImplementedError

    def diff_of(self, a, b, paths):
        '''`diff` for a system without git's format: git-style text for `paths` from rev `a` (None:
        nothing) to rev `b` (None: the working files), built from `show`.'''
        import difflib
        out = []
        for path in sorted(paths):
            old = self.show(a, path) if a else None
            if b:
                new = self.show(b, path)
            else:
                f = self.root / path
                new = f.read_bytes() if f.is_file() else None
            if old == new:
                continue
            head = [f'diff --git a/{path} b/{path}']
            if old is None:
                head.append('new file mode 100644')
            elif new is None:
                head.append('deleted file mode 100644')
            if b'\0' in (old or b'')[:8000] or b'\0' in (new or b'')[:8000]:
                out += head + [f'Binary files a/{path} and b/{path} differ']
                continue
            lines = difflib.unified_diff(
                (old or b'').decode('utf-8', 'replace').splitlines(keepends=True),
                (new or b'').decode('utf-8', 'replace').splitlines(keepends=True),
                f'a/{path}' if old is not None else '/dev/null',
                f'b/{path}' if new is not None else '/dev/null')
            out += head + [ln.rstrip('\n') if ln.endswith('\n') else ln + '\n\\ No newline at end of file'
                           for ln in lines]
        return ('\n'.join(out) + '\n').encode('utf-8') if out else b''

    def revert_by_merge(self, rev, parent, paths, subject, body):
        '''`revert` for a system without a usable one: each of `paths` (what `rev` touched) goes back
        to what it was at `parent`, merged (vcs.merge3) over whatever later commits did to it; one that
        won't merge cleanly stops it all, nothing written ('conflict'). Committed by `commit_paths`.'''
        from . import merge3
        plan = {}
        for path in paths:
            before, after = self.show(parent, path), self.show(rev, path)
            f = self.root / path
            now = f.read_bytes() if f.is_file() else None
            if now == before:
                continue                               # already as it was
            if now == after:
                plan[path] = before                    # untouched since: put it back
                continue
            if None in (before, after, now):
                return False, f'{path} changed again since', 'conflict'
            rc, merged = merge3.merge(after, now, before)
            if rc:
                return False, f'{path} changed again since, on the same lines', 'conflict'
            plan[path] = merged
        if not plan:
            return False, 'nothing left to take back', 'conflict'
        for path, data in plan.items():
            f = self.root / path
            if data is None:
                f.unlink()
            else:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(data)
        ok, why = self.commit_paths(sorted(plan), subject, body)
        if not ok:
            self.discard(sorted(plan))
            return False, why, 'commit'
        return True, '', None

    # -- the words for doing it by hand --------------------------------------------------------------

    def abort_hint(self, busy):
        '''The command that abandons an unfinished `busy` operation.'''
        raise NotImplementedError

    def identity_how(self):
        '''How to give the tool an author name, as commands.'''
        raise NotImplementedError

    def recover_hint(self):
        '''Where a dropped revision can still be found.'''
        return ''

    def reset_hint(self, rev):
        '''The command that moves the checkout back to `rev` by hand.'''
        raise NotImplementedError

    def finish_by_hand(self, branch):
        '''How to combine and push by hand after a stopped `plugin push`.'''
        raise NotImplementedError

    def signature_hint(self, base, tip):
        '''The command that shows the signatures of the revisions `tip` has that `base` lacks.'''
        return ''


class VcsSync:
    '''The sync half of one version-control system: a checkout at `root` driven through `runner`
    (every command echoed, not run, under --pretend).'''

    vcs_class = None

    REQUIRED = ('clone', 'update', 'checkout', 'set_origin', 'set_origin_hint', 'remote_tags',
                'remote_branches', 'default_branch', 'follows_branch', 'sync_target', 'fetch_rev')

    here_rev = '.'                     # how unsigned_commits names "what the checkout holds now"
    remote_refs_need_checkout = True   # remote_tags / remote_branches read a synced copy (git: no)
    default_branch_names = ('main', 'master', 'default')   # what `plugin update --latest` falls back to

    def __init__(self, root, runner):
        self.root, self.runner = Path(root), runner

    def clone(self, url, env=None):
        raise NotImplementedError

    def update(self, env=None):
        '''Bring the remote's history in, leaving the working files alone.'''
        raise NotImplementedError

    def checkout(self, ref, *, follow_default=False):
        '''Put the checkout at `ref` as the remote has it now. An outcome: 'ok' | 'failed' | 'kept'
        (local work stood in the way, untouched) | 'diverged' | 'ahead'.'''
        raise NotImplementedError

    def set_origin(self, url):
        '''Point the checkout at `url` for its next update. -> a result (ok) or None.'''
        raise NotImplementedError

    def set_origin_hint(self, url):
        '''How to do `set_origin` by hand.'''
        raise NotImplementedError

    @staticmethod
    def refusal(dest):
        '''Why this system can't make a new checkout at `dest` here (Perforce without a machine
        name), else None.'''
        return None

    def forget(self):
        '''The checkout at `root` is about to be deleted: undo what configsys made for it outside the
        directory (a Perforce client). -> a result, or None.'''
        return None

    @staticmethod
    def noninteractive_env():
        '''The env for a background fetch: the tool never prompts.'''
        return None

    # -- upstream builds (drivers/source.py, drivers/go_install.py) ---------------------------------
    # Shell fragments the drivers splice into one runner command, so `--pretend` echoes the whole
    # build. `src` is the tree's path (raw — each backend quotes it), `dest` a shell word; `url` /
    # `ref` raw. `keep` is a glob (configsys's own markers, at the tree's top) a clean spares and a
    # dirty check ignores.

    BUILD_METHODS = ('sh_is_tree', 'sh_tree_clean', 'sh_build_acquire', 'sh_temp_checkout')

    builds = False            # can a source / go-install binding fetch its upstream with this system?
    go_builds = False         # ...a go-install checkout too (Go's VCS stamping knows the system)
    build_refusal = ''        # the sentence when `builds` is False

    @staticmethod
    def sh_is_tree(src):
        '''A shell test: `src` is a checkout of this system.'''
        raise NotImplementedError

    @staticmethod
    def sh_tree_clean(src, keep):
        '''A shell test: the checkout `src` has no changes outside `keep` — true too when it isn't a
        checkout of this system at all.'''
        raise NotImplementedError

    @staticmethod
    def sh_build_acquire(src, url, ref, *, claim, cloned, adopted, keep, guard_msg, force):
        '''The source driver's acquisition: `claim` (the ownership check, a shell prefix), then
        clone `url` into `src` (touching the `cloned` marker) unless it is already a checkout, then
        bring the remote in. A tree configsys made is made PRISTINE at `ref` — every local change
        and every untracked or ignored file outside `keep` gone — unless it has local changes
        (refused: `guard_msg`, exit 4) and not `force`; an ADOPTED tree (`adopted` marker) is only
        updated, never cleaned. `ref` 'HEAD' = the remote's default line (git's default branch,
        hg's `default`, Fossil's `trunk`, the URL itself in Subversion, CVS's trunk); a branch
        follows the remote; a tag or revision is checked out as it is.'''
        raise NotImplementedError

    @staticmethod
    def sh_temp_checkout(url, dest, ref):
        '''Clone `url` into `dest` (a shell word, not existing yet) and check out `ref`.'''
        raise NotImplementedError

    @staticmethod
    def go_ref(commit):
        '''The ref a Go pseudo-version's 12-character revision names (a commit hash prefix).'''
        return commit

    @staticmethod
    def tree_moved(src, url):
        '''Does the checkout at `src` (a Path) track somewhere this system can't re-point to `url`
        in place? A tree configsys made is then cloned afresh.'''
        return False

    def default_branch(self):
        '''The branch a checkout with no `ref:` follows (`main`, `default`, `trunk`).'''
        raise NotImplementedError

    def follows_branch(self, ref):
        '''Does a checkout at `ref` follow a moving line (a branch, or no ref), rather than sit still
        (a tag, a commit)?'''
        raise NotImplementedError

    def sync_target(self, ref, follow_default):
        '''The revision a sync of `ref` would move the checkout to (after `update`), or None.'''
        raise NotImplementedError

    def unsigned_commits(self, since, target):
        '''The commits between `since` (`here_rev` = what the checkout holds now; None = a fresh
        clone) and `target` that carry no good signature, one line each. Default: fail closed —
        whatever would come in is unsigned.'''
        label = self.vcs_class.label if self.vcs_class else 'these'
        return [f'{target} ({label} commits carry no signature configsys can check)'] if target else []

    def fetch_rev(self, url, ref, env=None, *, cache=False):
        '''Fetch `ref` from `url` without moving the checkout, for a review. -> its revision, or None.'''
        raise NotImplementedError

    def push_url(self):
        '''The URL a push goes to when it differs from the fetch URL, else ''.'''
        return ''

    def set_push_url(self, url):
        '''Push to `url` from now on (fetching stays where it is). -> a result, or None (no such
        notion here).'''
        return None

    def ensure_branch(self):
        '''Put the checkout on a branch (a tag sync can leave it detached), so a commit there lands on
        something pushable. -> the branch, or None when it can't.'''
        return self.vcs_class(self.root).branch() or None

    def init_commit(self, message):
        '''`plugin init`: make a new repository at `root` with everything in it committed. -> the
        commit's result. A system with LOCAL_COMMITS implements it; the rest are never asked.'''
        return None

    def remote_tags(self, url, env=None):
        '''The remote's tag names, or None when it can't be read.'''
        raise NotImplementedError

    def remote_branches(self, url, env=None):
        '''The remote's branch names, or None when it can't be read.'''
        raise NotImplementedError


def backend_for(root, preference=None):
    '''The backend class driving the checkout at `root`, or None (no checkout, or a system no
    backend drives yet).'''
    from . import BACKENDS
    return BACKENDS.get(detect(root, preference))
