'''Phase A of the v3 matrix model (docs/done/profiles-matrix-plan.md): the per-machine `picks:` store —
each machine's Included component set. Writer round-trip, Config accessors, and the plural fan-out
`set_included` action.'''

from configsys import actions, hutext, layers, plugins
from configsys.config import Config


def _cfg(*specs):
    ll = [layers.Layer(f'{r}.hu', r, layers.materialize_string(t)) for r, t in specs]
    return Config(ll)


def test_picks_writer_roundtrip_and_clear(tmp_path):
    f = tmp_path / 'u.hu'
    f.write_text('{ // keep\n  configs: [ dev ] }\n', encoding='utf-8')
    plugins.set_picks(str(f), {'ts-desktop': ['btop', 'neovim'], 'ts-laptop': ['fish']})
    assert plugins.read_picks(str(f)) == {'ts-desktop': ['btop', 'neovim'], 'ts-laptop': ['fish']}
    assert '// keep' in f.read_text() and 'configs: [ dev ]' in f.read_text()   # comment + sibling survive
    plugins.set_picks(str(f), {'ts-desktop': []})                              # empty machine KEPT (a column)
    assert plugins.read_picks(str(f)) == {'ts-desktop': []}                     # picks: IS the registry
    plugins.set_picks(str(f), {})                                              # no machines at all
    assert plugins.read_picks(str(f)) == {} and 'picks' not in f.read_text()   # -> whole node removed


def test_config_picks_included_and_current_machine():
    c = _cfg(('user', '{ machine: ts-desktop  picks: { ts-desktop: [ btop  fd ]  ts-laptop: [ fish ] } }'))
    assert c.current_machine() == 'ts-desktop'                 # from the `machine:` setting
    assert c.included() == {'btop', 'fd'}                      # current machine's set
    assert c.included('ts-laptop') == {'fish'}
    assert c.picks() == {'ts-desktop': ['btop', 'fd'], 'ts-laptop': ['fish']}


def test_current_machine_defaults_without_selection():
    c = _cfg(('user', '{ picks: { this-machine: [ htop ] } }'))
    assert c.current_machine() == 'this-machine'               # no `machine:` -> the default key
    assert c.included() == {'htop'}


def test_picks_layer_replace_per_machine():
    # a later machine-role layer replaces a machine's list (local top config wins)
    c = _cfg(('primary', '{ picks: { m1: [ a  b ] } }'),
             ('user', '{ picks: { m1: [ a  c ] } }'))
    assert c.included('m1') == {'a', 'c'}


def _ctx(tmp_path):
    from configsys.app import Context, build_parser
    d = tmp_path / '.config' / 'configsys'
    d.mkdir(parents=True, exist_ok=True)
    (d / 'configsys.hu').write_text('{ machine: [ ts-desktop ] }')
    return Context(build_parser().parse_args(['--home', str(tmp_path), '--os', 'pop', 'inspect']))


def test_requested_includes_picks(tmp_path):
    # the current machine's picks ARE requested() (the install set)
    from configsys.app import Context, build_parser
    d = tmp_path / '.config' / 'configsys'
    d.mkdir(parents=True, exist_ok=True)
    (d / 'configsys.hu').write_text('{ }')                      # nothing picked yet
    ctx = Context(build_parser().parse_args(['--home', str(tmp_path), '--os', 'pop', 'inspect']))
    assert 'btop' not in ctx.config.requested()
    actions.set_included(ctx, 'btop', [ctx.config.current_machine()], True)
    assert ctx.config.requested().get('btop') == ['picks']


def test_rename_machine_carries_picks(tmp_path):
    from configsys.app import Context, build_parser
    d = tmp_path / '.config' / 'configsys'
    d.mkdir(parents=True, exist_ok=True)
    (d / 'configsys.hu').write_text(
        '{\n  machine: ts-desktop\n  picks: { ts-desktop: [ btop  fd ] }\n}\n')
    ctx = Context(build_parser().parse_args(['--home', str(tmp_path), '--os', 'pop', 'inspect']))
    ok, new = actions.rename_machine(ctx, 'ts-desktop', 'ts-laptop')
    assert ok and new == 'ts-laptop'
    assert 'ts-laptop' in ctx.config.machine_names() and 'ts-desktop' not in ctx.config.machine_names()
    assert ctx.config.included('ts-laptop') == {'btop', 'fd'}          # picks carried over
    assert ctx.config.current_machine() == 'ts-laptop'                 # selection re-pointed
    assert actions.rename_machine(ctx, 'ts-laptop', 'ts-laptop')[0] is False   # same name -> no-op


