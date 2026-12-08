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

Detection (which backend drives a checkout) and the `vcs-preference:` tie-break are phase 1; until
then `detect` knows only git.
'''

import shutil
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


def detect(root):
    '''The backend class driving the checkout at `root`, or None.'''
    from . import BACKENDS
    for cls in BACKENDS.values():
        if cls.holds(root):
            return cls
    return None
