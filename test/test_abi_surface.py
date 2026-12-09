'''The frozen plugin ABI surface (docs/plugins.md §7a). A code plugin codes against
exactly what `configsys.plugins` re-exports; these tests are the regression gate that keeps
that contract from drifting without a deliberate ABI_VERSION bump.'''

import types

import configsys.plugins as api
from configsys.drivers import get_driver, is_supported, supported_names
from configsys.runner import Runner


def test_one_line_import_surface():
    # the whole contract a plugin author needs, from one module
    from configsys.plugins import (Driver, register_driver, register_version_source,
                                   register_transport, Result, ABI_VERSION, ABI_SUPPORTED)
    assert ABI_VERSION in ABI_SUPPORTED
    assert isinstance(ABI_VERSION, int)
    assert Result('ok', 0).ok and not Result('no', 1).ok      # the mutating-op return type
    assert isinstance(Driver, type) and callable(register_driver)
    assert callable(register_version_source) and callable(register_transport)
    for name in ('Driver', 'register_driver', 'register_version_source', 'register_transport',
                 'Result', 'ABI_VERSION', 'ABI_SUPPORTED'):
        assert name in api.__all__


def test_driver_public_contract_present():
    D = api.Driver
    # class attributes a driver sets
    for attr in ('name', 'privileged', 'default_scope', 'honors_scope', 'targets_version'):
        assert hasattr(D, attr)
    # ops a driver implements + optional overrides
    for op in ('get_version', 'get_latest', 'is_locked', 'install', 'uninstall', 'upgrade',
               'set_version', 'lock', 'unlock', 'location', 'scope'):
        assert callable(getattr(D, op)), op
    # promoted public helpers (the two clusters)
    for helper in ('resolve_version', 'download_url', 'arch',
                   'scoped_dir', 'sudo', 'display_path'):
        assert callable(getattr(D, helper)), helper


# the optional hooks frozen 2026-10-10 (no ABI bump: a new promise about existing members)
FROZEN_ATTRS = ('targets_version', 'holds_version', 'native_backed', 'batch',
                'trusted_registry', 'command_fields',      # (review-2026-11-2 A1)
                'MARKER_PREFIX',                           # (drivers-lang-35: the path-driver kit)
                'as_root')                                 # (the sudo/doas/root word, privilege.py)
FROZEN_HOOKS = ('get_installed', 'reconcile_scope', 'installed_index', 'index_key', 'batch_index',
                'batch_installed_index', 'batched_version', 'explicit_keys', 'origin_index',
                'upgradable_index', 'update_dedup_key', 'held_keys', 'classify_index', 'upgrade_all',
                'outdated_signal', 'upstream_version', 'download_target', 'arch_token',
                'location_override', 'command_trusted', 'untrusted_command_result',
                'expected_sha256', 'verify_download',       # (review-2026-11-2 A1: asset checksums)
                'latest_index', 'batched_latest', 'batched_held',   # (C1: batched candidates)
                'will_write', 'installed_name',            # (F3: the write journal + installed-name)
                'download_failure', 'home', 'marker_path', 'read_marker',   # (drivers-lang-20/-35)
                'toolchain_bindirs')                       # (drivers-lang-22)


def test_frozen_optional_hooks_present():
    D = api.Driver
    for attr in FROZEN_ATTRS:
        assert hasattr(D, attr), attr
    for hook in FROZEN_HOOKS:
        assert callable(getattr(D, hook)), hook
    import configsys.driver
    for name in FROZEN_ATTRS + FROZEN_HOOKS:       # the module docstring's frozen list names each one
        assert name in configsys.driver.__doc__, name


def test_frozen_hook_defaults_keep_their_contract():
    # a driver that overrides none of them still works: per-unit probes, out of the bulk lanes
    class Bare(api.Driver):
        name = 'bare-test'
    d = Bare(Runner(pretend=True))
    rc = types.SimpleNamespace(name='pkg', fields={}, comp='pkg')
    assert d.installed_index() is None and d.batch_index([rc]) is None
    assert d.index_key(rc) == 'pkg'
    assert d.batched_version(rc) == (None, False)
    d.batch = {'installed': {'pkg': '1.2'}}               # what the core sets after batch_index
    assert d.batched_version(rc) == ('1.2', True)
    assert d.batch_installed_index(d.batch) == {'pkg': '1.2'}
    assert d.upgradable_index() is None and d.held_keys() is None and d.upgrade_all() is None
    assert d.outdated_signal(rc) is None
    assert d.location_override(rc) is None
    assert d.holds_version is True and d.native_backed is False and d.targets_version is True