def test_requested_signature_tracks_picks_and_machine(tmp_path):
    # the TUI rebuilds Components when frozenset(requested()) changes — verify it moves on a pick edit
    # AND on a current-machine switch (the two triggers the user asked to honor).
    from configsys.app import Context, build_parser
    d = tmp_path / '.config' / 'configsys'
    d.mkdir(parents=True, exist_ok=True)
    (d / 'configsys.hu').write_text(
        '{\n  machine: alpha\n  picks: { alpha: [ btop ]  beta: [ fzf ] }\n}\n')

    def ctx():
        return Context(build_parser().parse_args(['--home', str(tmp_path), '--os', 'pop', 'inspect']))

    c = ctx()
    sig = frozenset(c.config.requested())
    assert 'btop' in sig and 'fzf' not in sig                 # alpha's set drives it
    actions.set_included(c, 'fd', ['alpha'], True)            # a local-machine pick change
    assert frozenset(c.config.requested()) != sig            # -> Components must rebuild
    c = ctx()
    actions.set_machine_active(c, 'beta')                     # the local machine ITSELF changes
    c = ctx()
    beta_sig = frozenset(c.config.requested())
    assert 'fzf' in beta_sig and 'btop' not in beta_sig      # -> different install set, rebuild


def test_rename_materializes_synthetic_current(tmp_path):
    # renaming the un-named default 'this-machine' renames its picks key and re-points the machine:
    # selection — nothing was named before.
    from configsys.app import Context, build_parser
    d = tmp_path / '.config' / 'configsys'
    d.mkdir(parents=True, exist_ok=True)
    (d / 'configsys.hu').write_text('{ scope: user }')
    ctx = Context(build_parser().parse_args(['--home', str(tmp_path), '--os', 'pop', 'inspect']))
    assert ctx.config.current_machine() == 'this-machine' and ctx.config.machine_names() == []
    actions.set_included(ctx, 'btop', ['this-machine'], True)
    ok, new = actions.rename_machine(ctx, 'this-machine', 'desktop')
    assert ok and new == 'desktop'
    assert 'desktop' in ctx.config.machine_names()            # picks key renamed
    assert ctx.config.current_machine() == 'desktop'          # selection re-pointed
    assert ctx.config.included('desktop') == {'btop'}         # picks carried


def test_add_machine_creates_empty_column(tmp_path):
    # add_machine registers an empty picks entry — the column exists before any pick, and survives.
    from configsys.app import Context, build_parser
    d = tmp_path / '.config' / 'configsys'
    d.mkdir(parents=True, exist_ok=True)
    (d / 'configsys.hu').write_text('{ scope: user }')
    ctx = Context(build_parser().parse_args(['--home', str(tmp_path), '--os', 'pop', 'inspect']))
    ok, _ = actions.add_machine(ctx, 'laptop')
    assert ok and 'laptop' in ctx.config.machine_names()      # empty column exists
    assert ctx.config.included('laptop') == set()             # ...with no picks yet
    assert actions.add_machine(ctx, 'laptop')[0] is False     # duplicate refused
    # removing it drops the column
    ch, _ = actions.remove_machine(ctx, 'laptop')
    assert ch and 'laptop' not in ctx.config.machine_names()


def test_set_included_fans_out_across_machines(tmp_path):
    ctx = _ctx(tmp_path)
    n, label = actions.set_included(ctx, 'btop', ['ts-desktop', 'ts-laptop'], True)
    assert n == 2 and label == 'top config'          # no primary blessed -> the portable target IS local
    assert ctx.config.included('ts-desktop') == {'btop'} and ctx.config.included('ts-laptop') == {'btop'}
    # a re-add is a no-op on the machine that already has it; drop removes only where present
    n2, _ = actions.set_included(ctx, 'btop', ['ts-desktop'], False)
    assert n2 == 1
    assert ctx.config.included('ts-desktop') == set() and ctx.config.included('ts-laptop') == {'btop'}


# -- portability: picks default to the primary plugin (dispositions stay local) --------------------

