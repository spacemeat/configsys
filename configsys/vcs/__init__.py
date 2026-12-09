'''configsys.vcs — version-control backends (docs/todo/vcs-backends-plan.md).

`BACKENDS` maps a `vcs:` name to its `Vcs` class (base.py holds the contract and `SYSTEMS`, every
system configsys knows by sight): git and Mercurial so far.
'''

from .base import (DEFAULT_PREFERENCE, SYSTEMS, Vcs, VcsSync, backend_for, detect, use_preference,  # noqa: F401
                   use_tool_dirs,
                   for_source, present, unsupported)
from .git import Git, GitSync  # noqa: F401
from .hg import Hg, HgSync  # noqa: F401
from .jj import Jj, JjSync  # noqa: F401
from .fossil import Fossil, FossilSync  # noqa: F401

BACKENDS = {'git': Git, 'hg': Hg, 'jj': Jj, 'fossil': Fossil}


def backend(name):
    '''The `Vcs` class for a `vcs:` name, or None.'''
    return BACKENDS.get(name)