def test_internals_stay_underscored():
    # implementation details that are NOT part of the frozen surface
    for internal in ('_scope', '_apply_placeholders', '_disco_spec'):
        assert hasattr(api.Driver, internal)          # still there, just not promoted
        assert internal not in api.__all__


def test_register_and_resolve_a_plugin_driver():
    class Zypper(api.Driver):
        name = 'zypper-test'
        privileged = True

        def install(self, rc):
            return self.runner.run(f'zypper install -y {rc.name}', sudo=self.sudo(rc))

    returned = api.register_driver(Zypper)
    assert returned is Zypper                          # usable as a decorator
    assert is_supported('zypper-test')
    assert 'zypper-test' in supported_names()
    d = get_driver('zypper-test', Runner(pretend=True))
    assert isinstance(d, Zypper)


def test_register_rejects_a_nameless_driver():
    class Anon(api.Driver):
        pass                                           # no `name`

    try:
        api.register_driver(Anon)
        assert False, 'expected ValueError for a nameless driver'
    except ValueError:
        pass


def test_installed_name_takes_both_forms():
    # F3 / drivers-os-16: a plugin driver reading the field by hand crashed on the map form
    rc = types.SimpleNamespace(driver='apt', fields={'installed-name': {'apt': 'cargo', 'default': 'rust'}})
    assert api.Driver.installed_name(rc) == 'cargo' and api.Driver.installed_name(rc, 'dnf') == 'rust'
    rc.fields = {'installed-name': 'libfoo'}
    assert api.Driver.installed_name(rc, 'pacman') == 'libfoo'


def test_the_splash_abi_is_pinned():
    # F3 / tui-theme-19: re-exported as frozen; now pinned like the Driver surface
    import inspect
    assert api.SplashFrame._fields == ('progress', 'counts', 'label', 'dt', 'elapsed', 'done')
    for attr in ('name', 'fps', 'min_duration'):
        assert hasattr(api.Splash, attr), attr
    assert list(inspect.signature(api.Splash.__init__).parameters)[:5] == ['self', 'scr', 'pal', 'size', 'seed']
    assert callable(api.Splash.render) and callable(api.register_splash)


def test_resolved_component_is_exported_and_no_resolver_key_reaches_fields():
    # F2 / routing-31: plugin tests imported componentObj directly; `provides:` leaked into rc.fields
    import os
    from configsys.resolve import _RESOLVER_KEYS
    from configsys.routes import Resolver
    assert 'ResolvedComponent' in api.__all__ and api.ResolvedComponent.__name__ == 'ResolvedComponent'
    routes = os.path.join(os.path.dirname(__file__), '..', 'routes.hu')
    r = Resolver(routes, 'pop_os!', '24.04', 'x86_64')
    units, _e = r.resolve_resilient(['rust', 'go', 'cabal'])
    for rc in units.values():
        assert not set(_RESOLVER_KEYS) & set(rc.fields), (rc.key, sorted(rc.fields))
    loaded = __import__('configsys.routes', fromlist=['load']).load(routes)
    assert loaded.cascade is loaded[0] and len(loaded) == 4


def test_the_marker_kit_reads_alike_in_every_path_driver(tmp_path):
    # drivers-lang-35: four copies of the marker read disagreed (source read an empty marker as
    # not-installed); one helper now settles it — empty = 'installed', absent = None
    from configsys.componentObj import ResolvedComponent
    from configsys.drivers import get_driver
    from configsys.paths import Paths
    p = Paths(env={'CONFIGSYS_HOME': str(tmp_path / 'home')})
    d = tmp_path / 'inst'
    fields = {'installDir': str(d), 'path': str(d / 'x.AppImage'), 'location-override': str(d)}
    for via in ('tarball', 'appImage', 'font', 'source'):
        drv = get_driver(via, Runner(pretend=True), p)
        f = dict(fields, **({'location-override': str(d / 'x.AppImage')} if via == 'appImage' else {}))
        rc = ResolvedComponent(key=f'{via}\\x', driver=via, comp='x', fields=f)
        d.mkdir(exist_ok=True)
        (d / 'x.AppImage').write_text('elf')
        marker = drv.marker_path(d, rc)
        assert marker == d / '.configsys-x.version'
        marker.unlink(missing_ok=True)
        if via != 'appImage':                        # an AppImage's file is its presence
            assert drv.get_version(rc) is None, via
        marker.write_text('')
        assert drv.get_version(rc) == 'installed', via
        marker.write_text('1.2\n')
        assert drv.get_version(rc) == '1.2', via
    assert api.Driver.read_marker(tmp_path / 'nope') is None
    assert api.Driver(None, p).home() == tmp_path / 'home'