def _local_file(tmp_path):
    return tmp_path / '.config' / 'configsys' / 'configsys.hu'


def test_set_included_targets_primary_by_default(tmp_path, monkeypatch):
    # with a primary blessed, a fresh machine's picks land in the PRIMARY (portable), not local.
    ctx = _ctx(tmp_path)
    primary = tmp_path / 'primary.hu'
    primary.write_text('{ }\n')
    monkeypatch.setattr(actions, '_primary_data_file', lambda c: (str(primary), 'my-primary'))
    n, label = actions.set_included(ctx, 'btop', ['boxA'], True)
    assert n == 1 and label == 'my-primary'
    assert plugins.read_picks(str(primary)) == {'boxA': ['btop']}
    assert 'picks' not in _local_file(tmp_path).read_text()       # local untouched


def test_set_included_respects_a_local_override(tmp_path, monkeypatch):
    # a machine the LOCAL config already overrides keeps its edits local (a local list shadows primary
    # per machine), so the write stays effective — the layer stack is preserved.
    ctx = _ctx(tmp_path)
    plugins.set_picks(str(_local_file(tmp_path)), {'boxA': ['htop']})
    primary = tmp_path / 'primary.hu'
    primary.write_text('{ }\n')
    monkeypatch.setattr(actions, '_primary_data_file', lambda c: (str(primary), 'my-primary'))
    ctx.invalidate()
    n, label = actions.set_included(ctx, 'btop', ['boxA'], True)
    assert n == 1 and label == 'top config'                       # stayed local (the override lives there)
    assert plugins.read_picks(str(_local_file(tmp_path))) == {'boxA': ['btop', 'htop']}  # written sorted
    assert plugins.read_picks(str(primary)) == {}                 # primary untouched


def test_move_picks_to_primary(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)
    plugins.set_picks(str(_local_file(tmp_path)), {'a': ['btop', 'fd'], 'b': ['fish']})
    primary = tmp_path / 'primary.hu'
    primary.write_text('{ }\n')
    monkeypatch.setattr(actions, '_primary_data_file', lambda c: (str(primary), 'my-primary'))
    ctx.invalidate()
    n, label = actions.move_picks_to_primary(ctx)
    assert n == 3 and label == 'my-primary'
    assert plugins.read_picks(str(primary)) == {'a': ['btop', 'fd'], 'b': ['fish']}
    assert plugins.read_picks(str(_local_file(tmp_path))) == {}   # local shadow cleared


def test_move_picks_to_primary_noop_without_primary(tmp_path):
    # no primary blessed -> edit_target falls back to local, so there's nowhere portable to move to
    ctx = _ctx(tmp_path)
    plugins.set_picks(str(_local_file(tmp_path)), {'a': ['btop']})
    ctx.invalidate()
    assert actions.move_picks_to_primary(ctx) == (0, 'no primary')
    assert plugins.read_picks(str(_local_file(tmp_path))) == {'a': ['btop']}   # left in place


def test_clear_machine_clears_both_layers(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)
    primary = tmp_path / 'primary.hu'
    primary.write_text('{ }\n')
    plugins.set_picks(str(_local_file(tmp_path)), {'m': ['a']})
    plugins.set_picks(str(primary), {'m': ['b'], 'other': ['c']})
    monkeypatch.setattr(actions, '_primary_data_file', lambda c: (str(primary), 'my-primary'))
    ctx.invalidate()
    changed, _ = actions.set_included_clear_machine(ctx, 'm')
    assert changed
    assert 'm' not in plugins.read_picks(str(_local_file(tmp_path)))
    assert plugins.read_picks(str(primary)) == {'other': ['c']}   # m dropped, sibling kept


# -- review-2026-11-2 config-layers-15 / -16 ---------------------------------------------------------

def test_a_single_name_pick_is_a_one_item_list(tmp_path):
    c = _cfg(('user', '{ machine: laptop  picks: { laptop: btop  m: [ fd ] } }'))
    assert c.included() == {'btop'} and 'laptop' in c.machine_names()
    assert list(c.requested()) == ['btop']
    f = tmp_path / 'u.hu'
    f.write_text('{ picks: { laptop: btop  m: [ fd ] } }\n', encoding='utf-8')
    assert plugins.read_picks(str(f)) == {'laptop': ['btop'], 'm': ['fd']}


