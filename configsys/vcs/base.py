'''base.py — the version-control backend contract (docs/todo/vcs-backends-plan.md).

Every version-control operation configsys performs goes through a backend: one class per system
(`Git` today; hg, fossil, jj, svn, cvs and p4 to come). A backend has two halves, so a caller depends
only on the half it needs:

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
drive yet", never as "not a checkout". Which system a repo uses (docs/todo/vcs-backends-plan.md,
decisions 4–5):

  * an existing checkout — read from disk (`present`); two at once (jj colocated with `.git`) are
    settled by `vcs-preference:` (`detect`);
  * a source not cloned yet — an explicit `vcs:` on its plugins entry, else a scheme that names a
    system (`hg+https://…`, `svn://…`, `:pserver:…`), else a local path's checkout, else a git-hosted
    address (`github:`, `git@host:`, `….git`) goes to the first system in the preference that speaks
    git, else the first in the preference (`for_source`). Automatic choices only pick a system a
    backend drives; an explicit one that isn't driven yet is reported as such (`unsupported`).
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

    def installed(self):
        return shutil.which(self.tool) is not None

    def missing(self):
        '''One sentence when the tool isn't on PATH (naming the component that installs it), else None.'''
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
    System('p4', 'Perforce', 'p4', 'perforce', ('.p4config',)),
    System('cvs', 'CVS', 'cvs', 'cvs', ('CVS',), (':pserver:', ':ext:', ':local:', ':gserver:')),
)}
DEFAULT_PREFERENCE = ('git', 'jj', 'hg', 'fossil', 'svn', 'p4', 'cvs')


def preference_order(preference=None):
    '''Every known system, `preference` first (unknown names skipped), then the default order.'''
    seen = []
    for n in list(preference or ()) + list(DEFAULT_PREFERENCE):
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
    return [n for n in DEFAULT_PREFERENCE if SYSTEMS[n].holds(root)]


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


def for_source(source, declared=None, preference=None, local_path=None):
    '''(system name, how it was decided) for a source not cloned yet (or being re-cloned). `declared`
    is the plugins entry's `vcs:`; `local_path` the directory a local-path source names. `how` is
    'declared' | 'scheme' | 'checkout' | 'git-hosted' | 'preference'.'''
    if declared:
        return str(declared), 'declared'
    for n in DEFAULT_PREFERENCE:
        if SYSTEMS[n].names(source):
            return n, 'scheme'
    if local_path is not None:
        found = detect(local_path, preference)
        if found:
            return found, 'checkout'
    order = [n for n in preference_order(preference) if driven(n)] or ['git']
    if _git_hosted(source):
        return next((n for n in order if n == 'git' or SYSTEMS[n].speaks_git), 'git'), 'git-hosted'
    return order[0], 'preference'


def unsupported(name):
    '''One sentence when configsys can't drive `name` (unknown, or no backend yet), else None.'''
    if name not in SYSTEMS:
        return f"`vcs: {name}` isn't a version-control system configsys knows ({', '.join(SYSTEMS)})"
    if not driven(name):
        return f"configsys can't drive {SYSTEMS[name].label} repositories yet"
    return None


class Vcs:
    '''The repository half of one version-control system, bound to the checkout at `root`.'''

    name = ''                 # the `vcs:` value (`git`)
    tool = ''                 # the executable (`git`)
    component = ''            # the catalog component that installs it (`git`, `mercurial`)
    markers = ()              # entries in a checkout's root that say this system drives it
    capabilities = frozenset()
    sync_class = None         # this system's VcsSync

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

    def commit_paths(self, paths, subject, body, *, hooks=True, ident=()):
        '''Commit exactly `paths` (repo-relative, literal). (ok, the tool's complaint).'''
        raise NotImplementedError

    def head_signed(self):
        '''Does the current revision carry a good signature from a trusted key? False when the
        system can't tell (fail closed).'''
        return False


class VcsSync:
    '''The sync half of one version-control system: a checkout at `root` driven through `runner`
    (every command echoed, not run, under --pretend).'''

    vcs_class = None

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
