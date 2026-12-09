'''The version-control backends (configsys/vcs/; docs/todo/vcs-backends-plan.md phase 0): every
backend fills the whole `Vcs` / `VcsSync` contract, declares only known capabilities and is found by
`detect`; and NO git command is spelled outside configsys/vcs/ — a new call site has to go through a
backend, or the next system (hg, svn, …) silently misses it.'''

import ast
import io
import re
import tokenize
from pathlib import Path

import pytest

from configsys import vcs
from configsys.runner import Runner
from configsys.vcs import base
from configsys.vcs.git import Git, GitSync

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / 'configsys'


def _abstract(cls):
    '''The methods `cls` leaves to a backend (their body raises NotImplementedError).'''
    out = set()
    tree = ast.parse(Path(base.__file__).read_text(encoding='utf-8'))
    node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls.__name__)
    for fn in node.body:
        if isinstance(fn, ast.FunctionDef) and any(
                isinstance(s, ast.Raise) and 'NotImplementedError' in ast.unparse(s) for s in fn.body):
            out.add(fn.name)
    return out


@pytest.mark.parametrize('name', sorted(vcs.BACKENDS))
def test_every_backend_fills_the_contract(name):
    cls = vcs.BACKENDS[name]
    assert issubclass(cls, base.Vcs) and cls.name == name and cls.tool and cls.component and cls.markers
    assert cls.capabilities <= base.CAPABILITIES
    sync = cls.sync_class
    assert issubclass(sync, base.VcsSync) and sync.vcs_class is cls
    for meth in _abstract(base.Vcs):
        assert getattr(cls, meth) is not getattr(base.Vcs, meth), f'{name}: {meth} not implemented'
    for meth in _abstract(base.VcsSync) - (set() if sync.builds else set(base.VcsSync.BUILD_METHODS)):
        assert getattr(sync, meth) is not getattr(base.VcsSync, meth), f'{name} sync: {meth} not implemented'
    assert sync.builds or sync.build_refusal, f'{name}: no build, and no sentence saying why'
    assert sync.builds or not sync.go_builds


def test_the_contract_has_both_halves():
    assert {'branch', 'dirty', 'commit_paths', 'has_identity', 'unshared_work'} <= _abstract(base.Vcs)
    assert {'clone', 'update', 'checkout', 'remote_tags', 'remote_branches'} <= _abstract(base.VcsSync)


def test_detect_reads_the_checkout(tmp_path):
    assert base.detect(tmp_path) is None and base.backend_for(tmp_path) is None
    (tmp_path / '.git').mkdir()
    assert base.detect(tmp_path) == 'git' and base.backend_for(tmp_path) is Git and Git.holds(tmp_path)
    assert vcs.backend('git') is Git and vcs.backend('nope') is None


def test_every_backend_matches_its_system_entry():
    for name, cls in vcs.BACKENDS.items():
        sysm = vcs.SYSTEMS[name]
        assert (cls.tool, cls.component, cls.markers) == (sysm.tool, sysm.component, sysm.markers)


def test_a_backend_binds_its_sync_half(tmp_path):
    r = Runner(pretend=True)
    s = Git(tmp_path).sync(r)
    assert isinstance(s, GitSync) and s.root == tmp_path and s.runner is r


def test_git_capabilities_back_every_feature_the_primary_uses_today():
    assert Git.can(base.LOCAL_COMMITS) and Git.can(base.SIGNATURES) and Git.can(base.MERGE_TOOL)
    assert Git.capabilities == base.CAPABILITIES


def test_a_system_that_cannot_verify_signatures_fails_closed(tmp_path):
    class NoSigs(base.Vcs):
        pass
    assert NoSigs(tmp_path).head_signed() is False


# -- no git spelled outside configsys/vcs/ --------------------------------------------------------

# a git subcommand at the start of a command (a string's start, or after a shell separator / `$(`)
_GIT_CMD = re.compile(r'(?:^|[;&|({]\s*|\$\(\s*)git\s+(?:-C\b|clone\b|init\b|fetch\b|ls-remote\b|'
                      r'rev-parse\b|status\b|checkout\b|log\b|commit\b|add\b|remote\b|merge\b|'
                      r'show-ref\b|symbolic-ref\b|clean\b|config\b|describe\b|push\b|reset\b|stash\b)'
                      r'(?!\s*\+)')                       # `git init + push` is prose
_ARGV = re.compile(r"""\[\s*['"]git['"]\s*,""")


def _docstring_lines(src):
    lines = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = node.body[0] if node.body else None
            if (isinstance(doc, ast.Expr) and isinstance(doc.value, ast.Constant)
                    and isinstance(doc.value.value, str)):
                lines.update(range(doc.lineno, doc.end_lineno + 1))
    return lines


def _strings(path):
    '''(line, text) of every string literal in `path` (f-string pieces included) but docstrings.'''
    src = path.read_text(encoding='utf-8')
    docs = _docstring_lines(src)
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.start[0] in docs:
            continue
        if tok.type == tokenize.STRING or tok.type == getattr(tokenize, 'FSTRING_MIDDLE', -1):
            yield tok.start[0], tok.string
    for i, line in enumerate(src.splitlines(), 1):
        if _ARGV.search(line):
            yield i, line


def test_no_git_command_is_spelled_outside_the_vcs_package():
    hits = []
    for path in sorted(PKG.rglob('*.py')):
        if 'vcs' in path.relative_to(PKG).parts[:1]:
            continue
        for line, text in _strings(path):
            body = text.lstrip('rbuRBUfF').strip('\'"')
            for m in _GIT_CMD.finditer(body):
                if '`' in body[max(0, m.start() - 1):m.end()] or body[:m.start()].count('`') % 2:
                    continue                       # a hint in backticks, shown to the user — not run
                hits.append(f'{path.relative_to(ROOT)}:{line}: {body[m.start():m.end() + 30]!r}')
            if _ARGV.search(text):
                hits.append(f'{path.relative_to(ROOT)}:{line}: argv {text.strip()[:60]!r}')
    assert not hits, 'run git through configsys/vcs/ (a Vcs / VcsSync method):\n' + '\n'.join(hits)