def test_requested_keeps_the_picks_order_across_hash_seeds(tmp_path):
    import os
    import subprocess
    import sys
    picks = ['zsh', 'btop', 'ripgrep', 'fd', 'neovim', 'fish', 'tmux']
    c = _cfg(('user', '{ picks: { this-machine: [ %s ] } }' % '  '.join(picks)))
    assert list(c.requested()) == picks
    code = ('from configsys import layers; from configsys.config import Config; '
            'print(list(Config([layers.Layer("u.hu", "user", layers.materialize_string('
            '"{ picks: { this-machine: [ %s ] } }"))]).requested()))' % '  '.join(picks))
    root = os.path.join(os.path.dirname(__file__), '..')
    outs = {subprocess.run([sys.executable, '-c', code], cwd=root, capture_output=True, text=True,
                           env={**os.environ, 'PYTHONHASHSEED': seed}).stdout for seed in ('1', '2')}
    assert outs == {str(picks) + '\n'}


def test_a_long_picks_list_is_sorted_and_wrapped_one_line_per_letter(tmp_path):
    # a few hundred picks is normal: written one line per starting letter (wrapped within a letter at
    # hutext.WIDTH), so adding a pick changes only its own line of the diff
    f = tmp_path / 'u.hu'
    f.write_text('{ }\n', encoding='utf-8')
    comps = ['zoxide', 'btop', 'bat', 'fd', 'fish'] + [f'font-{n:03d}' for n in range(30)] + ['htop']
    plugins.set_picks(str(f), {'desk': comps, 'laptop': ['fish', 'btop']})
    text = f.read_text()
    body = text[text.index('desk: [') + len('desk: ['):text.index(']', text.index('desk: ['))]
    rows = [r.strip() for r in body.strip().splitlines()]
    assert rows[0] == 'bat  btop' and rows[-2:] == ['htop', 'zoxide']
    assert all(len(r) <= hutext.WIDTH for r in text.splitlines())
    assert {r.split()[0][0] for r in rows if r.startswith('f')} == {'f'} and len(rows) > 4  # f wraps
    assert 'laptop: [ btop  fish ]' in text                     # a short list stays on one line
    assert sorted(plugins.read_picks(str(f))['desk']) == sorted(comps)

    before = text.splitlines()
    plugins.set_picks(str(f), {'desk': comps + ['helix'], 'laptop': ['fish', 'btop']})
    after = f.read_text().splitlines()
    assert len(after) == len(before) and sum(a != b for a, b in zip(before, after)) == 1


def test_list_settings_sort_a_set_and_keep_an_ordered_list(tmp_path):
    f = tmp_path / 'u.hu'
    f.write_text('{ }\n', encoding='utf-8')
    plugins.set_list_section(str(f), 'disabled-drivers', ['snap', 'flatpak', 'appImage'])
    plugins.set_list_section(str(f), 'driver-preference', ['tarball', 'native', 'brew'])
    text = f.read_text()
    assert 'disabled-drivers: [ appImage  flatpak  snap ]' in text      # a set: sorted
    assert 'driver-preference: [ tarball  native  brew ]' in text       # order is meaning: kept


def test_dispositions_are_written_sorted_in_letter_rows(tmp_path):
    f = tmp_path / 'u.hu'
    f.write_text('{ }\n', encoding='utf-8')
    plugins.set_dispositions(str(f), {'zed': 'seen', 'bat': 'seen', 'btop': 'interesting'})
    assert 'bat: seen  btop: interesting\n' in f.read_text() and '    zed: seen\n' in f.read_text()
    assert plugins.read_dispositions(str(f)) == {'bat': 'seen', 'btop': 'interesting', 'zed': 'seen'}


def test_pins_are_written_sorted_in_letter_rows(tmp_path):
    f = tmp_path / 'u.hu'
    f.write_text('{ }\n', encoding='utf-8')
    pins = {'zoxide': 'cargo', 'kicad': 'kicad-3d', 'go': 'tarball', 'git': 'native'}
    plugins.set_pins(str(f), pins)
    text = f.read_text()
    assert 'pins: {\n        git: native  go: tarball\n        kicad: kicad-3d\n        zoxide: cargo\n    }' in text
    assert plugins.read_pins(str(f)) == pins
