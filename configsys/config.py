'''config.py — the per-machine settings (picks, pins, scope, …) + profile definitions, over the
layer stack.

Reads from the shared layer engine (layers.py): the repo config.hu is the base, plugins (the
primary last) sit above it, an included file sits below the file that includes it, and the top
config ~/.config/configsys/configsys.hu wins. `picks:` (the component × machine matrix — what this
machine installs, `requested()`), `pins:`, `scope:` and the other machine SETTINGS are read only from
the machine-role layers (repo / primary / top config, _MACHINE_ROLES), never an include or an
ordinary plugin. `profiles:` are DEFINITIONS — read-only browse lenses merged per name across every
layer, never an install set. Values flatten to leaf names.
'''

import os

from . import layers
from .errors import ConfigError

# Layer roles that may set MACHINE settings (picks / scope / pins / … — layers.MACHINE_SETTING_SECTIONS), lowest
# precedence first: the repo baseline, then a top-config-designated `primary` plugin (your
# portable personal defaults), then this machine's top user config (which overrides). Ordinary
# `plugin`/`include` layers are excluded — a shared plugin can't seize machine control
# unless the local top config explicitly grants it `primary`.
_MACHINE_ROLES = ('repo', 'primary', 'user')


_leaves = layers.leaves          # flatten a profile / picks / list value to its leaf names


def _selected_machine(layer_list):
    # top config ONLY (layers.TOP_CONFIG_ONLY): a primary's `machine:` would name every box it syncs to
    v = layers.merge_scalar(layer_list, 'machine', ('user',))
    return v.strip() if isinstance(v, str) and v.strip() else None


def _split_term(term):
    '''A profile-list entry -> (op, name). `+foo` includes profile foo (its members join, live);
    `~foo` removes a component or excludes a subprofile; a bare name adds a component.'''
    t = str(term)
    if t[:1] == '+':
        return '+', t[1:]
    if t[:1] == '~':
        return '~', t[1:]
    return '', t



def _cached(fn):
    """Memoize a no-argument Config view: a Config is rebuilt (never mutated) on every edit, so the
    merged map is computed once per instance (C3: `is_new` over the catalog re-merged two views
    per component — 77 ms vs 0.9 ms). Each call returns a fresh shallow copy, so a caller that
    edits the result never edits the cache."""
    import copy
    name = fn.__name__

    def wrapper(self):
        cache = self.__dict__.setdefault('_view_cache', {})
        if name not in cache:
            cache[name] = fn(self)
        v = cache[name]
        if isinstance(v, dict):
            return {k: (list(x) if isinstance(x, list) else x) for k, x in v.items()}
        if isinstance(v, (set, list)):
            return type(v)(v)
        return copy.copy(v)
    wrapper.__name__, wrapper.__doc__ = name, fn.__doc__
    return wrapper

