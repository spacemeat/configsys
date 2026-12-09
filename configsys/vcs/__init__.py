'''configsys.vcs — version-control backends (docs/plugins.md §8a).

`BACKENDS` maps a `vcs:` name to its `Vcs` class (base.py holds the contract — its docstring the
frozen plugin surface — and `SYSTEMS`, every system configsys knows by sight): git, Jujutsu,
Mercurial and Fossil (local commits), Subversion, CVS and Perforce (held changes — held.py), and
whatever a trusted code plugin adds with `register_vcs`.
'''

from . import base as _base
from .base import (DEFAULT_PREFERENCE, SYSTEMS, Combine, System, Vcs, VcsSync, backend_for, detect,  # noqa: F401
                   known, preference_order, unknown_preferences, use_preference, use_tool_dirs,
                   build_refusal, for_source, present, unsupported, upstream)
from .git import Git, GitSync  # noqa: F401
from .hg import Hg, HgSync  # noqa: F401
from .jj import Jj, JjSync  # noqa: F401
from .fossil import Fossil, FossilSync  # noqa: F401
from .svn import Svn, SvnSync  # noqa: F401
from .cvs import Cvs, CvsSync  # noqa: F401
from .p4 import P4, P4Sync, use_machine  # noqa: F401

BACKENDS = {'git': Git, 'hg': Hg, 'jj': Jj, 'fossil': Fossil, 'svn': Svn, 'cvs': Cvs, 'p4': P4}
BUILTIN = frozenset(BACKENDS)

_NAME = __import__('re').compile(r'^[a-z][a-z0-9-]*$')


def contract_gaps(cls):
    '''The `REQUIRED` methods a backend pair leaves as the base class has them (unimplemented) —
    the sync half's build fragments too when it says it `builds`.'''
    sync = getattr(cls, 'sync_class', None)
    gaps = [m for m in Vcs.REQUIRED if getattr(cls, m, None) is getattr(Vcs, m)]
    if isinstance(sync, type) and issubclass(sync, VcsSync):
        need = VcsSync.REQUIRED + (VcsSync.BUILD_METHODS if sync.builds else ())
        gaps += [f'sync_class.{m}' for m in need if getattr(sync, m, None) is getattr(VcsSync, m)]
    return gaps


def register_vcs(cls):
    '''Make a plugin's version-control system known and driven: `cls` subclasses `Vcs` (name, label,
    tool, component, markers — and url_prefixes / speaks_git when its URLs say it) with a
    `sync_class` subclassing `VcsSync` whose `vcs_class` is `cls`. Its `name` becomes a `vcs:` value,
    a `vcs-preference:` entry (ranked after core's unless the list names it), its `<name>+<url>`
    sources and markers are recognized, and checkouts of it sync, commit and push through it. A
    core system's name is refused (built-ins win); a plugin re-registering its own name replaces
    it. Re-exported on the frozen surface as configsys.plugins.register_vcs; only trusted plugin
    code calls it (load_code registers a module's `VCS = [cls, ...]`). Returns `cls`.'''
    name = getattr(cls, 'name', '')
    if not (isinstance(cls, type) and issubclass(cls, Vcs)):
        raise ValueError('register_vcs(cls): cls must subclass configsys.plugins.Vcs')
    if not isinstance(name, str) or not _NAME.match(name):
        raise ValueError(f'register_vcs: {cls.__name__}.name {name!r} must be a lowercase word')
    if name in BUILTIN:
        raise ValueError(f'register_vcs: {name} is a built-in version-control system')
    for attr in ('label', 'tool', 'component'):
        if not getattr(cls, attr, ''):
            raise ValueError(f'register_vcs: {name}: {attr} is empty')
    if not cls.markers:
        raise ValueError(f'register_vcs: {name}: markers is empty (how is a checkout recognized?)')
    sync = cls.sync_class
    if not (isinstance(sync, type) and issubclass(sync, VcsSync) and sync.vcs_class is cls):
        raise ValueError(f'register_vcs: {name}: sync_class must subclass VcsSync with vcs_class = {cls.__name__}')
    unknown = set(cls.capabilities) - _base.CAPABILITIES
    if unknown:
        raise ValueError(f'register_vcs: {name}: unknown capabilities {sorted(unknown)}')
    gaps = contract_gaps(cls)
    if gaps:
        raise ValueError(f'register_vcs: {name}: not implemented: {", ".join(gaps)}')
    SYSTEMS[name] = System(name, cls.label, cls.tool, cls.component, tuple(cls.markers),
                           tuple(cls.url_prefixes), bool(cls.speaks_git))
    BACKENDS[name] = cls
    if name not in _base._REGISTERED:
        _base._REGISTERED.append(name)
    return cls


def _forget_registered():
    '''Drop every plugin-registered system (tests).'''
    for name in list(_base._REGISTERED):
        SYSTEMS.pop(name, None)
        BACKENDS.pop(name, None)
    _base._REGISTERED.clear()


def backend(name):
    '''The `Vcs` class for a `vcs:` name, or None.'''
    return BACKENDS.get(name)
