'''A version-control system from a trusted code plugin (docs/plugins.md §7b; register_vcs): its
backend pair is checked against the contract, it joins every lookup — `vcs:` values, `<name>+<url>`
sources, checkout markers, `vcs-preference:` — and drives checkouts like a core system; a core name
is refused, and two plugins claiming one name is a conflict.'''

import pytest

from configsys import plugins, vcs
from configsys.runner import Runner
from configsys.vcs.git import Git, GitSync


def _toy(name='toy', **attrs):
    '''A complete backend pair: git's, under another name and marker.'''
    cls = type(name.title(), (Git,), dict({'name': name, 'label': name.title(), 'tool': 'git',
                                           'component': 'git', 'markers': (f'.{name}',)}, **attrs))
    cls.sync_class = type(name.title() + 'Sync', (GitSync,), {'vcs_class': cls})
    return cls


def test_a_registered_system_joins_every_lookup(tmp_path):
    cls = plugins.register_vcs(_toy(url_prefixes=('toy://',)))
    assert vcs.BACKENDS['toy'] is cls and vcs.SYSTEMS['toy'].label == 'Toy'
    assert vcs.for_source('toy+https://example.org/r') == ('toy', 'scheme')
    assert vcs.for_source('toy://example.org/r') == ('toy', 'scheme')
    assert vcs.upstream('toy+https://example.org/r') == ('toy', 'https://example.org/r')
    (tmp_path / '.toy').mkdir()
    assert vcs.detect(tmp_path) == 'toy' and vcs.backend_for(tmp_path) is cls
    assert vcs.preference_order()[-1] == 'toy'               # after core's, unless a list names it
    assert vcs.preference_order(['toy', 'git'])[:2] == ['toy', 'git']
    assert vcs.unknown_preferences(['toy']) == [] and vcs.unsupported('toy') is None
    assert vcs.build_refusal('toy') is None                  # git's build fragments, inherited


def test_a_registered_system_syncs_a_plugin(tmp_path):
    plugins.register_vcs(_toy())
    r = Runner(pretend=True)
    plugins.sync(r, tmp_path, [{'source': 'toy+https://example.org/thing', 'ref': None}])
    assert any('clone' in c and 'https://example.org/thing' in c for c in r.calls), r.calls


@pytest.mark.parametrize('cls, why', [
    (_toy('git'), 'built-in'),
    (_toy('Bad Name'), 'lowercase word'),
    (_toy(markers=()), 'markers is empty'),
    (_toy(capabilities=frozenset({'teleport'})), 'unknown capabilities'),
    (type('Half', (vcs.Vcs,), {'name': 'half', 'label': 'H', 'tool': 'h', 'component': 'h',
                               'markers': ('.h',)}), 'sync_class'),
    (object, 'subclass'),
])
def test_an_incomplete_or_clashing_backend_is_refused(cls, why):
    with pytest.raises(ValueError, match=why):
        plugins.register_vcs(cls)
    assert set(vcs.BACKENDS) == vcs.BUILTIN


def test_a_backend_missing_a_required_method_names_it():
    half = type('Half', (vcs.Vcs,), {'name': 'half', 'label': 'H', 'tool': 'h', 'component': 'h',
                                     'markers': ('.h',)})
    half.sync_class = type('HalfSync', (vcs.VcsSync,), {'vcs_class': half})
    with pytest.raises(ValueError, match=r'not implemented: branch, .*sync_class\.clone'):
        plugins.register_vcs(half)


def _code_plugin(tmp_path, key, body):
    pdir = tmp_path / 'plugins' / key
    pdir.mkdir(parents=True)
    (pdir / 'plugin.hu').write_text(f'{{ name: {key}  requires-abi: 1  code: vcsplug.py }}\n')
    (pdir / 'vcsplug.py').write_text(body)
    trust = tmp_path / 'trust.hu'
    plugins.write_trust(trust, {**plugins.read_trust(trust), key: plugins.plugin_identity(pdir)})
    return {'source': str(pdir)}, trust


_BODY = '''from configsys.vcs.git import Git, GitSync

class Toy(Git):
    name, label, tool, component, markers = 'toy', 'Toy', 'git', 'git', ('.toy',)

class ToySync(GitSync):
    vcs_class = Toy

Toy.sync_class = ToySync
VCS = [Toy]
'''


def test_load_code_registers_a_trusted_plugins_vcs_export_and_reports_a_clash(tmp_path, monkeypatch):
    a, trust = _code_plugin(tmp_path, 'one', _BODY)
    b, trust = _code_plugin(tmp_path, 'two', _BODY)
    monkeypatch.setattr(plugins, 'dir_name', lambda source: source.rsplit('/', 1)[-1])
    conflicts = []
    loaded, skipped = plugins.load_code(tmp_path / 'plugins', trust, [a, b], lambda cls: None,
                                        conflicts=conflicts)
    assert skipped == [] and ('one', ['toy']) in loaded and 'toy' in vcs.BACKENDS
    assert any("version-control system 'toy'" in c for c in conflicts), conflicts