class Config:
    def __init__(self, layer_list):
        self._layers = layer_list
        self._machine_override = None  # `--machine` working-target selector (set by load())
        self.load_warnings = []       # files SKIPPED while loading (set by load()); see diagnostics
        # Per-name chain of same-named definitions across layers, ascending precedence:
        #   name -> [(layer_index, value, source_path), ...]
        # This preserves the shadowed (lower-layer) definitions, so a higher layer can amend a
        # profile in place via a `+self` include (super semantics).
        self._chain = {}
        for i, layer in enumerate(layer_list):
            sec = layer.data.get('profiles')
            if isinstance(sec, dict):
                for name, val in sec.items():
                    self._chain.setdefault(name, []).append((i, val, layer.path))
        # `!all` is a built-in synthetic profile = every defined component. The universe lives in
        # routes (not config), so it's supplied lazily by the app; None until then.
        self._universe_provider = None

    ALL_PROFILE = '!all'          # the built-in browse-everything profile (keyword-namespaced, like !uninstall)

    @classmethod
    def load(cls, paths, plugin_files=(), machine=None):
        roots = [(paths.config_file, 'repo')]
        roots += [p if isinstance(p, (tuple, list)) else (p, 'plugin')   # (path, role)
                  for p in plugin_files]
        roots.append((paths.user_config_file, 'user'))
        layer_list, warns = layers.expand_tolerant(roots, {'plugin', 'primary'},
                                                   home=getattr(paths, 'home', None))
        cfg = cls(layer_list)
        cfg._paths = paths            # (key_layers asks plugin trust)
        cfg._machine_override = machine.strip() if isinstance(machine, str) and machine.strip() else None
        cfg.load_warnings = warns     # a malformed primary/plugin layer skipped, not fatal
        return cfg

    def ignored_section_warnings(self):
        '''Sections a layer set that its role forbids (ignored) — e.g. `pins:` from an ordinary plugin
        or an include. Surfaced via diagnostics + `check`.'''
        return layers.ignored_section_warnings(self._layers)

    def unknown_section_warnings(self):
        '''Top-level keys configsys doesn't understand (typos / retired constructs like `configs:` or
        `machines:` — layers._RETIRED_TOP_KEYS) — non-fatal, surfaced via diagnostics + `check`.'''
        return layers.unknown_section_warnings(self._layers)


    def default_scope(self):
        v = layers.merge_scalar(self._layers, 'scope', _MACHINE_ROLES)
        v = str(v).strip().lower() if v is not None else None
        return v if v in layers.SETTING_CHOICES['scope'] else None   # `sytem`: the default (a check warning)

    def machine_setting_source(self, key):
        '''(label, is_override) for machine setting `key`: the basename of the highest-precedence
        layer (among those allowed to set machine settings) that sets it, and whether that layer is
        one of YOURS rather than the repo baseline. None if only the built-in default applies. This
        is what lets the Config screen say "built-in default" vs "your override (set in <file>)".
        A top-config-only setting (layers.TOP_CONFIG_ONLY) is sourced from the top config alone — the
        only layer its getter reads.'''
        roles = ('user',) if key in layers.TOP_CONFIG_ONLY else _MACHINE_ROLES
        for layer in reversed(self._layers):
            if (layer.role in roles and key in layer.data
                    and layer.data.get(key) not in (None, '')):
                return (os.path.basename(layer.path), layer.role != 'repo')
        return None

    @_cached
    def install_dirs(self):
        '''The install-layout dirs from the `dirs:` section (keys user/system/app/sdk/src), merged
        repo < primary < user — a machine setting. Paths applies the CONFIGSYS_*_DIR env overrides
        ON TOP (env wins). Only the install-layout dirs live here; bootstrap paths stay env-only.'''
        return layers.merge_dict_section(self._layers, 'dirs', _MACHINE_ROLES)

    def dir_source(self, key):
        '''The basename of the highest of YOUR layers (primary/user, not the repo baseline) that
        sets `dirs.<key>`, or None (built-in default / env). For the Config screen's attribution.'''
        for layer in reversed(self._layers):
            d = layer.data.get('dirs')
            if (layer.role in _MACHINE_ROLES and layer.role != 'repo'
                    and isinstance(d, dict) and d.get(key) not in (None, '')):
                return os.path.basename(layer.path)
        return None

    def disabled_drivers(self):
        '''Driver/via names DISABLED on this machine (a machine setting; repo < primary < user). A
        disabled driver's bindings don't match here, like a false `when:` — so a `suggests:` targeting
        a component that ONLY installs via it is silently skipped (e.g. `disabled-drivers: [ dotfiles ]`
        when you manage your own dotfiles), while a hard `requires:`/explicit want on such a component
        errors honestly. Generalizes to "no snaps here" etc.'''
        return _leaves(layers.merge_scalar(self._layers, 'disabled-drivers', _MACHINE_ROLES))

    @_cached
    def orphans_ignore(self):
        '''Name-or-glob patterns whose matching orphans stay quiet in `configsys orphans` (a machine
        setting; repo < primary < user). Acknowledged one-offs on THIS box don't nag; a glob matches
        an orphan's component name OR its installed key.'''
        return _leaves(layers.merge_scalar(self._layers, 'orphans-ignore', _MACHINE_ROLES))

    @_cached
    def pins(self):
        '''The effective pin map, merged PER KEY across repo < primary < user (see
        merge_scalar_map): a machine's top config overrides a primary plugin's pins key-by-key
        rather than replacing the whole block, so portable pins survive a single local override.'''
        return layers.merge_scalar_map(self._layers, 'pins', _MACHINE_ROLES)

    # -- dispositions (the disposition model's side-store: seen / interesting) -----------------
    @_cached
    def dispositions(self):
        '''The effective `dispositions:` map (component -> 'seen'|'interesting'), merged PER KEY
        across repo < primary < user like pins(). A component's bookkeeping disposition; what a
        machine installs lives in `picks:`, and NEW is the (unstored) default. Authored to the local
        top config (per-machine triage); the primary may carry some too (an ordinary plugin's are
        ignored, like any machine setting).'''
        return layers.merge_scalar_map(self._layers, 'dispositions', _MACHINE_ROLES)

    def disposition(self, comp):
        '''`comp`'s raw side-store disposition ('seen' | 'interesting') or None. NEW is NOT here
        (NEW = undispositioned and picked nowhere — see is_new).'''
        v = self.dispositions().get(comp)
        return v if v in ('seen', 'interesting') else None

    def picked_components(self):
        '''Every component picked on ANY machine — the union of every column of the merged `picks:`
        matrix. What keeps a component out of NEW besides a disposition. A frozenset memoized for
        the life of this Config (is_new runs per component per frame on Profiles).'''
        if getattr(self, '_picked_any', None) is None:
            self._picked_any = frozenset(c for cs in self.picks().values() for c in cs)
        return self._picked_any

    def picked_on(self, comp):
        '''The machines (sorted) whose picks include `comp` — `disp get`'s "picked on …".'''
        return sorted(m for m, cs in self.picks().items() if comp in cs)

    def is_new(self, comp):
        '''True if `comp` is NEW: not marked seen/interesting, not staged for uninstall, and picked on
        NO machine (any column of the matrix). NEW only draws your eye to options you haven't looked
        at — a profile is a browse lens, so membership (even in one you authored) doesn't count.
        NEW is the default; nothing stores it.'''
        return (comp not in self.picked_components()
                and self.disposition(comp) is None
                and comp not in self.uninstall_queue())

    @_cached
    def locations(self):
        '''The effective per-component install-location map (component -> absolute path), merged
        PER KEY across repo < primary < user like pins(). A machine setting: "this component's
        install lives HERE, find/manage it there" — an absolute, scope-bypassing override that
        path-based drivers (source builds, appImage, tarball, font) honor over their computed dir.
        Distinct from the per-CATEGORY `dirs:` layout (which applies to every component of a class).'''
        return {k: v for k, v in layers.merge_scalar_map(self._layers, 'locations', _MACHINE_ROLES).items()
                if layers._location_ok(v)}            # a relative path is ignored (check warns)

    def theme(self):
        '''The merged TUI `theme:` overrides. Not a machine setting: `theme` is purely
        cosmetic, so it is contributed by EVERY layer (a theme-only plugin can ship a look; a
        primary plugin can link one) and merged per key across the full stack repo < plugins <
        primary < top-config — later wins, so your own config always has the last
        word. Returns {colors: {name: #rrggbb}, pages: {page: {<role>: style, gradient: {...}}},
        splash}, deep-merged per map-color, per page, per role/gradient-key. Parsed by
        tui.theme.resolve_theme; the old `elements`/`palette` schema is ignored (a check warning).'''
        colors, pages, colors_basic = {}, {}, {}
        splash = None                              # startup-fill effect: last layer to speak wins
        for layer in self._layers:                 # low -> high precedence; no role restriction
            t = layer.data.get('theme')
            if not isinstance(t, dict):
                continue
            if isinstance(t.get('colors'), dict):
                colors.update(t['colors'])         # the shared name -> #rrggbb map
            if isinstance(t.get('colors-basic'), dict):
                colors_basic.update(t['colors-basic'])   # the 8/16-color slot override map
            if isinstance(t.get('pages'), dict):
                for page, spec in t['pages'].items():
                    if not isinstance(spec, dict):
                        continue
                    dst = pages.setdefault(page, {})
                    for k, v in spec.items():      # roles (dict styles) + the reserved `gradient`
                        if k == 'gradient':
                            if isinstance(v, dict) and isinstance(dst.get('gradient'), dict):
                                dst['gradient'].update(v)
                            elif isinstance(v, dict):
                                dst['gradient'] = dict(v)
                            else:
                                dst['gradient'] = v          # false/true
                        elif isinstance(v, dict):
                            r = dst.get(k)
                            if isinstance(r, dict):
                                r.update(v)
                            else:
                                dst[k] = dict(v)
                        else:
                            dst[k] = v
            if 'splash' in t:
                splash = t['splash']
        return {'colors': colors, 'colors-basic': colors_basic, 'pages': pages, 'splash': splash}

    def keys(self, owners_out=None):
        '''The merged TUI `keys:` bindings — like `theme`, contributed by EVERY layer and merged
        per scope, per action across the full stack repo < plugins < primary < top-config (later
        wins per action). Returns {scope: {action: key-or-[keys]}}, consumed by tui.keyspec.Keymap.
        REBIND-WINS: a higher layer that binds a key a lower layer gave to ANOTHER action takes it
        from that action (tui.keyspec.merge_layer_keys) — identical to a plain per-action overlay when
        nothing conflicts. `owners_out` (a dict) gets {scope: {action: layer file}} — where each
        binding came from (`configsys keys`).'''
        from .tui.keyspec import merge_layer_keys
        return merge_layer_keys(self.key_layers(), owners_out=owners_out)

    def key_layers(self):
        '''The layers whose `keys:` count: repo, includes of yours, your top config — and a plugin
        (or the primary) only once it is trusted (plugins.command_source_trusted; the primary under
        `primary-trust`). Every key stays rebindable, but an untrusted plugin can't turn `j` on the
        Plugins screen into "trust every plugin" (review-2026-11-2 A11).'''
        paths = getattr(self, '_paths', None)
        if paths is None:
            return list(self._layers)
        from . import plugins
        return [lyr for lyr in self._layers
                if not (isinstance(lyr.data.get('keys'), dict) and lyr.data['keys'])
                or plugins.command_source_trusted(paths, lyr.path)]

    def untrusted_key_layers(self):
        '''The layers whose `keys:` are ignored until their plugin is trusted (for `check` / `!`).'''
        kept = {id(lyr) for lyr in self.key_layers()}
        return [lyr for lyr in self._layers if id(lyr) not in kept]

    def driver_preference(self):
        '''The global driver-preference order (a machine setting; whole-list replace across
        repo < primary < user), or None to use the built-in default. An OS block in routes may
        still override it per-context (see resolve._effective_preference).'''
        v = layers.merge_scalar(self._layers, 'driver-preference', _MACHINE_ROLES)
        return _leaves(v) or None

    def vcs_preference(self):
        '''The `vcs-preference:` order (whole-list replace across repo < primary < user), or None for
        the default (vcs.DEFAULT_PREFERENCE).'''
        v = layers.merge_scalar(self._layers, 'vcs-preference', _MACHINE_ROLES)
        return _leaves(v) or None

    def auto_tighten(self):
        '''Opt-in (default off): when true, resolution AUTO-SELECTS a floor-satisfying install
        method for a provider whose default method can't meet a version floor — the gentoo-ish
        "just meet the floor" convenience, instead of only advising. A machine setting
        (repo < primary < user). Replacement of an ALREADY-INSTALLED provider stays explicit even
        under this (flooradvise.tighten_pins skips those — they remain advisories).'''
        return layers.parse_bool(layers.merge_scalar(self._layers, 'auto-tighten', _MACHINE_ROLES), False)

    def reboot_advice(self):
        '''Whether to surface a "reboot advised / services need restart" advisory after an op and as a
        TUI chip (default ON). Uses each family's native check (no needrestart dep). A machine setting
        (repo < primary < user); set false to silence.'''
        return layers.parse_bool(layers.merge_scalar(self._layers, 'reboot-advice', _MACHINE_ROLES), True)

    def block_installer_shell_writes(self):
        '''Default ON (block): wrap each component install so an installer can't scribble in your
        shell rc files (~/.bashrc, ~/.zshrc, …). configsys owns shell integration (the glue layer),
        so a write there is a surprise — snapshot/revert it and stage the removed block as a glue
        candidate you review. `installer-shell-writes: allow` turns the guard off globally; the
        per-component escape is `installer-shell-writes-allow: [ <comp> ]`. Machine setting
        (repo < primary < user).'''
        v = layers.merge_scalar(self._layers, 'installer-shell-writes', _MACHINE_ROLES)
        return str(v).strip().lower() != 'allow' if v is not None else True   # only `allow` turns it off

    def shell_writes_allowlist(self):
        '''Components exempt from the shell-writes guard — allowed to edit rc files (their write is
        wanted). A machine setting list (repo < primary < user).'''
        return _leaves(layers.merge_scalar(self._layers, 'installer-shell-writes-allow', _MACHINE_ROLES))

    def guard_shell_writes(self, component):
        '''Whether to snapshot/revert this component's install: the guard is on AND the component
        isn't on the allow-list.'''
        return self.block_installer_shell_writes() and component not in self.shell_writes_allowlist()

    def detect_coexisting(self):
        '''Default ON: after inspect, detect installs of a component via its OTHER (non-managed)
        methods and surface them as "also present (unmanaged)" — so an existing machine's real state
        is visible. `detect-coexisting: false` skips the pass (the per-method sweep stays available
        via `configsys versions`). A machine setting (repo < primary < user).'''
        return layers.parse_bool(layers.merge_scalar(self._layers, 'detect-coexisting', _MACHINE_ROLES), True)

    def adopt_installed(self):
        '''Default ON: the detection tier — bias resolution toward what's ALREADY installed, so an
        installed non-default method/provider is preferred over the blind default (you're never
        pushed to reinstall via a different route, or toward a fresh provider when a valid one is on
        disk). Precedence stays: explicit pin > detected-installed > default. `adopt-installed: false`
        turns it off (resolution ignores installed state, as before). Machine setting (repo<primary<user).'''
        return layers.parse_bool(layers.merge_scalar(self._layers, 'adopt-installed', _MACHINE_ROLES), True)

    def refresh_before_execute(self):
        '''Refresh the OS package index ONCE before an execute batch — so upgrades see current
        candidates, and a broken vendor source is caught up front instead of failing per-package (a
        stale index silently upgrades to an old candidate; a per-package `apt-get update` lets one
        bad repo cascade into unrelated packages). 'auto' (default): refresh when the batch has a
        native install/upgrade. 'always'/'never' force it. Machine setting (repo<primary<user).'''
        v = layers.merge_scalar(self._layers, 'refresh-before-execute', _MACHINE_ROLES)
        v = str(v).strip().lower() if v is not None else 'auto'
        return v if v in layers.SETTING_CHOICES['refresh-before-execute'] else 'auto'

    def install_overlay_default(self):
        '''Whether TUI::Profiles opens with the install-state overlay ON (installed underlined,
        installed-but-unpicked ⊙ coloured) — `O` toggles it either way. `install-overlay: false` starts
        it off. On by default. Machine setting (repo<primary<user).'''
        return layers.parse_bool(layers.merge_scalar(self._layers, 'install-overlay', _MACHINE_ROLES), True)

    def primary_push(self):
        '''When the primary plugin is pushed: 'ask' (default — offered when you quit the TUI with
        changes not pushed), 'auto' (pushed after each CLI command that changed it and when you quit
        the TUI), 'auto-on-quit' (pushed only when you quit the TUI — `Q` included) or 'manual' (only
        `plugin push` / the Plugins `P` key). A machine setting
        (repo < primary < user).'''
        v = layers.merge_scalar(self._layers, 'primary-push', _MACHINE_ROLES)
        v = str(v).strip().lower() if v is not None else 'ask'
        return v if v in layers.SETTING_CHOICES['primary-push'] else 'ask'

    def primary_verify(self):
        '''`primary-verify`: 'signed' — sync and push take in your primary's remote commits only when
        each carries a good signature from a key you trust (git's `%G?` = G); 'off' (default). Read
        from the top config ONLY (layers.TOP_CONFIG_ONLY), so the primary can't turn it off.'''
        v = layers.merge_scalar(self._layers, 'primary-verify', ('user',))
        v = str(v).strip().lower() if v is not None else 'off'
        return v if v in layers.SETTING_CHOICES['primary-verify'] else 'off'

    def primary_trust(self):
        '''`primary-trust`: how your primary plugin's code and command-carrying data (glue, dotfiles,
        scripts, vendor repos, keys) are trusted — 'identity' (default: it is yours; whatever syncs in runs),
        'content' (like any plugin: re-trust after a sync changes it), 'signed' (identity while its
        newest commit has a good signature, else content). Top config ONLY (layers.TOP_CONFIG_ONLY).
        The trust check itself reads it from the file (plugins.primary_trust_mode), which needs no
        Config.'''
        v = layers.merge_scalar(self._layers, 'primary-trust', ('user',))
        v = str(v).strip().lower() if v is not None else 'identity'
        return v if v in layers.SETTING_CHOICES['primary-trust'] else 'identity'

    def splash(self):
        '''The chosen startup splash: a registered provider NAME, a disable token (false/off/no),
        or None when unset (use the built-in default). A machine setting (repo < primary < user).
        Selection only; whether a named provider is actually registered is resolved at TUI start.'''
        v = layers.merge_scalar(self._layers, 'splash', _MACHINE_ROLES)   # (humon yields strings)
        return v.strip() if isinstance(v, str) and v.strip() else None

    def effects(self):
        '''TUI motion level: 'full' | 'reduced' | 'none', or None when unset (the TUI then auto-picks
        reduced over SSH, else full). A machine setting (repo < primary < user).'''
        v = layers.merge_scalar(self._layers, 'effects', _MACHINE_ROLES)
        v = v.strip().lower() if isinstance(v, str) and v.strip() else None
        return v if v in layers.SETTING_CHOICES['effects'] else None

    @property
    def layers(self):
        '''The merged layer stack (read-only view: a tuple of layers.Layer, lowest first).'''
        return tuple(self._layers)

    def configured_machine(self):
        '''THIS box's configured machine name (its `machine:` setting), ignoring a `--machine`
        working target; None for the default one-machine setup.'''
        return _selected_machine(self._layers)

    def selected_machine(self):
        '''The active/target machine name: a `--machine` working-target override if given, else the
        `machine:` setting, else None.'''
        return getattr(self, '_machine_override', None) or _selected_machine(self._layers)

    def machine_names(self):
        '''Every machine that exists — the keys of `picks:` (each machine, even one with an empty pick
        list, is a column), merged across the machine-role layers. picks: IS the machine registry.'''
        return sorted(self.picks().keys())

    @_cached
    def picks(self):
        '''Merged per-machine Included sets `{machine: [component, ...]}` across the machine-role
        layers (repo < primary < user, _MACHINE_ROLES; a later layer replaces a machine's list). The
        matrix model's install source — a machine installs exactly the components picked for it.'''
        out = {}
        for role in _MACHINE_ROLES:
            for layer in self._layers:
                if layer.role != role:
                    continue
                pk = layer.data.get('picks')
                if isinstance(pk, dict):
                    for m, v in pk.items():
                        if isinstance(v, str):         # `laptop: btop` — one pick, like `[ btop ]`
                            v = [v] if v.strip() else []
                        if isinstance(v, (list, tuple)):
                            out[m] = [str(c) for c in _leaves(v)]
        return out

    def current_machine(self):
        '''The machine key whose picks drive installs on THIS box: the selected machine, else the
        default `this-machine` key (a one-machine user never has to name it).'''
        return self.selected_machine() or 'this-machine'

    def machines_current_first(self):
        '''Every machine (machine_names), the current one first — even when it has no picks entry
        yet — then the rest sorted: the column / list order every machines view uses.'''
        cur = self.current_machine()
        return [cur] + [m for m in self.machine_names() if m != cur]

    def included(self, machine=None):
        '''The set of components Included for `machine` (default: the current machine).'''
        return set(self.picks().get(machine or self.current_machine(), ()))

    def layer_pins(self, role):
        '''The raw scalar pins from the single layer of this role (repo/primary/user) — for
        editing that one layer's pins and for provenance, distinct from the merged pins().'''
        out = {}
        for layer in self._layers:
            if layer.role == role and isinstance(layer.data.get('pins'), dict):
                for k, v in layer.data['pins'].items():
                    if not isinstance(v, (dict, list)):
                        out[k] = v
        return out

    def pin_sources(self):
        '''{pin_name: role} — which machine-role set each EFFECTIVE pin (highest wins, matching
        pins()). For `configsys pin` provenance (local top config vs a portable primary plugin).'''
        src = {}
        for role in _MACHINE_ROLES:          # repo < primary < user; later overrides
            for k in self.layer_pins(role):
                src[k] = role
        return src

    def profile_components(self, profile):
        '''The ordered, deduped component list a profile expands to. A profile value is a list
        of terms, applied left-to-right: a bare `name` adds a component, `+name` splices in
        another profile's members (recursively), `~name` removes a component added so far — or,
        naming a defined profile, every member of that subprofile. Order matters (a `~` after a `+`
        drops what the include brought in; a later add re-adds). `!all` / `!uninstall` are the
        built-in synthetic lenses.

        `+self` (a profile including its own name) means "the same profile from the next layer
        down" — so a higher layer amends a profile in place (super semantics) instead of
        replacing it. A bare redefine with no `+self` still replaces wholesale. A genuine
        include cycle, an undefined include, or a `+self` with no lower layer to inherit raises
        ConfigError.'''
        if profile == self.ALL_PROFILE:                  # built-in: every defined component
            return self._all_components()
        if profile == self.UNINSTALL_PROFILE:            # synthetic lens over the `uninstall:` queue
            return sorted(self.uninstall_queue())
        chain = self._chain.get(profile)
        if not chain:
            raise ConfigError(
                f'no profile named "{profile}" (see `configsys profile list`)')
        idx, val, _src = chain[-1]                        # the top definition
        return self._expand(profile, idx, val, ())

    def profile_own_components(self, profile):
        '''The components a profile declares AS ITS OWN — for menu attribution. Same as
        profile_components but `+other` (a cross-profile include) is NOT expanded: those
        components belong to the other profile. `+self` amendment IS followed (a profile's
        inherited-from-below members are still its own). So `sculpture-artist: [ +user, blender ]`
        owns just `blender`, while `user: [ +user, apod ]` owns the base `user` set plus apod.
        This keeps the menu from repeating a base profile's components under every includer.'''
        if profile == self.ALL_PROFILE:
            return self._all_components()
        if profile == self.UNINSTALL_PROFILE:            # synthetic lens over the `uninstall:` queue
            return sorted(self.uninstall_queue())
        chain = self._chain.get(profile)
        if not chain:
            raise ConfigError(f'profile "{profile}" is not defined')
        idx, val, _src = chain[-1]
        return self._expand(profile, idx, val, (), own_only=True)

    UNINSTALL_PROFILE = '!uninstall'

    @_cached
    def uninstall_queue(self):
        '''Component names staged for uninstall — the top-level `uninstall:` list, a machine-local
        (top-config) pending-removal queue (`x` in the TUI adds here; TUI::Components executes or
        clears them). It's a plain machine setting, not a profile, so it never resolves for install;
        the synthetic `!uninstall` lens (UNINSTALL_PROFILE) only browses it. Read from the top config
        ONLY (layers.TOP_CONFIG_ONLY) — another box's staged removals never land here. Empty/undefined
        -> empty set.'''
        return set(_leaves(layers.merge_scalar(self._layers, 'uninstall', ('user',))))

    def profiles_containing(self, name):
        '''Profiles that contain `name`, split into `(direct, indirect)`. DIRECT = the profile declares
        it as its own (a bare term or a `+self` amendment). INDIRECT = the profile only pulls it in
        through a `+other` cross-profile include (it belongs to the other profile there, but its members
        still land in this profile). Both sorted; a profile that fails to expand is skipped, never fatal.
        For the Profiles screen's "in profiles: …" detail.'''
        # invert to a {component: (direct, indirect)} index ONCE per Config (each profile expanded a
        # single time), instead of re-expanding every profile on each call — this is hit per catalog
        # cursor move on the Profiles screen and per orphan. Rebuilt automatically on ctx.invalidate
        # (a fresh Config instance). Lists stay in profile_names() order (behavior-preserving).
        if getattr(self, '_pc_index', None) is None:
            direct_of, indirect_of = {}, {}
            for p in self.profile_names():
                if p.startswith('!'):                    # reserved (e.g. !uninstall) isn't real membership
                    continue
                try:
                    own = self.profile_own_components(p)
                except ConfigError:
                    continue
                for c in own:
                    direct_of.setdefault(c, []).append(p)
                try:
                    comps = self.profile_components(p)
                except ConfigError:
                    comps = ()
                for c in comps:
                    if c not in own:
                        indirect_of.setdefault(c, []).append(p)
            self._pc_index = (direct_of, indirect_of)
        direct_of, indirect_of = self._pc_index
        return list(direct_of.get(name, [])), list(indirect_of.get(name, []))

    def profile_removed(self, profile):
        '''Components a `~term` drops anywhere in `profile`'s chain — what `profile show` lists as
        declined (a component explicitly removed, so it isn't a member even if an include brought
        it). A `~subprofile` term contributes ALL of that subprofile's expanded members.'''
        out = set()
        for _idx, val, _src in self._effective_chain(profile):
            for term in _leaves(val):
                op, ref = _split_term(term)
                if op != '~':
                    continue
                sub = self._top(ref)
                if sub is not None and ref != profile:     # ~subprofile -> all its members
                    try:
                        out.update(self._expand(ref, sub[0], sub[1], ()))
                    except ConfigError:
                        pass
                else:                                      # ~component
                    out.add(ref)
        return out

    def profile_excludes(self, profile):
        '''Profiles that `profile` drops via a `~subprofile` term across the layer stack (the mirror
        of profile_includes). For the Profiles editor's excluded-include markers + `check`.'''
        out = set()
        for _i, terms, _s in self._effective_chain(profile):
            for t in _leaves(terms):
                if isinstance(t, str) and t[:1] == '~' and t[1:] in self._chain and t[1:] != profile:
                    out.add(t[1:])
        return out

    def profile_removal_terms(self, profile):
        '''Every `~ref` name a profile declares across its chain (raw, unclassified) — lets `check`
        flag a removal that matches neither a defined profile nor a known component (likely a typo,
        since such a `~` silently removes nothing).'''
        out = []
        for _i, terms, _s in self._effective_chain(profile):
            for t in _leaves(terms):
                if isinstance(t, str) and t[:1] == '~' and t[1:]:
                    out.append(t[1:])
        return out

    def profile_relation(self, profile):
        '''How the TOP (highest-precedence) definition of `profile` relates to any lower-layer
        definition of the SAME name — the provenance the pane badge / `where -p` show:
          'tracked'  — a `+self` (`+<profile>`) term: your layer AMENDS the live lower def.
          'shadowed' — a redefinition with no self-ref while a lower def exists (it hides it).
          'base'     — a single definition (the lowest / your own fresh profile).'''
        chain = self._chain.get(profile)
        if not chain:
            return 'base'
        _idx, val, _src = chain[-1]
        terms = [t for t in _leaves(val) if isinstance(t, str)]
        if any(_split_term(t) == ('+', profile) for t in terms):
            return 'tracked'
        return 'shadowed' if len(chain) > 1 else 'base'

    def profile_layer_defs(self, profile):
        '''Per-layer definitions of `profile`, LOW→HIGH precedence: a list of
        {role, source, terms} — the raw (unexpanded) term list each layer declares. Drives the
        `where -p` provenance report. Empty for an unknown profile.'''
        out = []
        for i, val, src in self._chain.get(profile, ()):
            role = self._layers[i].role if 0 <= i < len(self._layers) else '?'
            out.append({'role': role, 'source': str(src),
                        'terms': [str(t) for t in _leaves(val)]})
        return out

    def _all_components(self):
        '''Every defined component name (the built-in `!all` profile), or [] before the app has
        supplied the universe. Sorted for a stable menu order.'''
        return sorted(self._universe_provider() if self._universe_provider else [])

    def _top(self, name):
        '''The top chain entry (idx, val, src) for profile `name`, or None if it isn't defined.'''
        entries = self._chain.get(name, ())
        return entries[-1] if entries else None

    def _expand(self, name, idx, val, stack, own_only=False):
        '''Expand one profile definition (name@idx) to its component list. `stack` holds the
        (name, layer_index) frames being expanded, so cycle detection distinguishes a self-
        inherit chain (same name, strictly-lower layer) from a real loop. `own_only` skips
        `+other` includes (see profile_own_components).'''
        key = (name, idx)
        if key in stack:
            raise ConfigError('profile include cycle: '
                              + ' -> '.join(f'{n}@{i}' for n, i in stack + (key,)))
        stack = stack + (key,)
        out = []
        for term in _leaves(val):
            op, ref = _split_term(term)
            if op == '+':                                  # include a profile
                if own_only and ref != name:               # +other belongs to the other profile
                    continue
                if ref == name:                            # +self -> inherit the layer below
                    lower = [e for e in self._chain.get(name, ()) if e[0] < idx]
                    if not lower:
                        raise ConfigError(
                            f'profile "{name}": `+{name}` has no lower-layer definition to '
                            f'inherit (nothing to amend)')
                    lidx, lval, _ = lower[-1]
                    members = self._expand(name, lidx, lval, stack, own_only)
                else:                                      # another profile's top def
                    sub = self._top(ref)
                    if not sub:
                        raise ConfigError(
                            f'profile "{name}": `+{ref}` includes an undefined profile "{ref}"')
                    sidx, sval, _ = sub
                    members = self._expand(ref, sidx, sval, stack)
                for c in members:
                    if c not in out:
                        out.append(c)
            elif op == '~':                                # remove: a subprofile's members, or one component
                sub = self._top(ref) if ref != name else None
                if sub is not None and ref in self._chain:  # a defined profile -> subtract its whole member set
                    sidx, sval, _ = sub                     # (order-sensitive, like ~component: a later add re-adds)
                    drop = set(self._expand(ref, sidx, sval, stack))
                    out = [c for c in out if c not in drop]
                elif ref in out:                           # a component
                    out.remove(ref)
            elif ref not in out:                           # add a component
                out.append(ref)
        return out

    def reachable_subprofiles(self, profile):
        '''Every subprofile reachable from `profile` via `+`-includes (transitively, IGNORING `~`
        exclusions) — the universe a `~sub` could actually prune. For check's orphan-`~` warning
        (a `~sub` for a profile that isn't even included removes nothing).'''
        seen, stack = set(), [profile]
        while stack:
            p = stack.pop()
            try:
                for inc in self.profile_includes(p):
                    if inc not in seen:
                        seen.add(inc)
                        stack.append(inc)
            except ConfigError:
                pass
        return seen

    def profile_layout(self, profile):
        '''The DIRECT structure of a profile, for the menu's include-as-link view: an ordered,
        deduped list of ('include', other) for each `+other` (KEPT as a reference, NOT expanded)
        and ('component', name) for each own component. `+self` amendment is followed (its
        inherited members merge in), and `~name` drops a component added so far. Contrast
        profile_components (fully transitive) and profile_own_components (drops all includes).'''
        if profile == self.ALL_PROFILE:
            return [('component', c) for c in self._all_components()]
        chain = self._chain.get(profile)
        if not chain:
            raise ConfigError(f'profile "{profile}" is not defined')
        idx, val, _src = chain[-1]
        return self._layout(profile, idx, val, ())

    def _layout(self, name, idx, val, stack):
        key = (name, idx)
        if key in stack:
            raise ConfigError('profile include cycle: '
                              + ' -> '.join(f'{n}@{i}' for n, i in stack + (key,)))
        stack = stack + (key,)
        out = []
        for term in _leaves(val):
            op, ref = _split_term(term)
            if op == '+':
                if ref == name:                            # +self -> merge the lower layer's layout
                    lower = [e for e in self._chain.get(name, ()) if e[0] < idx]
                    if not lower:
                        raise ConfigError(
                            f'profile "{name}": `+{name}` has no lower-layer definition to inherit')
                    lidx, lval, _ = lower[-1]
                    for item in self._layout(name, lidx, lval, stack):
                        if item not in out:
                            out.append(item)
                elif ('include', ref) not in out:          # +other -> a link reference
                    out.append(('include', ref))
            elif op == '~':                                # ~ excludes a subprofile (a removed-include
                if ref in self._chain and ref != name:     # marker), or drops an OWN component
                    if ('exclude', ref) not in out:
                        out.append(('exclude', ref))
                elif ('component', ref) in out:            # (a ~component can't reach into an unexpanded include)
                    out.remove(('component', ref))
            elif ('component', ref) not in out:
                out.append(('component', ref))
        return out

    def profile_names(self):
        '''Every DEFINED profile name across the layer stack, sorted (excludes the synthetic
        `!all` / `!uninstall`). For listing profiles in the CLI and the TUI Profiles screen.'''
        return sorted(self._chain)

    def profile_source(self, profile):
        '''The file a selected profile's definition came from (provenance), or None. With
        in-place amendment this is the top (amending) layer's file.'''
        chain = self._chain.get(profile)
        return chain[-1][2] if chain else None

    def profile_includes(self, profile):
        '''Profiles that `profile` pulls in via `+other` terms across the layer stack (excludes the
        `+self` amend term).'''
        out = set()
        for _i, terms, _s in self._effective_chain(profile):
            for t in _leaves(terms):
                if isinstance(t, str) and t.startswith('+') and t[1:] and t[1:] != profile:
                    out.add(t[1:])
        return out

    def _effective_chain(self, profile):
        '''The definitions of `profile` that are LIVE, top first: the top one, then each lower one
        only while the definition above it carries a `+<profile>` self term (a redefinition without
        `+self` replaces everything below it — as profile_components / profile_layout read it).'''
        out = []
        for entry in reversed(self._chain.get(profile, ())):
            out.append(entry)
            if not any(_split_term(t) == ('+', profile) for t in _leaves(entry[1])
                       if isinstance(t, str)):
                break
        return out

    def requested(self):
        '''{component_name: [sources that requested it]} — the install set, in the picks list's own
        (file) order. In the matrix model this is exactly this machine's `picks:` (the Included set,
        sourced as `picks`); profiles never contribute (the retired `configs:` used to).'''
        out = {}
        # the picks LIST, not included()'s set — a set's order follows string hashing, which
        # changes per process, and so would every unit / plan / display order downstream
        for name in self.picks().get(self.current_machine(), ()):
            out.setdefault(name, [])
            if 'picks' not in out[name]:
                out[name].append('picks')
        return out
