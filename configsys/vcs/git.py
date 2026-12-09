'''git.py — the git backend: `Git` (the repository half) and `GitSync` (the sync half).

`Git` is what `primarygit.PrimaryRepo` was (docs/done/primary-safety-plan.md): argv lists, never a
shell; bytes in and `os.fsdecode` out, so a file name that isn't UTF-8 is just a name; literal
pathspecs, passed on stdin, so a `[` in a name is no glob and a long list no overflow; and an env
without git's repository-locating variables, so a `GIT_DIR` from a vcsh / yadm session can't send a
commit to another repository.

`GitSync` is the plugin transport's git (clone / fetch / check out a ref as the remote has it now,
the remote's refs, the review cache, `plugin init`) and the shell fragments the upstream-build
drivers splice into their scripts. It runs through the runner, so --pretend echoes every command.
Fetches run NON-INTERACTIVELY (`noninteractive_env`): an unreachable or private repo fails fast
instead of hanging on a credential prompt.
'''

import base64
import os
import shlex
import subprocess
from pathlib import Path

from .base import (BRANCHES, HISTORY, LOCAL_COMMITS, MERGE_TOOL, REVIEW_DIFF, SIGNATURES,
                   UNDO_AFTER_PUSH, Combine, Result, Vcs, VcsSync, err, is_bytecode)


# git's repository-locating variables (`git rev-parse --local-env-vars`, as of git 2.34) — removed from
# the env of every primary git call, so the primary is always the repository at `Git.root`
_LOCATING_VARS = frozenset({
    'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_CONFIG', 'GIT_CONFIG_PARAMETERS', 'GIT_CONFIG_COUNT',
    'GIT_OBJECT_DIRECTORY', 'GIT_DIR', 'GIT_WORK_TREE', 'GIT_IMPLICIT_WORK_TREE', 'GIT_GRAFT_FILE',
    'GIT_INDEX_FILE', 'GIT_NO_REPLACE_OBJECTS', 'GIT_REPLACE_REF_BASE', 'GIT_PREFIX',
    'GIT_INTERNAL_SUPER_PREFIX', 'GIT_SHALLOW_FILE', 'GIT_COMMON_DIR'})
_locating_cache = []

EMPTY_TREE = '4b825dc642cb6eb9a060e54bf8d69288fbee4904'   # git's well-known empty tree


def _locating_vars():
    '''The variables to scrub: git's own list when it can say, unioned with the known ones.'''
    if not _locating_cache:
        try:
            out = subprocess.run(['git', 'rev-parse', '--local-env-vars'], capture_output=True,
                                 text=True, env=_scrub(os.environ, _LOCATING_VARS), timeout=10).stdout
            _locating_cache.append(_LOCATING_VARS | set(out.split()))
        except Exception:                              # noqa: BLE001 — the known list will do
            _locating_cache.append(_LOCATING_VARS)
    return _locating_cache[0]


def _scrub(env, names):
    return {k: v for k, v in env.items() if k not in names}


_err = err                                             # what a failed git run said, one line
GitResult = Result                                     # one git run (base.Result)


