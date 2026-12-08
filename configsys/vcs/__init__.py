'''configsys.vcs — version-control backends (docs/todo/vcs-backends-plan.md).

`BACKENDS` maps a `vcs:` name to its `Vcs` class (base.py holds the contract and `SYSTEMS`, every
system configsys knows by sight). Only git has a backend so far.
'''

from .base import (DEFAULT_PREFERENCE, SYSTEMS, Vcs, VcsSync, backend_for, detect,  # noqa: F401
                   for_source, present, unsupported)
from .git import Git, GitSync  # noqa: F401

BACKENDS = {'git': Git}


def backend(name):
    '''The `Vcs` class for a `vcs:` name, or None.'''
    return BACKENDS.get(name)
