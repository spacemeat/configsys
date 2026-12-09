---
name: add-vcs
description: Checklist for adding a version-control system to configsys — a new backend pair (`Vcs` + `VcsSync`) in core (configsys/vcs/) or in a trusted code plugin (`register_vcs`). Covers the contract (REQUIRED methods, capabilities, the held-change base for systems where committing publishes, the build half), how the system is recognized (markers, URL prefixes, `vcs-preference:`), every place core lists the systems, the docs, and the tests (a real tool in test/run-vcs-in-podman.sh). Use when the user says "/add-vcs <name>", asks to support Breezy/bzr, Pijul, darcs or another system, or changes what an existing backend promises. test/test_vcs_inventory.py enforces this checklist.
---

# add-vcs — a new version-control system

Every version-control operation configsys performs goes through a backend in `configsys/vcs/`: a
`Vcs` subclass (the repository half — the primary's journal commits, push/combine, log, undo, the
review) and a `VcsSync` subclass (the sync half — clone, update, check out a ref, read a remote's
refs, and the shell fragments a source build splices in). The contract, and the frozen list of what
a plugin may rely on, is the docstring of `configsys/vcs/base.py`; `docs/plugins.md` §8a says how
the primary's flows use it. This is the checklist; `test/test_vcs_inventory.py` is the alarm.

**Core or plugin?** Core ships what most people will meet (git, Mercurial, Jujutsu, Fossil,
Subversion, CVS, Perforce). A rarer system (Breezy/bzr, Pijul, darcs) belongs in a code plugin:
the same classes, registered with `register_vcs` — §6.

## 1. Research the system first

For the system, establish (and write down in the module docstring):
- how a checkout is recognized (`markers`: `.hg`, `_darcs`, …) and how its URLs say it (`url_prefixes`
  its tool takes as they are — `svn://`; a `<name>+<url>` form always works);
- **does a commit stay local?** Yes → the distributed shape (`LOCAL_COMMITS`; model it on
  `vcs/hg.py` or `vcs/fossil.py`). No (commit = publish) → subclass `held.HeldVcs` and implement only
  its primitives (`_base`, `_modified`, `_base_show`, `_rev_show`, `_remote_fetch`, `_pristine` /
  `_clear`, `_update_to`, `_publish`, `_forget`); model it on `vcs/svn.py`;
- how to run it non-interactively (no credential prompt: the env `noninteractive_env` returns), how
  to make its output parseable (`HGPLAIN=1`, `LC_ALL=C`, a machine format like `--xml` / `-G`), and
  which env variables could point it at another repository (scrub them);
- its merge story: a merge-tool hook the structural `.hu` merge can plug into for one command
  (`MERGE_TOOL`), or not (primarygit then settles conflicted `.hu` files from the three sides);
- signatures configsys could check (`SIGNATURES`) — almost always not: fail closed
  (`unsigned_commits`' default);
- the catalog component that installs its tool (`component`) — add one with `/add-component` if
  the catalog has none.

## 2. The backend pair

- `class X(Vcs)`: `name` (the `vcs:` value — a lowercase word), `label`, `tool`, `component`,
  `markers`, `capabilities` (a subset of `base.CAPABILITIES`; only what it really backs — callers
  ask before offering a feature), `sync_class`. Implement every name in `Vcs.REQUIRED`; override the
  optional ones where the default is wrong for this system.
- `class XSync(VcsSync)`: `vcs_class = X`; every name in `VcsSync.REQUIRED`; `here_rev`,
  `remote_refs_need_checkout`, `default_branch_names` when the defaults don't fit; `refusal` /
  `forget` if the system keeps state outside the checkout (Perforce's client); `init_commit` if it
  has `LOCAL_COMMITS` (`plugin init`).
- **Every call is an argv list** (`base.run`) in the repository half, and every write in the sync
  half goes through `self.runner.run` (so `--pretend` echoes it). Never `shell=True` with a
  user-controlled string; quote every shell word (`shlex.quote`).
- **The build half** (upstream builds, drivers/source.py and go_install.py): set `builds = True` and
  implement `VcsSync.BUILD_METHODS` (`sh_is_tree`, `sh_tree_clean`, `sh_build_acquire`,
  `sh_temp_checkout`) — a configsys-made tree PRISTINE at the ref (local edits refused unless
  `force`, every untracked and ignored file gone but `keep`), an adopted tree only updated; `go_builds`
  only when Go stamps the system; `tree_moved` when the system can't re-point a tree. Or leave
  `builds = False` and say why in `build_refusal`.
- `vcs.contract_gaps(X)` must be `[]` — it is what `register_vcs` refuses on.

## 3. Wire it into core (a core backend only)

- `configsys/vcs/__init__.py`: import it, add it to `BACKENDS`.
- `configsys/vcs/base.py`: a `System(...)` row in `SYSTEMS` and its place in `DEFAULT_PREFERENCE`
  (the default `vcs-preference:` order — where it ranks when a source names no system).
- Nothing else lists systems: primarygit, review.py, plugins.py and the drivers are backend-neutral
  (`test_vcs_backends` fails when a caller reaches past the base contract). If the system needs
  something the contract lacks, add it to the base class (and its frozen list) — never an
  `isinstance` / `name == 'x'` branch in a caller.

## 4. Tests

- `test/test_vcs_<name>.py`: the primary scenarios every backend's file has — journal commits,
  push, combine (`.hu` key by key, a conflict asked), stop, hand edits kept, undo (drop / revert),
  review, `plugin sync` (kept / updated), `primary-verify: signed` refused (fail closed), `--pretend`.
  Copy the closest backend's file and adapt (`test_vcs_hg.py` distributed, `test_vcs_svn.py` held).
- `test/test_vcs_builds.py`: add an `Upstream` subclass to `SYSTEMS` when it `builds`.
- A tool the host lacks: install it in `test/Containerfile.vcs` and add the file to the default list
  in `test/run-vcs-in-podman.sh` (and the version echo). Mark the file `skipif` the tool is missing.
- Run `bash test/run-vcs-in-podman.sh` and the host suite.

## 5. Docs

- `docs/plugins.md`: the systems table in §4 ("Version control"), the per-system notes in §8 (how a
  primary kept in it behaves), §8a (how its backend is built).
- `docs/config-format.md`: `vcs-preference` (its default list), the plugins entry `vcs:` / source
  forms, the source binding's `vcs:`.
- CLAUDE.md: the systems named in the vcs paragraph.
- README: where the systems are listed.

## 6. A plugin backend

The same classes in the plugin's `code:` module, registered by exporting `VCS = [X]` (`plugins.load_code`
registers it once the plugin is trusted; or call
`configsys.plugins.register_vcs(X)` at import). Import only the frozen surface:
`from configsys.plugins import Vcs, VcsSync, Combine, register_vcs` (plus `configsys.vcs.base`'s
helpers named in its frozen list: `run`, `Result`, `err`, `exe`, `keep_re`, the capability names;
`configsys.vcs.held.HeldVcs` for a held system is NOT frozen yet — copy what you need). A plugin
system also declares `url_prefixes` / `speaks_git` on the class (core's come from `SYSTEMS`). Its
name may not be a core system's. The plugin itself must be trusted (`configsys plugin trust`) and is
synced by a core system (git). Limits: a checkout of a plugin system hashes its metadata as content,
so a code plugin synced through it needs re-trust after a sync (docs/plugins.md §7b).