class Git(Vcs):
    '''The repository half of git: the one way configsys runs git directly in a checkout at `root`.'''

    name = 'git'
    label = 'git'
    tool = 'git'
    component = 'git'
    markers = ('.git',)
    capabilities = frozenset({LOCAL_COMMITS, BRANCHES, SIGNATURES, MERGE_TOOL, HISTORY, REVIEW_DIFF,
                              UNDO_AFTER_PUSH})

    def env(self):
        return _scrub(os.environ, _locating_vars())

    def network_env(self, interactive):
        '''The env for fetch / push. Interactive (the CLI on a terminal): git may ask for a passphrase.
        Otherwise it never prompts: no terminal prompt, no credential-manager popup, and ssh in
        BatchMode — appended to YOUR ssh command (git's order: $GIT_SSH_COMMAND, else core.sshCommand,
        else the $GIT_SSH program, else ssh), so a key or proxy you configured there keeps working.'''
        env = self.env()
        if interactive:
            return env
        env.update(GIT_TERMINAL_PROMPT='0', GCM_INTERACTIVE='never')
        ssh = (os.environ.get('GIT_SSH_COMMAND') or self.config('core.sshCommand')
               or (shlex.quote(os.environ['GIT_SSH']) if os.environ.get('GIT_SSH') else 'ssh'))
        env['GIT_SSH_COMMAND'] = ssh if 'BatchMode' in ssh else f'{ssh} -o BatchMode=yes'
        return env

    def git(self, *args, paths=None, env=None, input=None):
        '''Run `git <args>` in the checkout. `paths` go as a NUL-separated pathspec list on stdin
        (`--pathspec-from-file`), never on the command line. An EMPTY `paths` runs nothing: to git an
        empty pathspec file is no pathspec — every path (primary-17).'''
        if paths is not None and not paths:
            return GitResult(0, b'', b'')
        argv = ['git', '-C', str(self.root), '--literal-pathspecs', *args]
        if paths is not None:
            argv += ['--pathspec-from-file=-', '--pathspec-file-nul']
            input = b'\0'.join(os.fsencode(p) for p in paths)
        cp = subprocess.run(argv, input=input, capture_output=True, env=env or self.env(),
                            stdin=subprocess.DEVNULL if input is None else None)
        return GitResult(cp.returncode, cp.stdout, cp.stderr)

    def text(self, *args):
        '''The trimmed output of a successful `git <args>`, else ''.'''
        r = self.git(*args)
        return r.stdout.strip() if r.ok else ''

    def config(self, key):
        return self.text('config', key)

    # -- reading the checkout ----------------------------------------------------

    def branch(self):
        return self.text('symbolic-ref', '--short', '-q', 'HEAD')

    def head(self):
        return self.text('rev-parse', 'HEAD')

    def has_ref(self, ref):
        return self.git('rev-parse', '--verify', '--quiet', ref).ok

    def ahead_behind(self, upstream):
        '''(commits on HEAD not on `upstream`, commits on `upstream` not on HEAD); (0, 0) if unknown.'''
        try:
            a, b = self.text('rev-list', '--left-right', '--count', f'HEAD...{upstream}').split()
            return int(a), int(b)
        except ValueError:
            return 0, 0

    def count(self, *revs):
        '''`git rev-list --count <revs>` as an int (0 when git can't say).'''
        try:
            return int(self.text('rev-list', '--count', *revs) or 0)
        except ValueError:
            return 0

    def dirty(self):
        '''The set of paths with uncommitted changes (tracked or untracked), or None. git-ignored
        files never show, and neither does untracked Python bytecode (`__pycache__/`, `*.pyc`) —
        importing a code plugin can leave some, and it is nobody's work.'''
        r = self.git('--no-optional-locks', 'status', '--porcelain', '-z', '--untracked-files=all')
        if not r.ok:
            return None
        out, parts = set(), r.out.split(b'\0')
        i = 0
        while i < len(parts):
            entry = parts[i]
            if entry[:3] == b'?? ' and is_bytecode(entry[3:]):
                pass
            elif len(entry) > 3:
                out.add(os.fsdecode(entry[3:]))
                xy = entry[:2]                         # a rename/copy carries its source next — in
                if b'R' in xy or b'C' in xy:           # either column (` R` after `git add -N`)
                    i += 1
                    if xy[1:] == b'R' and i < len(parts) and parts[i]:
                        out.add(os.fsdecode(parts[i]))   # a worktree rename's source is still in
                        #                                  the index: its deletion is a change too
            i += 1
        return out

    def unmerged(self):
        r = self.git('diff', '--name-only', '--diff-filter=U', '-z')
        return sorted(os.fsdecode(p) for p in r.out.split(b'\0') if p) if r.ok else []

    def unmerged_entries(self, paths):
        '''{path: {stage: (mode, blob)}} for the unmerged index entries of `paths` (a few: ls-files
        takes no pathspec on stdin, so they go after `--` — literal, like every pathspec here).'''
        r = self.git('ls-files', '-u', '-z', '--', *paths)
        out = {}
        for rec in (r.out.split(b'\0') if r.ok else []):
            if b'\t' in rec:
                meta, name = rec.split(b'\t', 1)
                mode, blob, stage = meta.decode().split()
                out.setdefault(os.fsdecode(name), {})[int(stage)] = (mode, blob)
        return out

    def stage(self, n, path):
        '''The bytes of `path` at merge stage `n` (1 base, 2 ours, 3 theirs), or None.'''
        r = self.git('show', f':{n}:{path}')
        return r.out if r.ok else None

    def in_progress(self):
        ''''merge' / 'rebase' / 'cherry-pick' / 'revert' when the checkout is in the middle of one
        (yours, or one an interrupted configsys left), else None.'''
        markers = (('MERGE_HEAD', 'merge'), ('rebase-merge', 'rebase'), ('rebase-apply', 'rebase'),
                   ('CHERRY_PICK_HEAD', 'cherry-pick'), ('REVERT_HEAD', 'revert'))
        r = self.git('rev-parse', *(a for m, _ in markers for a in ('--git-path', m)))   # one spawn
        paths = r.stdout.splitlines() if r.ok else []
        for p, (_marker, what) in zip(paths, markers):
            if p and (Path(p) if os.path.isabs(p) else self.root / p).exists():
                return what
        return None

    def ignored(self):
        '''The set of ignored, untracked paths in the checkout (a `.cfs` dir's secrets), or set().'''
        r = self.git('ls-files', '--others', '--ignored', '--exclude-standard', '-z')
        return {os.fsdecode(p) for p in r.out.split(b'\0') if p} if r.ok else set()

    def incoming(self, upstream):
        '''The paths `upstream` changed since it and HEAD diverged.'''
        r = self.git('diff', '--name-only', '-z', f'HEAD...{upstream}')
        return {os.fsdecode(p) for p in r.out.split(b'\0') if p} if r.ok else set()

    def push_url(self):
        return self.text('remote', 'get-url', '--push', 'origin')

    def unshared_work(self):
        '''Commits no remote has (or every commit, with no remote at all) and stashes — one line each.'''
        lost = []
        if not self.text('remote'):
            n = self.text('rev-list', '--count', '--all')
            if n and n != '0':
                lost.append(f'no remote: its {n} commit(s) exist only here')
        else:
            n = self.text('rev-list', '--count', 'HEAD', '--branches', '--not', '--remotes', '--tags')
            if n and n != '0':
                lost.append(f'{n} commit(s) not on any remote (not pushed yet)')
        stashes = [s for s in self.text('stash', 'list').splitlines() if s]
        if stashes:
            lost.append(f'{len(stashes)} stash(es)')
        return lost

    def fetch(self, url, interactive):
        '''Fetch every branch of `url` into `origin/*` (refs only — the working tree is untouched).'''
        return self.git('fetch', '--quiet', '--prune', url, '+refs/heads/*:refs/remotes/origin/*',
                        env=self.network_env(interactive))

    # -- committing ------------------------------------------------------------

    def has_identity(self):
        '''Can git form an author and committer (config, or GIT_AUTHOR_* / EMAIL in the environment)?'''
        return self.git('var', 'GIT_AUTHOR_IDENT').ok and self.git('var', 'GIT_COMMITTER_IDENT').ok

    def commit_paths(self, paths, subject, body, *, hooks=True, ident=()):
        '''Stage and commit exactly `paths` (literal, through stdin). (ok, git's complaint). configsys's
        own edits commit with `hooks=False` (`--no-verify`: a global pre-commit hook must not run on
        every TUI write); your signing setting applies either way.'''
        add = self.git('add', '-A', paths=paths)
        if not add.ok:
            return False, _err(add, 200)
        committed = self.git(*ident, 'commit', '-q', *([] if hooks else ['--no-verify']), '-m',
                             subject, '-m', body, paths=paths)
        return committed.ok, _err(committed, 200)

    def signature(self, rev):
        '''git's `%G?` for `rev` (G = a good signature from a trusted key), or ''.'''
        return self.text('log', '-1', '--format=%G?', rev)

    def head_signed(self):
        head = self.head()
        return bool(head) and self.signature(head) == 'G'

    # -- the primary's flows (primarygit: push / combine / undo / log; review) ---------------------

    def ro(self, *args):
        '''A read-only git call: no optional locks (a diff must not refresh the index — under --pretend
        nothing may change), paths as they are (no octal quoting).'''
        return self.git('--no-optional-locks', '-c', 'core.quotepath=off', *args)

    def tracking(self, branch):
        return f'origin/{branch}'

    def remote_default_branch(self):
        head_ref = self.text('rev-parse', '--abbrev-ref', 'origin/HEAD')
        return head_ref[len('origin/'):] if head_ref.startswith('origin/') else ''

    def count_head(self):
        return self.count('HEAD')

    def local_ids(self, upstream):
        return set((self.text('rev-list', 'HEAD', f'^{upstream}') if upstream
                    else self.text('rev-list', 'HEAD')).split())

    def log_entries(self, n):
        '''ONE `git log` (primary-19: not a `diff-tree` per commit). With `-z` every record and file
        name ends in NUL, which no commit message or file name can hold, and each file comes as a
        `:<modes> <blobs> <status>` token then its name — so a header is any token in a token's place
        that isn't one, and a body holding `\\x1e` / `\\x1f` (the old separators, remote-controlled)
        splits nothing. Files as `diff-tree --root -r` listed them: a merge lists none. (No
        `--no-abbrev`: it would make `%h` the full sha too; the raw lines' abbreviated blob ids are
        never read.)'''
        out = self.git('log', f'-n{int(n)}', '-z', '--raw', '--no-renames', '--root', '--no-show-signature',
                       '--format=%H %h %as %P%n%s%n%b')
        recs, toks, i = [], out.out.split(b'\0') if out.ok else [], 0
        while i < len(toks):
            tok = toks[i]
            if recs and tok.lstrip(b'\n').startswith(b':'):     # one changed file: its raw line, its name
                if i + 1 < len(toks) and toks[i + 1]:
                    recs[-1][-1].append(os.fsdecode(toks[i + 1]))
                i += 2
                continue
            i += 1
            head, _nl, rest = tok.decode('utf-8', 'surrogateescape').lstrip('\n').partition('\n')
            fields = head.split(' ')
            if len(fields) < 3:                            # the trailing empty token
                continue
            subject, _nl, body = rest.partition('\n')
            recs.append((fields[0], fields[1], fields[2], tuple(fields[3:]), subject, body, []))
        return [r[:-1] + (tuple(r[-1]),) for r in recs]

    def log_lines(self, base, tip=None):
        tip = tip or 'HEAD'
        r = self.ro('log', '--format=%h %s', *([f'{base}..{tip}'] if base else [tip]))
        return [ln for ln in r.out.decode('utf-8', 'replace').splitlines() if ln.strip()] if r.ok else []

    def local_only_lines(self):
        r = self.ro('log', '--format=%h %s', 'HEAD', '--not', '--remotes', '--tags')
        return [ln for ln in r.out.decode('utf-8', 'replace').splitlines() if ln.strip()] if r.ok else []

    def signatures(self, base, tip):
        r = self.git('log', '--format=%G? %h %s', *([f'{base}..{tip}'] if base else [tip]))
        if not r.ok:
            return None
        return [(ln.startswith('G '), ln[2:]) for ln in r.stdout.splitlines() if ln.strip()]

    def outgoing_files(self, upstream):
        diff = (self.git('diff', '--name-only', '-z', f'{upstream}...HEAD') if upstream
                else self.git('ls-tree', '-r', '--name-only', '-z', 'HEAD'))
        return sorted(os.fsdecode(p) for p in diff.out.split(b'\0') if p) if diff.ok else []

    def added_files(self, rev):
        r = self.git('diff-tree', '--no-commit-id', '--name-only', '-r', '-z', '--diff-filter=A', rev)
        return [os.fsdecode(p) for p in (r.out.split(b'\0') if r.ok else []) if p]

    def show(self, rev, path):
        if rev is None or rev == EMPTY_TREE:
            return None
        r = self.ro('show', f'{rev}:{path}')
        return r.out if r.ok else None

    def staged(self):
        return self.text('diff', '--cached', '--name-only')

    def resolve(self, rev):
        r = self.ro('rev-parse', '--verify', '--quiet', f'{rev}^{{commit}}')
        return r.out.decode().strip() if r.ok and r.out.strip() else None

    def merge_base(self, a, b):
        r = self.ro('merge-base', a, b)
        return r.out.decode().strip() if r.ok and r.out.strip() else None

    def count_between(self, base, tip):
        r = self.ro('rev-list', '--count', tip, '--not', base)
        try:
            return int(r.out.decode().strip()) if r.ok else 0
        except ValueError:
            return 0

    def diff(self, a, b=None):
        r = self.ro('diff', '--no-ext-diff', '--no-textconv', '--no-color', '--no-renames',
                    '--src-prefix=a/', '--dst-prefix=b/', a or EMPTY_TREE, *([b] if b else []))
        return r.out if r.ok else None

    def untracked(self):
        r = self.ro('ls-files', '--others', '--exclude-standard', '-z')
        return [os.fsdecode(p) for p in (r.out.split(b'\0') if r.ok else []) if p and not is_bytecode(p)]

    def switch_branch(self, target):
        co = self.git('checkout', '--quiet', target)
        ff = self.git('merge', '--ff-only', '--quiet', f'origin/{target}') if co.ok else co
        return co.ok and ff.ok, _err(ff)

    def detach(self, rev):
        self.git('checkout', '--quiet', '--detach', rev)

    def push(self, branch, interactive):
        return self.git('push', '--quiet', 'origin', f'HEAD:refs/heads/{branch}',
                        env=self.network_env(interactive))

    def set_upstream(self, branch):
        self.git('branch', '--quiet', f'--set-upstream-to=origin/{branch}')

    def reset_keep(self, rev):
        return self.git('reset', '--keep', '--quiet', rev)

    def drop_head(self):
        return self.reset_keep('HEAD~1')

    def revert(self, rev, subject, body):
        r = self.git('revert', '--no-commit', rev)
        if not r.ok:
            self.git('revert', '--abort')
            return False, _err(r), 'conflict'
        c = self.git('commit', '--quiet', '--no-verify', '-m', subject, '-m', body)
        if not c.ok:
            self.git('revert', '--abort')
            return False, _err(c), 'commit'
        return True, '', None

    def combine(self, upstream):
        return GitCombine(self, upstream)

    def discard(self, paths):
        self.git('restore', '--source=HEAD', '--staged', '--worktree', paths=paths)

    def abort_hint(self, busy):
        return f'`git -C {self.root} {busy} --abort`'

    def identity_how(self):
        return '`git config --global user.name "Your Name"` and `user.email you@example.com`'

    def recover_hint(self):
        return f'`git -C {self.root} reflog` still has it'

    def reset_hint(self, rev):
        return f'`git -C {self.root} reset --keep {rev[:12]}`'

    def finish_by_hand(self, branch):
        return (f'`cd {self.root} && git pull --rebase origin {branch}`, settle the files git names, '
                f'`git rebase --continue`, then `git push`')

    def signature_hint(self, base, tip):
        return f'`git -C {self.root} log --show-signature {base}..{tip}`'

    def scratch(self):
        '''configsys's scratch dir inside the git dir (a gitlink `.git` file — a worktree or submodule
        primary — resolved by git), removed again when the combine ends.'''
        gd = self.text('rev-parse', '--absolute-git-dir')
        tmp = (Path(gd) if gd else self.root / '.git') / 'configsys-merge'
        tmp.mkdir(exist_ok=True)
        return tmp

    # -- configsys's own checkout ------------------------------------------------

    @staticmethod
    def short_head(root):
        '''The short HEAD commit of the checkout at `root`, or '' — plain argv with a timeout, so it
        never hangs or raises (`--version`).'''
        try:
            return subprocess.run(['git', '-C', str(root), 'rev-parse', '--short', 'HEAD'],
                                  capture_output=True, text=True, timeout=5,
                                  stdin=subprocess.DEVNULL).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ''

    @staticmethod
    def describe(root):
        '''`git describe --tags --always --dirty` of the checkout at `root` (else the short HEAD, else
        'unknown') — the revision a report names. Plain argv with a timeout; never raises.'''
        try:
            out = subprocess.run(['git', '-C', str(root), 'describe', '--tags', '--always', '--dirty'],
                                 capture_output=True, text=True, timeout=5)
            rev = out.stdout.strip()
            if rev:
                return rev
            head = subprocess.run(['git', '-C', str(root), 'rev-parse', '--short', 'HEAD'],
                                  capture_output=True, text=True, timeout=5)
            return head.stdout.strip() or 'unknown'
        except Exception:                                 # noqa: BLE001
            return 'unknown'

    @staticmethod
    def merge_file(base, mine, theirs, labels, marker_size=None):
        '''git's own three-way line merge of three files, as bytes: (rc, text). rc 0 = clean, 1..127
        = conflicts left (markers labelled `labels` = (mine, base, theirs)), anything else =
        merge-file couldn't (a binary file) and the text is meaningless.'''
        argv = ['git', 'merge-file', '-p', '-L', labels[0], '-L', labels[1], '-L', labels[2]]
        if marker_size and str(marker_size).isdigit():
            argv.append(f'--marker-size={marker_size}')
        r = subprocess.run(argv + [mine, base, theirs], capture_output=True)
        return r.returncode, r.stdout