def test_scope_and_the_internal_scope_agree():
    # drivers-os-14: _scope read a `scope` field even on a fixed-scope driver, so sudo()/scoped_dir
    # disagreed with scope()
    class Fixed(api.Driver):
        name = 'fixed-test'
        default_scope = 'user'
    class Honoring(api.Driver):
        name = 'honoring-test'
        honors_scope = True
    rc = types.SimpleNamespace(name='pkg', comp='pkg', fields={'scope': 'system'})
    d = Fixed(Runner(pretend=True))
    assert d.scope(rc) == d._scope(rc) == 'user' and d.sudo(rc) is False
    h = Honoring(Runner(pretend=True))
    assert h.scope(rc) == h._scope(rc) == 'system' and h.sudo(rc) is True


def test_as_root_names_the_runners_escalator():
    # a plugin's command string escalates one step through it: sudo, doas, or nothing as root
    from configsys.privilege import AlreadyRoot, Doas, Sudo

    class Bare(api.Driver):
        name = 'bare-test'
    assert isinstance(api.Driver.__dict__['as_root'], property)
    for esc, word in ((Sudo(), 'sudo'), (Doas(), 'doas'), (AlreadyRoot(), '')):
        assert Bare(Runner(pretend=True, escalator=esc)).as_root == word


# -- the version-control backend surface (configsys/vcs/base.py's docstring; register_vcs) ----------

FROZEN_VCS = ('name', 'label', 'tool', 'component', 'markers', 'url_prefixes', 'speaks_git',
              'capabilities', 'sync_class', 'REQUIRED', 'available', 'holds', 'can', 'sync',
              'remote_default_branch', 'staged', 'set_upstream', 'recover_hint', 'prepare_write',
              'head_signed', 'signatures', 'signature_hint', 'diff_of', 'revert_by_merge')
FROZEN_VCS_SYNC = ('vcs_class', 'REQUIRED', 'refusal', 'forget', 'noninteractive_env',
                   'unsigned_commits', 'push_url', 'set_push_url', 'ensure_branch', 'init_commit',
                   'here_rev', 'remote_refs_need_checkout', 'default_branch_names', 'builds',
                   'go_builds', 'build_refusal', 'BUILD_METHODS', 'go_ref', 'tree_moved')
FROZEN_COMBINE = ('set_aside', 'replay', 'type_renames', 'type_kinds', 'keep_type', 'stage', 'take',
                  'write', 'mark', 'finish', 'restore', 'bring_back', 'cleanup')
FROZEN_VCS_HELPERS = ('Result', 'run', 'err', 'exe', 'keep_re', 'is_bytecode', 'LOCAL_COMMITS',
                      'BRANCHES', 'SIGNATURES', 'MERGE_TOOL', 'HISTORY', 'REVIEW_DIFF', 'UNDO_AFTER_PUSH')


def test_the_vcs_surface_is_on_the_one_line_import():
    from configsys.plugins import Combine, Vcs, VcsSync, register_vcs
    assert callable(register_vcs) and isinstance(Vcs, type) and isinstance(VcsSync, type)
    assert isinstance(Combine, type)
    for name in ('Vcs', 'VcsSync', 'Combine', 'register_vcs'):
        assert name in api.__all__


def test_every_frozen_vcs_member_exists_and_the_docstring_names_it():
    from configsys.vcs import base
    doc = base.__doc__
    for cls, names in ((api.Vcs, FROZEN_VCS + api.Vcs.REQUIRED),
                       (api.VcsSync, FROZEN_VCS_SYNC + api.VcsSync.REQUIRED + api.VcsSync.BUILD_METHODS),
                       (api.Combine, FROZEN_COMBINE)):
        for name in names:
            assert hasattr(cls, name), f'{cls.__name__}.{name}'
            assert name in doc, f'{cls.__name__}.{name} is not in the frozen list'
    for name in FROZEN_VCS_HELPERS:
        assert hasattr(base, name) and name in doc, name
