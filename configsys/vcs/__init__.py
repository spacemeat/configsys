'''configsys.vcs — version-control backends (docs/todo/vcs-backends-plan.md).

`BACKENDS` maps a `vcs:` name to its `Vcs` class (base.py holds the contract). Only git so far.
'''

from .base import Vcs, VcsSync, detect  # noqa: F401
from .git import Git, GitSync  # noqa: F401

BACKENDS = {'git': Git}


def backend(name):
    '''The `Vcs` class for a `vcs:` name, or None.'''
    return BACKENDS.get(name)
