# VCS backends — git behind a `Vcs` class, plus hg, fossil, jj, svn, cvs and p4

> **Status: DONE** — finished 2026-12-09. Decisions locked 2026-12-08; phases 0 (git behind
> `configsys/vcs/`), 1 (detection, `vcs-preference:`, `vcs:`, jujutsu), 2 (hg, jj, fossil — primary +
> plugin sync), 3 (held changes; svn, cvs, p4), 4 (upstream builds), 5 (ABI freeze) and 6 (docs)
> all shipped. Lives on in: docs/plugins.md (§4 the systems table, §7b `register_vcs`, §8 a primary
> per system, §8a how it is built), docs/config-format.md (`vcs-preference`, `vcs:`),
> docs/routing-model.md §3 (a build binding's `vcs:`), and the `/add-vcs` skill.

## Goal

Every version-control operation configsys performs goes through one `Vcs` base class with a
subclass per system, and each repo configsys touches is driven by the system it actually uses. A
primary kept in Mercurial syncs, records configsys's edits, pushes, undoes and shows its log through
`hg`. A plugin can come from a Fossil or Subversion URL. A source build can clone an hg upstream. The
VCS tool does not have to be a configsys-managed component: configsys uses whatever is on PATH, and
names the component (`cfs install mercurial`) when it is missing.

## Where git is used today (the surface to move)

| user | what | how it calls git now |
|---|---|---|
| `primarygit` (~1750 lines) | write journal + commit, state (↑↓●), fetch, push/combine (merge driver, rebase/replay, stash), undo (revert), log, signature checks, `local_work` | all through `PrimaryRepo` (argv, scrubbed env, pathspecs on stdin) |
| `plugins._git_transport`, `latest_ref`, `fetch_ref`, `review_fetch`, `unsigned_commits`, `_set_push_remote` | clone/fetch/checkout at a ref, ls-remote for `--latest`, review cache (an inert bare repo), push URL → ssh | runner shell strings |
| `review.py` | `plugin diff` (show/diff/ls-files/log between two commits) | `PrimaryRepo` |
| `humerge.main` | git's merge-driver protocol around the structural `.hu` merge | `git merge-file` |
| `cli/plugin.py` | `plugin init` (`git init -b main`, add, commit) | runner |
| `drivers/source.py`, `drivers/go_install.py` | clone/fetch/force-checkout/`clean -xfd` an upstream | runner shell strings |
| `drivers/aur.py` | clone an AUR package | stays git (AUR *is* git) |
| `reportgen._git_rev` | configsys's own revision for a report | stays git (configsys is cloned from git) |

Subcommands in use: rev-parse, checkout, remote, log, rev-list, add, symbolic-ref, stash, fetch,
rm, reset, revert, merge, diff, commit, status, show, push, merge-base, config, rebase, merge-file,
ls-tree, ls-files, init, for-each-ref, diff-tree, clean, checkout-index, branch, …

## Locked decisions

1. **Backends:** git, hg, fossil, jj (distributed); svn, cvs, p4 (centralized). Breezy/bzr, pijul
   and darcs are left to plugin-registered backends (decision 9). jj needs a new `jujutsu` catalog
   component; the others exist (git, mercurial, fossil, subversion, cvs, perforce).
2. **Centralized systems hold changes until push.** Where commit = publish (svn, cvs, p4), the write
   journal's "commit" records a **held change** instead: the paths it wrote plus the action's message,
   kept in `<state>/vcs-held/<plugin>/` (on p4, the changes also sit in one numbered pending
   changelist). `plugin push` = update, then one server commit of every held change, the message
   listing each action. Nothing leaves the machine before a push, exactly as with git; the ↑ count
   counts held changes. The hand-edit rule is unchanged: a recorded file that already had changes of
   yours is left out, and named.
3. **Scope: everything** except AUR and configsys's own revision — the primary, every plugin sync,
   review, `plugin init`, latest-ref, and upstream builds (a `vcs:` field on source and go-install
   bindings).
4. **Detection:** an existing checkout is read from disk (`.git`, `.hg`, `.jj`, `.fslckout` /
   `_FOSSIL_`, `.svn`, `CVS/`, p4 via `P4CONFIG` / `p4 -d DIR where`). Before a first clone the source
   says it: a scheme (`hg+https://`, `hg+ssh://`, `svn://`, `svn+ssh://`, `svn+https://`,
   `fossil+https://`, `cvs:` / a `:pserver:` / `:ext:` root, `p4:`), or an optional `vcs:` on the
   `plugins:` entry. A declared `vcs:` that disagrees with the checkout is a `check` warning (the disk
   wins — it's what's there).
5. **`vcs-preference:`** — a machine setting, nature uniform, default `[ git jj hg fossil svn p4 cvs ]`.
   It decides (a) which system drives a checkout that holds two (jj colocated with `.git`, hg-git),
   and (b) what clones a source that names no system (its first entry). Unmarked URLs are never
   probed with each tool in turn. git first keeps today's behavior; a jj user puts jj ahead of git.
6. **p4 gets a client per plugin per machine:** `configsys-<plugin>-<machine>` (sanitized to p4's
   client-name rules), root = the plugin dir, view = the depot path, `Host:` set so p4 refuses it
   anywhere else, `Options: allwrite` so files are writable for configsys's writers. configsys says
   it created the client, and `plugin remove` deletes only a client configsys created. Refused while
   `machine:` is the default `this-machine` (two boxes would share one client).
7. **CVS depth: sync + held changes.** Checkout/update, held changes, push (update then commit).
   Undo only before a push; log and review diffs are declined with a message (no repository-wide
   revisions to read them from).
8. **Naming:** VCS, not RCS (RCS is itself a tool). Class `Vcs`, field `vcs:`, setting
   `vcs-preference:`, module `configsys/vcs/`.
9. **Plugin ABI:** the `Vcs` base class and `register_vcs(name, cls)` join the frozen ABI, pinned by
   `test/test_abi_surface.py`. `register_transport` stays for sources that are not a VCS (tarball,
   OCI).

10. **Held changes live in the state dir**, not the repo, so a machine reinstall that loses the state
    dir loses them (rare: they're meant to be pushed soon). `plugin push`, the ↑ chip and `plugin
    remove` keep reminding you while any are held. If this turns muddy in practice, revisit (e.g.
    keep them in a configsys-owned dir inside the checkout).
11. **`plugin set-source` may change a plugin's VCS** (git → hg, svn → fossil, …). Same remote, new
    URL: it still re-points the clone in place (`_retarget_clone`). A different VCS: it takes `plugin
    add --replace`'s retarget path instead — move the old clone aside, clone the new source with its
    VCS, restore the old clone if that fails, drop the old declaration only once the new one syncs.
    `local_work` becomes VCS-aware and counts held changes, so unpushed work in the old clone is kept
    (`<name>.replaced-<stamp>`), never deleted. The old system's history is NOT converted (that's
    `hg convert` / `git-remote-hg` territory, the user's to run first); configsys says so.

## Defaults (proposed; veto any)

- **Fail closed on missing capability.** `primary-verify: signed` on a system that can't verify
  signatures (svn, cvs, p4; hg/fossil only where their signing is configured) refuses the sync and
  says why — never a silent skip. Same for `primary-trust: signed`.
- **Structural `.hu` merge** plugs into each system's merge-tool hook, set per command and never
  configured permanently: git (merge driver, today), hg (`--config merge-tools.configsys.*` +
  `merge-patterns`), jj (`--config merge-tools.configsys.*`, `jj resolve --tool`), svn
  (`--diff3-cmd` wrapper). Fossil and cvs fall back to the existing per-file conflict prompts.
  `humerge.main` keeps git's argv protocol; each backend adapts its own call into it.
- **A missing tool is never installed for you.** The error names the catalog component. A source /
  go-install binding with `vcs: hg` must also `requires: mercurial`; `routecheck` lints one that
  doesn't (as it should for `requires: git` today).
- **Undo before a push on a centralized system** restores each file from configsys's own pre-action
  copy (saved in the held change), so undoing the newest action doesn't also discard earlier held
  ones on the same file. svn undo after a push = `svn merge -c -N` + commit (held, like any change);
  p4 = `p4 undo`; cvs declines.
- **p4 writers:** `will_write(path)` (already called before every write into the primary) also calls
  `vcs.prepare_write(path)` — `p4 edit` on a read-only file in a workspace configsys didn't create.
  New/removed files are opened at commit time with `p4 reconcile` over the recorded paths only.
- **Credentials stay each tool's own:** non-interactive env per system for background fetches (git
  `GIT_TERMINAL_PROMPT=0` + ssh BatchMode, hg `--noninteractive` + `ui.ssh` BatchMode, svn
  `--non-interactive`, fossil none needed, p4 `P4PASSWD` never set by configsys — a missing ticket is
  an error saying `p4 login`). `CONFIGSYS_GIT_TOKEN` stays git-only (github:/gitlab: shorthands).
- **The `github:` / `gitlab:` shorthands stay git.** Other hosts' shorthands are a later nicety.
- **Every VCS call is an argv list with a scrubbed env** (the `PrimaryRepo` discipline extended):
  each backend declares the env it drops (git's repo-locating `GIT_DIR`…; `CVSROOT` when a checkout
  names its own root; `P4CLIENT`/`P4PORT` overridden by explicit `-c`/`-p` flags) and the env it
  sets for parseable output (`HGPLAIN=1`; `LC_ALL=C` for svn/cvs/p4). Writes still go through
  `ctx.runner` so `--pretend` echoes them.

## Design sketch

```
configsys/vcs/
  base.py      Vcs (frozen ABI), Capability flags, VcsResult, detect(), for_source(), registry
  git.py       Git      — today's PrimaryRepo + the plugin transport's commands, moved
  hg.py        Mercurial
  jj.py        Jujutsu  (jj git clone/fetch/push; its working copy is a commit — `jj commit PATHS`)
  fossil.py    Fossil   (clone FILE.fossil + open; autosync OFF so commit stays local)
  svn.py       Subversion   (held changes)
  cvs.py       Cvs          (held changes)
  p4.py        Perforce     (held changes in a pending changelist; client management)
  held.py      the held-change store shared by the centralized backends
```

`Vcs` has two halves, so a driver can depend on only what it needs:

- **Fetch half** (source/go-install/every plugin sync): `clone(url, dest, ref)`, `update(dest)`,
  `checkout(dest, ref, force=False)`, `clean(dest)` (pristine for a rebuild), `is_dirty(dest)`,
  `remote_refs(url)` (latest-ref: tags + default branch), `current_rev(dest)`.
- **Repo half** (the primary; plugin review): `status`/`dirty`, `branch`/`tracking`,
  `ahead_behind`, `commit(paths, message, ident)` (or hold), `fetch`, `incoming`, `push`, `combine`
  (merge/rebase with the structural merge), `log(n)`, `undo(change)`, `diff(base, target)` /
  `show(rev, path)` / `new_files` (review), `verify_signatures(range)`, `local_work`, `init`.

Each subclass declares `capabilities` (`local_commits`, `branches`, `signatures`, `merge_tool`,
`history`, `review_diff`, `undo_after_push`); callers ask before offering a feature and say plainly
when the primary's system can't do it. `primarygit` becomes `primary.py` (the journal, Question/
PushUI flow and messages stay; every git call becomes a `Vcs` call), and `primarygit` names keep
resolving through the PEP 562 `_MOVED` shim the CLI and TUI already use, so `Driver.will_write`
and plugins don't break.

## Phases

0. **Extract git.** *(done)* Introduce `configsys/vcs/` with `Vcs` + `Git`; move every git call site
   (PrimaryRepo, the plugin transport, review, plugin init, source, go-install) behind it with **no
   behavior change** — the full suite and `test/routing_golden.json` unchanged, the pretend sweeps
   green. Capability flags and the two halves land here, shaped by git.
   *As built:* `configsys/vcs/{base,git}.py` — `Vcs` (repository half: `primarygit.PrimaryRepo` moved
   in, plus `head`, `push_url`, `count`, `unshared_work`, `has_identity`, `commit_paths`,
   `signature`/`head_signed`, `fetch`) and `VcsSync` (sync half through the runner: clone, update,
   checkout, sync_target, unsigned_commits, remote tags/branches, fetch_rev, the review cache,
   `plugin init`, origin/push URLs, and the `sh_*` fragments for source/go-install/aur). plugins.py,
   review.py, humerge, reportgen, `--version`, `plugin init`/set-source and the three drivers are
   thin callers; every rendered command was checked byte-identical against the previous commit.
   `test/test_vcs_backends.py` pins the contract and fails on a git command spelled outside
   `configsys/vcs/`. **Left for phase 2:** primarygit's push / combine / undo / log flows still speak
   git through `repo.git(...)` (inside the backend's runner, but not yet behind contract methods);
   they move behind `Vcs` methods once hg gives the contract a second shape. User-facing hints that
   name git commands (`git -C … log`) likewise become per-backend then.
1. **Detection + settings.** *(done)* (+ decision 11: `set-source` across VCSes, VCS-aware `local_work`.)
   `detect()` from disk with `vcs-preference:` tie-breaks, `for_source()`
   from schemes and the `vcs:` plugin-entry field, the `check` mismatch warning, the setting row,
   missing-tool errors naming the component, the `jujutsu` component.
   *As built:* `vcs.SYSTEMS` (base.py — every system by sight: label, tool, component, markers, the
   URL prefixes its tool takes, whether it speaks git) apart from `vcs.BACKENDS` (what's driven);
   `detect` / `present` / `for_source` / `unsupported` / `System.missing`; automatic choices (an
   unmarked URL, a two-system checkout) pick only DRIVEN systems, so putting jj first can't break git
   syncs before the jj backend exists, while an explicit `vcs:`, scheme or `.hg` checkout of an
   undriven system is reported (`plugins.vcs_refusal` -> `failed (…)`, nothing run). `vcs:` on
   plugins entries (`_decl` / `_emit_decl` / `upsert_decl`, `plugin add --vcs`, `set-source --vcs`);
   `vcs-preference` setting row + `Config.vcs_preference`, threaded into `plugins.sync`; `check`:
   `plugins.vcs_warnings` (unknown `vcs:`, undriven entry/checkout, `vcs:` vs checkout) + unknown
   preference names; `local_work` counts an undriven checkout as work; `set-source` across systems
   = `plugin add --replace` (`cli.plugin._crosses_vcs`); `git+https://` stripped for git; content
   hash skips every backend's markers. `jujutsu` (+ `-dotfiles`, `-glue`): native on Arch, Alpine,
   Void, Tumbleweed, atomic (brew `jj`); static musl tarball; brew; cargo `jj-cli` never-auto —
   names probed in podman 2026-12-08. Tests: test/test_vcs_detect.py.
   **Note for phase 2:** `System.installed()` asks PATH only, so a tarball-installed `jj` (aliased
   by its glue, not on PATH) reads as missing to configsys — look in the component's install
   location too.
2. **Distributed backends:** *(done)* hg, fossil, jj — full primary support (journal commits,
   push/combine with the structural merge where the tool allows, undo, log, review) and plugin sync.
   *As built:* primarygit's flows lifted behind contract methods (`Vcs`: `tracking`, `count_head`,
   `local_ids`, `log_entries`, `log_lines`, `outgoing_files`, `added_files`, `show`, `resolve`,
   `merge_base`, `count_between`, `diff`, `untracked`, `switch_branch`, `detach`, `push`,
   `set_upstream`, `reset_keep`, `drop_head`, `revert`, `discard`, `combine`, and the hint methods
   that name each tool's own commands) and a `Combine` object per backend (`set_aside` → `replay` →
   per conflict `stage` + `take`/`write`/`mark` → `finish` | `restore` → `bring_back` → `cleanup`);
   primarygit, review.py and plugins.py are backend-neutral (`primarygit._open`, `plugins._sync_half`).
   Revisions are opaque strings in each backend's vocabulary. `vcs/hg.py`: the remote's tip is the
   newest PUBLIC changeset; combine = `hg merge` (never rebase — it strips) with humerge wired as
   the `*.hu` merge tool for that command, edits in a named shelve; drop = `debugstrip` (backup
   bundle). `vcs/jj.py`: colocated clones of git remotes, a bookmark moved over each commit, the
   remote tip `<bookmark>@origin`; combine = a merge commit (`jj new head remote`), restore =
   `jj op restore`; drop = `abandon`. `vcs/fossil.py`: the repository file inside the checkout
   (`.configsys.fossil`), autosync off, reads through `fossil sql --readonly`; the remote tip = the
   newest check-in on the branch not in `unsent`; combine = `fossil merge` with edits in `fossil
   stash` (delete-vs-change files, which `fossil merge` settles silently, are asked about); drop =
   `purge` (graveyard). jj and fossil `.hu` conflicts are settled by primarygit's structural merge
   from the three sides; `revert` without a usable native one = `Vcs.revert_by_merge`;
   `Vcs.diff_of` builds git-style text where the tool has no git diff format. `vcs/merge3.py`: a
   pure-Python diff3 for machines without git (humerge falls back to it). `vcs.use_preference` /
   `vcs.use_tool_dirs` (set when the config loads) make every lookup see `vcs-preference:` and find a
   tool off PATH (Homebrew's bin, `<app dir>/<component>`) — the phase-1 note's tarball jj. `plugin
   init` uses the first driven system of `vcs-preference:`; a local Fossil repository FILE is
   recognised as a fossil source. Signatures: none of the three is checked (`primary-verify:
   signed` refuses them — fail closed). Tests: test/test_vcs_{hg,jj,fossil,merge3}.py (the same
   primary scenarios per backend); hg runs on the host, jj and fossil in `test/run-vcs-in-podman.sh`
   (Arch's packages: hg 7.2, jj 0.48, fossil 2.28; the host suite skips a tool it lacks).
3. **Held changes + centralized backends:** *(done)* `held.py`, then svn, cvs (decision 7's depth), p4
   (client management, `prepare_write`, pending changelist).
   *As built:* `vcs/held.py` — `HeldStore` (`<state>/vcs-held/<name>/`: `changes.json`, `blobs/<sha256>`,
   `remote.json` = what the last fetch learned, `combine.json` = the last combine until pushed) and
   `HeldVcs`, which implements the WHOLE `Vcs` contract over held changes so primarygit / review /
   plugins needed no held-specific branch: a held change is a revision `held-N` on top of the base
   (the server revision the checkout sits at), `dirty()` = files that differ from what is held (else
   from the base), `commit_paths` records before/after bytes, `push` = one `_publish` of every
   outgoing path (a held file you edited again is sent as held, then your edit put back), `drop_head`
   = the newest held change's files back (three-way over anything since), `revert` =
   `revert_by_merge` (a pushed svn/p4 revision too — held as `Undo: …`). The combine is NOT the tool's
   update-with-conflicts: `HeldCombine` merges each file both sides changed in Python (humerge for
   `.hu`, merge3 otherwise; markers written for an edit by hand), asks the rest, and only `finish`
   clears the settled files, `_update_to`s the tip and writes the results — a Stop changes nothing.
   "Don't push" after a combine: `head()` carries `~c` while `combine.json` exists, so primarygit's
   `reset_keep` runs `_uncombine` (back to the old base, the held bytes restored) — CVS can't move an
   update back and says so (`_can_take_back`; primarygit omits the hand-hint when a backend has none).
   Backends supply primitives only (`_base`, `_modified`, `_base_show`, `_rev_show`, `_remote_fetch`,
   `_pristine`/`_clear`, `_update_to`, `_publish`, `_forget`). `vcs/svn.py` (`--xml`, `r<N>`, the
   pristine copy for the base, `svn add --parents`/`rm` then one `commit --depth empty`, the standard
   layout gives `ref:` its meaning, `dir_name` drops `trunk`). `vcs/cvs.py` (`CVS/Entries` mtimes
   for what changed, `cvs:<digest>` as the revision, a base copy kept by `prepare_write` — now called
   from `will_write` for every backend, `Vcs.prepare_write` no-op by default — dry-run update for the
   tip, ↓ counts files; no server history: `plugin log` lists held changes, a pushed change isn't
   undoable). `vcs/p4.py` (`-G` reads, `-s` writes, `p4:<port>//depot/path` sources, the client
   `configsys-<plugin>-<machine>` made by `P4Sync.clone` with `allwrite` + `Host:`, recorded in the
   checkout's `.p4config`; `refusal` while `machine:` is unset; held files opened into ONE numbered
   changelist at push — `reconcile` over the recorded paths only — rather than while held; `forget`
   drops a client configsys made, via `plugins.forget_checkout` before `plugin remove` deletes a
   checkout; held dirs follow a retargeted clone, `held.move_held`). Also: `plugin init` picks the
   first preferred system with LOCAL_COMMITS; a VCS-named source is never a local path
   (`plugins._local_source_path`), and `svn+file:` / `:local:` sources count as this machine's;
   `latest_ref` accepts an svn source's `trunk`. Tests: test/test_vcs_{svn,cvs,p4}.py — svn on the
   host; cvs (Arch's 1.11.23) and p4 (Perforce's r24.2 p4 + p4d, a server per test over an `rsh:`
   port) in `test/run-vcs-in-podman.sh`; test_vcs_detect's "undriven" cases now remove svn's backend
   (every known system has one).
4. **Upstream builds:** *(done)* `vcs:` on source and go-install bindings (+ the `requires:` lint),
   using the fetch half.
   *As built:* `VcsSync` gained the build half — `builds` / `go_builds` / `build_refusal`, and the
   shell fragments `sh_is_tree`, `sh_tree_clean(src, keep)`, `sh_build_acquire(src, url, ref, *,
   claim, cloned, adopted, keep, guard_msg, force)`, `sh_temp_checkout(url, dest, ref)`, plus
   `go_ref` (svn: a pseudo-version's padded revision → `rN`) and `tree_moved` (svn: another
   repository root; cvs: another root or module) — exempt from the contract test where `builds` is
   False. git's fragments are the old `sh_source_acquire` / `sh_checkout_clean` /
   `sh_temp_checkout` (byte-identical commands); hg (`pull URL` + `update --clean` + `purge --all`;
   adopted: `update --check`), fossil (repository file inside the tree with its own default user
   `configsys` so a pull never asks who you are, `pull URL` — remembered, so it re-points —
   `checkout --force`, `clean --dotfiles --ignore '' --keep`), svn (`revert -R` + `cleanup
   --remove-unversioned --remove-ignored` with configsys's markers moved aside, then `switch`; a
   ref is `rN` or a branch/tag beside `trunk`, probed branch-first), cvs (`update -C -d -P` then
   a walk removing what `CVS/Entries` doesn't list — `-I !` doesn't override a `.cvsignore`;
   `go_builds` False). jj (a git remote: build it with `vcs: git`; no clean) and p4 (a client per
   build tree per machine — not worth it) refuse. `vcs.upstream(url, declared)`: `vcs:` > the URL's
   scheme > git — deliberately NOT `vcs-preference` (route data is portable). `vcs.build_refusal`.
   `Source._upstream`: a fresh tree uses the route's system; a tree that isn't configsys's (adopted,
   legacy, about to be adopted) is driven by the system on disk; a configsys-made tree under
   another system or `tree_moved` is re-cloned, guarded by the OLD system's clean test (unless
   --force), markers carried over through a mktemp dir. Uninstall's clean test is the disk's
   system's. `routecheck.build_upstream` / `build_upstream_issues` (`vcs-build` for a system that
   can't build, `vcs-requires` when the binding's + component's + driver's requires lack the
   system's component — the source driver requires git, so git upstreams stay quiet). floorderive
   stays GitHub-only. Tests: test/test_vcs_builds.py (the same six real scenarios per system — git,
   hg, svn on the host; fossil, cvs in `test/run-vcs-in-podman.sh` — plus pretend command shapes,
   refusals, the go checkout per system, the lint).
5. **ABI freeze:** `register_vcs`, the `Vcs` docstring's frozen list, `test_abi_surface`,
   docs/plugins.md §7a, `/add-driver`-style checklist for a new backend (and an inventory test like
   `test_driver_inventory`). *As built (2026-12-09):* the freeze first COMPLETED the base contract —
   callers had been reaching past it (`repo.fetch`, `sync.default_branch` / `follows_branch` /
   `sync_target` / `unsigned_commits` / `fetch_rev` / `push_url` / `set_push_url` / `init_commit` /
   `ensure_branch`, an `isinstance(sync, GitSync)` in `plugins.ensure_branch`, `system == 'git'`
   branches in `_git_transport` / `latest_ref`), now base declarations (abstract, or a default:
   `unsigned_commits` fails closed, `ensure_branch` reads the branch, `here_rev` /
   `remote_refs_need_checkout` / `default_branch_names` as class data), and
   `test_vcs_backends` fails when non-vcs code calls a backend method the base doesn't declare.
   `Vcs.REQUIRED` / `VcsSync.REQUIRED` (pinned equal to the base's NotImplementedError set) are what
   `register_vcs(cls)` checks (`vcs.contract_gaps`) — ONE argument, not decision 9's `(name, cls)`:
   the class carries its name, like `register_driver`. It also refuses a core name, a malformed
   name, empty markers, unknown capabilities and an unlinked sync class; a registered system joins
   every lookup after core's (`vcs.known` — `preference_order`, `present`, `for_source`, `upstream`).
   A code plugin exports `VCS = [cls]` (`plugins.load_code`, two plugins claiming one name = a
   conflict); `Context.config` loads trusted plugin code so a plugin system is known to every
   command; `--vcs` is validated against `vcs.SYSTEMS` after that, not by argparse `choices`.
   configsys.plugins re-exports `Vcs`, `VcsSync`, `Combine`, `register_vcs`; the frozen list is
   `configsys/vcs/base.py`'s docstring, pinned by `test_abi_surface.py`; docs are plugins.md §7b
   (§7a is the Driver surface). No ABI bump (one user, unreleased). `/add-vcs` skill +
   `test/test_vcs_inventory.py` (catalog component, scenario file, podman list, build scenarios,
   docs table, CLAUDE.md). Limit: a plugin system's markers are not skipped by the content hash
   (that set is fixed at import, so identity can't depend on load order).
6. **Docs:** docs/plugins.md (sources, primary per VCS, capability table), config-format.md
   (`vcs-preference:`, `vcs:`), routing-model (source `vcs:`), README, CLAUDE.md, glossary (VCS,
   held change). *As built:* the systems table in plugins.md §4, the `vcs` glossary term, README's
   "Version control" paragraph under Plugins.

## Testing

- Unit: each backend against local repos made in the test's temp dir — hg, fossil, svn (`file://`
  repo via `svnadmin create`), cvs (`:local:` root), jj (`jj git init`). Marked to skip when that tool
  isn't installed (none are installed in the hermetic suite by default — they're `real_runner`
  tests behind a tool check).
- p4: needs `p4d` (free for small use) — a podman harness `test/run-vcs-in-podman.sh` that installs
  every tool and runs the backend suite plus a primary round-trip (sync → configsys edit → push →
  second machine sync → undo) per system.
- Pretend sweep: every new write path (held store, p4 client create/delete) under `--pretend`.

## Parked

- Hosting shorthands beyond github:/gitlab: (`sourcehut:`, `chiselapp:`).
- A native jj merge-tool for `.hu` (`jj resolve --tool`): phase 2 settles jj's conflicted `.hu`
  files in the merge commit's working copy with the structural merge from the three sides, which
  works; a merge tool would only save the conflicted state jj records in between.
- Breezy/bzr, pijul, darcs as core backends (plugin territory, decision 9).
- Signed-commit verification for hg/fossil beyond what their own tools report.