def humerge_command(notes, args):
    '''The shell command a tool runs for the structural `.hu` merge: `humerge.main` with git's argv
    protocol (notes file, then base / mine / theirs / path / marker size — `args`, as the tool spells
    its placeholders). The tool runs it from the top of the checkout, and `python -m` would put that
    directory first on sys.path — so a `subprocess.py` or `configsys/` committed to the primary by
    whoever can push to its remote would run as you. Isolated mode (-I: no cwd, no PYTHON* env, no
    user site) plus an explicit path to this configsys keeps every import ours.'''
    import sys
    pkg = str(Path(__file__).resolve().parent.parent.parent)
    boot = (f'import sys; sys.path.insert(0, {pkg!r}); from configsys.humerge import main; '
            f'sys.exit(main(sys.argv[1:]))')
    return f'{shlex.quote(sys.executable)} -I -c {shlex.quote(boot)} {shlex.quote(str(notes))} {args}'


_KINDS = {'120000': 'link', '160000': 'submodule', '040000': 'folder'}


def _kind(entry):
    return _KINDS.get(entry[0], 'file') if entry else None


class GitCombine(Combine):
    '''A combine in git: your edits in a stash (made and dropped by identity); a rebase onto the
    remote with `humerge` as `*.hu`'s merge driver for that one command; on a conflict the rebase is
    backed out and the two sides merged (`--no-ff --no-commit`) for the questions.'''

    def __init__(self, repo, upstream):
        super().__init__(repo, upstream)
        self.stashed = None                            # the stash COMMIT we made (never stash@{0})
        self.tmp = repo.scratch()
        self.opts, self.notes = self._merge_driver()
        self._entries = {}

    def _merge_driver(self):
        '''(git -c options, notes file) that make `humerge` git's merge driver for `*.hu` for one
        command — nothing is configured permanently. The attributes file carries your own global one
        along.'''
        repo = self.repo
        attrs = self.tmp / 'attributes'
        own = repo.text('config', '--path', 'core.attributesFile')
        own = Path(own) if own else \
            Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'git' / 'attributes'
        try:
            prior = own.read_text(encoding='utf-8') if own.is_file() else ''
        except OSError:
            prior = ''
        attrs.write_text(prior + ('\n' if prior and not prior.endswith('\n') else '')
                         + '*.hu merge=configsys\n', encoding='utf-8')
        notes = self.tmp / 'notes'
        notes.write_text('', encoding='utf-8')
        command = humerge_command(notes, '%O %A %B %P %L')
        return ['-c', 'merge.configsys.name=configsys .hu merge', '-c', f'merge.configsys.driver={command}',
                '-c', f'core.attributesFile={attrs}'], notes

    def _stash_top(self):
        r = self.repo.git('rev-parse', '-q', '--verify', 'refs/stash')
        return r.stdout.strip() if r.ok else None

    def set_aside(self):
        repo = self.repo
        if not repo.dirty():
            return True
        before = self._stash_top()
        if not repo.git('stash', 'push', '--include-untracked', '--quiet', '-m', 'configsys plugin push').ok:
            return False
        after = self._stash_top()
        # a "dirty" tree git can't stash (a submodule with untracked content: ` M sub`, exit 0, nothing
        # saved) made no entry — popping stash@{0} then applied and dropped YOUR older stash (A13 /
        # primary-06)
        self.stashed = after if after and after != before else None
        return True

    def replay(self):
        repo = self.repo
        rebased = repo.git(*self.opts, 'rebase', '--quiet', self.upstream)
        if rebased.ok:
            return 'clean', [], ''
        conflicted = repo.unmerged()
        repo.git('rebase', '--abort')
        self.notes.write_text('', encoding='utf-8')     # the rebase's notes: it was backed out
        if not conflicted:
            return 'failed', [], _err(rebased)
        merged = repo.git(*self.opts, 'merge', '--no-ff', '--no-commit', '--quiet', self.upstream)
        conflicted = repo.unmerged() if not merged.ok else []
        if not merged.ok and not conflicted:
            return 'failed', [], _err(merged)
        return 'conflicts', conflicted, ''

    def type_renames(self, conflicted):
        '''{`x~<side>`: x} for the files git renamed because the two sides gave `x` different types —
        a file on one, a symlink or submodule on the other ("CONFLICT (distinct types)", `x` conflicted
        too), or a folder ("file/directory": `x` is the other side's folder, merged cleanly). git keeps
        one side under `x` and parks the other under `x~HEAD` / `x~<branch>` (a `/` in the branch
        spelled `_`). Only THAT suffix counts, and only when the two sides' kinds really differ — a real
        `config~` editor backup conflicting beside `config` is an ordinary file conflict (B17 /
        primary-09).'''
        repo, upstream = self.repo, self.upstream
        names = set(conflicted)
        sides = {'HEAD'}
        if upstream:
            sides |= {upstream, upstream.replace('/', '_')}
        out = {}
        for p in conflicted:
            x, _sep, suffix = p.rpartition('~')
            if not x or suffix not in sides:
                continue
            folder = (repo.root / x).is_dir() and not (repo.root / x).is_symlink()
            if not (x in names or folder):
                continue
            if not folder:
                ents = repo.unmerged_entries([x, p])
                kinds = {_kind(e) for side in ents.values() for k, e in side.items() if k in (2, 3) and e}
                if len(kinds) < 2:                     # same kind on both sides: not a type change
                    continue
            out[p] = x
        return out

    def _sides(self, path, twin):
        entries = self.repo.unmerged_entries([path, twin])
        stage = lambda k: entries.get(path, {}).get(k) or entries.get(twin, {}).get(k)   # noqa: E731
        base, mine, theirs = stage(1), stage(2), stage(3)
        folder = path not in entries and (self.repo.root / path).is_dir()
        if folder:                                     # one side's folder sits at `path`
            mine, theirs = mine or ('040000', None), theirs or ('040000', None)
        return base, mine, theirs, folder

    def type_kinds(self, path, twin):
        base, mine, theirs, _folder = self._sides(path, twin)
        if _kind(mine) is None or _kind(theirs) is None:   # not the shape git leaves for distinct types
            return None
        return _kind(base), _kind(mine), _kind(theirs)

    def keep_type(self, path, twin, side):
        '''Put `side`'s entry — its type included — back at `path`, with `twin` gone.'''
        repo = self.repo
        _base, mine, theirs, folder = self._sides(path, twin)
        keep = {'mine': mine, 'theirs': theirs}.get(side)
        if keep is None:
            return False
        if folder and keep[0] == '040000':             # keep the folder: drop the parked file
            repo.git('rm', '--quiet', '-f', '--ignore-unmatch', paths=[twin])
            return True
        if folder:                                     # keep the file: the folder's tracked files go
            repo.git('rm', '-r', '--quiet', '-f', '--ignore-unmatch', paths=[path])
        repo.git('rm', '--quiet', '--cached', '-f', '--ignore-unmatch', paths=[path, twin])
        for p in (twin, path):                         # only the two names git wrote — never a folder
            f = repo.root / p
            if f.is_symlink() or f.is_file():
                f.unlink()
        repo.git('update-index', '--add', '--cacheinfo', f'{keep[0]},{keep[1]},{path}')
        repo.git('checkout-index', '--force', '--', path)
        return True

    def stage(self, n, path):
        return self.repo.stage(n, path)

    def take(self, path, side):
        repo = self.repo
        base, mine, theirs = (repo.stage(n, path) for n in (1, 2, 3))
        keep = mine if side == 'ours' else theirs
        if keep is None:
            repo.git('rm', '--quiet', paths=[path])
            return
        if base is not None and mine is not None and theirs is not None:
            for n, data in (('base', base), ('mine', mine), ('theirs', theirs)):
                (self.tmp / n).write_bytes(data)
            merged = repo.git('merge-file', '-p', f'--{side}', str(self.tmp / 'mine'), str(self.tmp / 'base'),
                              str(self.tmp / 'theirs'))
            if merged.ok:                              # with --ours/--theirs no conflict is left
                (repo.root / path).write_bytes(merged.out)
                repo.git('add', paths=[path])
                return
        repo.git('checkout', f'--{side}', paths=[path])
        repo.git('add', paths=[path])

    def write(self, path, data):
        (self.repo.root / path).write_bytes(data)
        self.repo.git('add', paths=[path])

    def mark(self, path):
        self.repo.git('add', '-A', paths=[path])

    def finish(self, message):
        return self.repo.git('commit', '--quiet', '--no-edit', '-m', message)

    def restore(self, head):
        '''Undo a half-done rebase / merge and put HEAD (and the tree) back at `head`. Your own
        uncommitted edits are in the stash by now, and an ignored file the remote now tracks was moved
        aside by push (_set_aside) — the reset would delete it as "not in HEAD" otherwise.'''
        repo = self.repo
        busy = repo.in_progress()
        if busy in ('rebase', 'merge'):
            repo.git(busy, '--abort')
        if repo.text('rev-parse', 'HEAD') != head or repo.dirty():
            repo.git('reset', '--hard', '--quiet', head)

    def bring_back(self):
        '''Bring your set-aside edits back — the stash commit `set_aside` made, by identity. If they
        don't apply cleanly, the tree is reset to the committed result (no conflict markers left lying
        around) and they stay safe in the stash.'''
        repo, stashed = self.repo, self.stashed
        if not stashed:
            return None
        self.stashed = None
        if repo.git('stash', 'apply', '--quiet', stashed).ok:
            listing = repo.git('stash', 'list', '--format=%H')
            shas = listing.stdout.split() if listing.ok else []
            if stashed in shas:                        # drop exactly that entry, wherever it sits
                repo.git('stash', 'drop', '--quiet', f'stash@{{{shas.index(stashed)}}}')
            return None
        repo.git('reset', '--hard', '--quiet')
        return f'in git\'s stash — `git -C {repo.root} stash pop`'

    def cleanup(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)


