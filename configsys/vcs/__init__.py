'''configsys.vcs — version-control backends (docs/todo/vcs-backends-plan.md).

`BACKENDS` maps a `vcs:` name to its `Vcs` class (base.py holds the contract and `SYSTEMS`, every
system configsys knows by sight): git, Jujutsu, Mercurial and Fossil (local commits), Subversion,
CVS and Perforce (held changes — held.py).
'''

from .base import (DEFAULT_PREFERENCE, SYSTEMS, Vcs, VcsSync, backend_for, detect, use_preference,  # noqa: F401
                   use_tool_dirs,
                   build_refusal, for_source, present, unsupported, upstream)
from .git import Git, GitSync  # noqa: F401
from .hg import Hg, HgSync  # noqa: F401
from .jj import Jj, JjSync  # noqa: F401
from .fossil import Fossil, FossilSync  # noqa: F401
from .svn import Svn, SvnSync  # noqa: F401
from .cvs import Cvs, CvsSync  # noqa: F401
from .p4 import P4, P4Sync, use_machine  # noqa: F401

BACKENDS = {'git': Git, 'hg': Hg, 'jj': Jj, 'fossil': Fossil, 'svn': Svn, 'cvs': Cvs, 'p4': P4}


def backend(name):
    '''The `Vcs` class for a `vcs:` name, or None.'''
    return BACKENDS.get(name)