# -- the sync half ---------------------------------------------------------------------------------

# The hosts a CONFIGSYS_GIT_TOKEN is sent to (the github: / gitlab: shorthands' https URLs), and the
# Basic-auth user each takes a token under.
TOKEN_HOSTS = (('https://github.com/', 'x-access-token'), ('https://gitlab.com/', 'oauth2'))


def token_config(env):
    '''GIT_CONFIG_COUNT / _KEY_n / _VALUE_n entries giving git an `http.<host>.extraheader` with the
    CONFIGSYS_GIT_TOKEN for each TOKEN_HOSTS host — so a private github: / gitlab: plugin fetches
    non-interactively while the token stays out of every URL, the command log and .git/config.
    Appended after any GIT_CONFIG_* entries `env` already carries. {} without a token.'''
    token = env.get('CONFIGSYS_GIT_TOKEN')
    if not token:
        return {}
    try:
        n = int(env.get('GIT_CONFIG_COUNT') or 0)
    except ValueError:
        n = 0
    out = {}
    for host, user in TOKEN_HOSTS:
        cred = base64.b64encode(f'{user}:{token}'.encode()).decode()
        out[f'GIT_CONFIG_KEY_{n}'] = f'http.{host}.extraheader'
        out[f'GIT_CONFIG_VALUE_{n}'] = f'Authorization: Basic {cred}'
        n += 1
    out['GIT_CONFIG_COUNT'] = str(n)
    return out


def noninteractive_env():
    '''Env for sync fetches so they NEVER block on a credential prompt: an unreachable, nonexistent,
    or private repo must fail fast (sync -> 'failed') instead of hanging the CLI/TUI on `Username for
    'https://github.com':`. GIT_TERMINAL_PROMPT=0 kills git's own terminal prompt; GCM_INTERACTIVE=
    never stops git-credential-manager from popping one. A configured credential helper still answers
    non-interactively, so a properly set-up private repo (ssh, a token via CONFIGSYS_GIT_TOKEN — sent
    as a header, token_config — or a helper with stored creds) keeps working.'''
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GCM_INTERACTIVE': 'never'}
    return {**env, **token_config(env)}


def option_shaped(ref):
    '''True for a ref git would read as an OPTION (`--orphan=x`, `-f`). Plugin declarations drop such
    refs already; this guards every checkout that takes one too, since `git checkout` (2.34) has no
    `--end-of-options` and a bare `--` would turn the ref into a pathspec. No real branch or tag
    starts with `-` (git check-ref-format refuses one).'''
    return isinstance(ref, str) and ref.startswith('-')


def _ok(r):
    return r is not None and r.ok and not getattr(r, 'pretended', False)


class GitSync(VcsSync):
    '''The sync half of git: a checkout at `root` driven through the runner.'''

    vcs_class = Git
    noninteractive_env = staticmethod(lambda: noninteractive_env())

    @property
    def dq(self):
        return shlex.quote(str(self.root))

    def _git(self, args, **kw):
        '''`git -C <root> <args>` through the runner (`args` is shell text, already quoted).'''
        return self.runner.run(f'git -C {self.dq} {args}', **kw)

    def has(self, rev):
        return _ok(self._git(f'rev-parse --verify --quiet {shlex.quote(rev)}', capture=True))

    # -- clone / fetch ---------------------------------------------------------------

    def clone(self, url, env=None):
        return self.runner.run(f'git clone --quiet -- {shlex.quote(url)} {self.dq}', capture=False,
                               env=env)

    def update(self, env=None):
        '''`fetch --force --tags`: a re-pointed tag updates too. Non-fatal (offline -> the checkout
        comes from local refs).'''
        return self._git('fetch --force --tags --quiet', capture=False, env=env)

    def push_url(self):
        r = self._git('config --get remote.origin.pushurl', capture=True)
        return (r.stdout or '').strip() if r is not None and r.ok else ''

    def set_push_url(self, url):
        return self._git(f'remote set-url --push origin {shlex.quote(url)}', capture=True)

    def set_origin_hint(self, url):
        return f'git -C {self.root} remote set-url origin {url}'

    def set_origin(self, url):
        '''Point (or add) `origin` at `url`.'''
        uq = shlex.quote(url)
        return self._git(f'remote set-url origin {uq} 2>/dev/null || git -C {self.dq} remote add '
                         f'origin {uq}', capture=True)

    # -- refs ----------------------------------------------------------------------

    def default_branch(self):
        '''The remote default branch (`origin/HEAD` -> `main`), or None.'''
        r = self._git('rev-parse --abbrev-ref origin/HEAD', capture=True)
        if not _ok(r):
            return None
        branch = (r.stdout or '').strip().split('/', 1)[-1]
        return branch if branch and branch != 'HEAD' else None

    def follows_branch(self, ref):
        '''True when `ref` (no ref = the default branch) is a branch of the remote, not a tag/commit.'''
        if not ref:
            return True
        return _ok(self._git(f'rev-parse --verify --quiet {shlex.quote("refs/remotes/origin/" + ref)}',
                             capture=True))

    def ahead_behind(self, upstream):
        '''(commits on HEAD not on `upstream`, commits on `upstream` not on HEAD); (0, 0) if unknown.'''
        r = self._git(f'rev-list --left-right --count HEAD...{shlex.quote(upstream)}', capture=True)
        try:
            a, b = (r.stdout or '').split()
            return int(a), int(b)
        except (AttributeError, ValueError):
            return 0, 0

    def orphan_commits(self):
        '''True when HEAD is detached on a commit no branch or tag contains — switching away would
        strand it (recoverable only through the reflog).'''
        sym = self._git('symbolic-ref -q HEAD', capture=True)
        if sym is None or sym.ok or getattr(sym, 'pretended', False):
            return False                             # on a branch (or not a real run)
        refs = self._git('for-each-ref --count=1 --contains HEAD', capture=True)
        return refs is not None and refs.ok and not (refs.stdout or '').strip()

    def ensure_branch(self):
        '''Make sure HEAD is on a BRANCH (not detached), so an in-place edit + commit lands on a real,
        pushable ref. Reattaches to `origin/HEAD`'s branch when detached. The branch, or None.'''
        cur = self._git('symbolic-ref --short -q HEAD', capture=True)
        if cur is not None and cur.ok and cur.stdout.strip():
            return cur.stdout.strip()                # already on a branch
        head = self._git('rev-parse --abbrev-ref origin/HEAD', capture=True)
        branch = head.stdout.strip().split('/', 1)[-1] if (head is not None and head.ok) else ''
        if not branch or branch == 'HEAD' or option_shaped(branch):
            return None
        co = self._git(f'checkout --quiet {shlex.quote(branch)}', capture=True)
        return branch if (co is None or co.ok) else None

    # -- check out a ref ---------------------------------------------------------------

    def checkout(self, ref, *, follow_default=False):
        '''Put the checkout at `ref` as it is on the remote now, so a re-sync advances. Returns an
        outcome: 'ok' | 'failed' | 'kept' (local edits stood in the way — left exactly as they were) |
        'diverged' (a branch with commits both here and on the remote — not updated) | 'ahead' (a
        branch with local commits the remote doesn't have yet; otherwise up to date).

        A BRANCH ref stays ON its local branch (ATTACHED HEAD) and fast-forwards to `origin/<ref>`.
        This keeps a plugin you author in place (your primary) on a real, pushable branch — so edits +
        commits land on the branch, never on a detached HEAD whose commits git will eventually gc —
        and, being ff-only, a re-sync never discards commits. A TAG or commit ref DETACHES (it is
        immutable — you cannot be "on" it), except over commits made on that detached HEAD that no
        branch or tag holds: moving off would strand them, so it is 'kept' (the review says a sync
        stops rather than move past local work); NO ref -> the remote's default branch (`origin/HEAD`),
        detached — or, with `follow_default` (a primary plugin), that branch ATTACHED, like a branch
        ref. Nothing is ever forced: a checkout that would overwrite uncommitted edits (or untracked
        files) is refused by git, reported 'kept', and the edits survive. A pretended/absent run
        counts as 'ok'.'''
        def _blocked(res):
            out = f'{getattr(res, "stdout", "") or ""}{getattr(res, "stderr", "") or ""}'
            return 'would be overwritten' in out or 'Please commit your changes' in out

        if option_shaped(ref):
            return 'failed'                          # never handed to `git checkout` as an option
        if not ref and follow_default and self.has('origin/HEAD'):
            head = self._git('rev-parse --abbrev-ref origin/HEAD', capture=True)
            branch = (head.stdout or '').strip().split('/', 1)[-1] if head is not None and head.ok else ''
            ref = branch if branch and branch != 'HEAD' else None
        if ref and self.has(f'origin/{ref}'):        # a BRANCH: stay attached, fast-forward
            rq = shlex.quote(ref)
            if self.orphan_commits():
                return 'kept'                        # commits on a detached HEAD no ref holds: don't strand them
            co = self._git(f'checkout --quiet {rq}', capture=True)   # DWIM creates+tracks
            if co is not None and not co.ok and not _blocked(co):   # older git / edge: create it tracking
                co = self._git(f'checkout --quiet -B {rq} --track origin/{rq}', capture=True)
            if co is not None and not co.ok:
                return 'kept' if _blocked(co) else 'failed'
            self._git(f'merge --ff-only --quiet origin/{rq}', capture=True)   # no-op if ahead
            ahead, behind = self.ahead_behind(f'origin/{ref}')
            if behind:
                return 'diverged' if ahead else 'kept'   # couldn't fast-forward: commits, or edits, here
            return 'ahead' if ahead else 'ok'
        target = ref if ref else ('origin/HEAD' if self.has('origin/HEAD') else None)
        if target is None:
            return 'ok'                              # no ref and no known default branch: leave as-is
        if self.orphan_commits():
            return 'kept'                            # commits made here on a detached HEAD: moving off strands them
        co = self._git(f'checkout --quiet --detach {shlex.quote(target)}', capture=True)
        if co is None or co.ok:
            return 'ok'
        return 'kept' if _blocked(co) else 'failed'

    def sync_target(self, ref, follow_default):
        '''The commit a sync would move the checkout to (mirrors checkout's choice), or None.'''
        if not ref and follow_default and self.has('origin/HEAD'):
            return 'origin/HEAD'
        if ref and self.has(f'origin/{ref}'):
            return f'origin/{ref}'
        if ref:
            return ref
        return 'origin/HEAD' if self.has('origin/HEAD') else None

    def unsigned_commits(self, since, target):
        '''["<hash> <subject>"] for the commits `since..target` (just `target` when `since` is None)
        that lack a good signature from a key git trusts here (`%G?` other than G — unsigned, bad,
        expired, revoked, or from a key you don't have). [] under --pretend.'''
        span = f'{shlex.quote(since)}..{shlex.quote(target)}' if since else f'-1 {shlex.quote(target)}'
        r = self._git(f'log --format="%G? %h %s" {span}', capture=True)
        if r is None or getattr(r, 'pretended', False):
            return []
        if not r.ok:
            return ['(could not read the commits to check their signatures)']
        return [ln[2:] for ln in (r.stdout or '').splitlines() if ln.strip() and not ln.startswith('G ')]

    # -- a remote, read without a checkout ----------------------------------------------

    def remote_tags(self, url, env=None):
        r = self.runner.run(f'git ls-remote --tags --refs -- {shlex.quote(url)}', capture=True, env=env)
        if r is None or not r.ok or not r.stdout:
            return None
        return [line.rsplit('refs/tags/', 1)[-1].strip() for line in r.stdout.splitlines()
                if 'refs/tags/' in line]

    def remote_branches(self, url, env=None):
        r = self.runner.run(f'git ls-remote --heads -- {shlex.quote(url)}', capture=True, env=env)
        if r is None or not r.ok or not r.stdout:
            return None
        return {line.rsplit('refs/heads/', 1)[-1].strip() for line in r.stdout.splitlines()
                if 'refs/heads/' in line}

    def fetch_rev(self, url, ref, env=None, *, cache=False):
        '''Fetch `ref` from `url` into this repo's objects (FETCH_HEAD only — no working-tree change,
        no ref moved) and return its commit, or None. `cache`: the review cache's fetch (no tags,
        forced).'''
        flags = '--quiet --no-tags --force' if cache else '--quiet'
        f = self._git(f'fetch {flags} -- {shlex.quote(url)} {shlex.quote(ref)}', capture=True, env=env)
        if f is None or not f.ok:
            return None
        c = self._git('rev-parse --verify --quiet "FETCH_HEAD^{commit}"', capture=True, env=env)
        sha = (c.stdout or '').strip() if c is not None and c.ok else ''
        return sha or None

    def init_bare(self, env=None):
        '''An inert bare repo at `root`: no hook templates, so nothing in it ever runs.'''
        return self.runner.run(f'git init --quiet --bare --template= {self.dq}', capture=True, env=env)

    def init_commit(self, message):
        '''`plugin init`: a new repo on `main` with everything in it committed. The commit's result.'''
        self._git('init -q -b main', capture=False)
        self._git('add -A', capture=False)
        return self._git(f'commit -q -m {shlex.quote(message)}', capture=False)

    # -- shell fragments for the upstream-build drivers ---------------------------------

    @staticmethod
    def sh_checkout_clean(srcq, exclude):
        '''A shell test: the checkout `srcq` (quoted) has no changes outside `exclude` (a pathspec
        glob) — true too when it isn't a git checkout at all.'''
        return (f'{{ [ ! -d {srcq}/.git ] || [ -z "$(git -C {srcq} status --porcelain '
                f'--untracked-files=normal -- . ":(exclude){exclude}")" ]; }}')

    @staticmethod
    def sh_source_acquire(srcq, repoq, refq, ref, *, claim, cloned, adopted, mine, exclude, guard_msg,
                          force):
        '''The source driver's git acquisition (docs in drivers/source.py): clone-or-fetch `repoq`
        into `srcq`, then a configsys-made tree is made PRISTINE at the ref (`checkout -f`, `clean
        -xfd` sparing our markers `mine`) unless it has local changes (refused, `guard_msg`, unless
        `force`); an ADOPTED tree (`adopted` marker) gets a plain checkout + fast-forward, never a
        clean. A branch follows the REMOTE: B = the remote's default branch for HEAD (configsys-made)
        or your current branch (adopted), else the `ref:` itself when origin has such a branch; empty
        = a tag/sha, checked out as-is.'''
        dirty = (f'[ -z "$(git -C {srcq} status --porcelain --untracked-files=normal -- . '
                 f'":(exclude){exclude}")" ]')
        if ref == 'HEAD':
            pick_mine = (f'B="$(git -C {srcq} symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null '
                         f'|| {{ git -C {srcq} remote set-head origin -a >/dev/null 2>&1 && '
                         f'git -C {srcq} symbolic-ref --short refs/remotes/origin/HEAD; }})"; B="${{B#origin/}}"; ')
            pick_adopted = f'B="$(git -C {srcq} symbolic-ref --short HEAD 2>/dev/null)"; '
        else:
            pick_mine = pick_adopted = f'B={refq}; '
        on_remote = f'[ -n "$B" ] && git -C {srcq} show-ref --verify --quiet "refs/remotes/origin/$B"'
        pristine = (f'{pick_mine}if {on_remote}; then git -C {srcq} checkout -f -B "$B" "origin/$B"; '
                    f'else git -C {srcq} checkout -f {refq}; fi && '   # -f resets tracked files (a build may patch one)
                    f'git -C {srcq} clean -xfd -e {mine}')
        adopted_co = (f'{pick_adopted}if {on_remote}; then git -C {srcq} checkout "$B" && '
                      f'git -C {srcq} merge --ff-only "origin/$B"; '
                      f'elif [ {refq} != HEAD ]; then git -C {srcq} checkout {refq}; fi')
        guard = '' if force else f'{{ {dirty} || {{ {guard_msg}; exit 4; }}; }} && '
        return (f'{claim}{{ [ -d {srcq}/.git ] || {{ git clone {repoq} {srcq} && '
                f'touch {cloned}; }}; }} && '
                # a changed `repo:` re-points a tree configsys made (never your adopted one)
                f'{{ [ -e {adopted} ] || git -C {srcq} remote set-url origin {repoq}; }} && '
                f'git -C {srcq} fetch --tags --force && '
                f'if [ -e {adopted} ]; then {adopted_co}; '
                f'else {guard}{pristine}; fi')

    @staticmethod
    def sh_temp_checkout(repoq, dest, refq):
        '''Clone `repoq` (blobs on demand) into `dest` (a shell word) and check out `refq`.'''
        return (f'git clone --quiet --filter=blob:none {repoq} {dest} && '
                f'git -C {dest} checkout --quiet {refq}')

    @staticmethod
    def sh_shallow_clone(urlq, dest):
        '''A depth-1 clone of `urlq` into `dest` (a shell word).'''
        return f'git clone --depth 1 {urlq} {dest}'


Git.sync_class = GitSync
