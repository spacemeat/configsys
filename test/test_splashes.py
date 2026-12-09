'''The SPLASH provider ABI (configsys/splashes.py): the registry + register_splash/get_splash, the
Splash base contract, and load_code registering a plugin's `SPLASHES = [...]` export under the same
checksum/ABI/trust gates as DRIVERS. Curses-free — the host frame loop (tui/splash.run_splash) is
exercised by hand.'''

import importlib

import pytest

from configsys import plugins, splashes

# A synthetic splash plugin — a name base never ships, so `splash: aquarium` is genuinely unknown
# until this plugin's code is trusted (the point of the gate).
SPLASH_PY = '''from configsys.plugins import Splash, register_splash

class Aquarium(Splash):
    name = 'aquarium'
    def render(self, frame):
        return frame.progress >= 1.0

SPLASHES = [Aquarium]
'''


@pytest.fixture(autouse=True)
def _restore_splashes():
    '''register_splash mutates a process-global; snapshot + restore so nothing leaks between tests.'''
    snap = dict(splashes._SPLASHES)
    yield
    splashes._SPLASHES.clear()
    splashes._SPLASHES.update(snap)


def _plugin(pdir, manifest, files):
    pdir.mkdir(parents=True)
    (pdir / 'plugin.hu').write_text(manifest)
    for name, text in files.items():
        (pdir / name).write_text(text)
    return pdir


# -- registry + base contract -------------------------------------------------

def test_register_get_and_names():
    class Demo(splashes.Splash):
        name = 'demo-splash'
        def render(self, frame):
            return True

    assert splashes.register_splash(Demo) is Demo          # decorator-friendly (returns the class)
    assert splashes.get_splash('demo-splash') is Demo
    assert 'demo-splash' in splashes.splash_names()
    assert splashes.get_splash('nope') is None


def test_register_requires_a_name():
    class Nameless(splashes.Splash):
        def render(self, frame):
            return True

    with pytest.raises(ValueError):
        splashes.register_splash(Nameless)


def test_base_render_is_abstract():
    s = splashes.Splash.__new__(splashes.Splash)
    with pytest.raises(NotImplementedError):
        s.render(None)


def test_builtin_braille_bar_is_registered():
    import configsys.tui.splash as host  # noqa: F401 — importing registers the built-in `braille-bar`
    assert splashes.get_splash('braille-bar') is not None
    assert 'braille-bar' in splashes._BUILTIN_SPLASH_NAMES
    assert host.DEFAULT_SPLASH == 'braille-bar'


# -- load_code registers SPLASHES under the trust gate ------------------------

def test_load_code_registers_trusted_splashes(tmp_path):
    pdir = _plugin(tmp_path / 'plugins' / 'aqua',
                   '{ name: aqua  requires-abi: 1  code: splash.py }',
                   {'splash.py': SPLASH_PY})
    tf = tmp_path / 'trust.hu'
    decls = [{'source': 'github:x/aqua'}]

    # untrusted -> the splash is NOT registered
    loaded, skipped = plugins.load_code(tmp_path / 'plugins', tf, decls, lambda cls: None)
    assert loaded == [] and 'untrusted' in dict(skipped)['aqua']
    assert splashes.get_splash('aquarium') is None

    # trust the content -> the SPLASHES export is imported + registered (no DRIVERS needed)
    plugins.set_trust(tf, 'aqua', plugins.plugin_identity(pdir))
    loaded, skipped = plugins.load_code(tmp_path / 'plugins', tf, decls, lambda cls: None)
    assert skipped == []
    assert loaded == [('aqua', ['aquarium'])]
    assert splashes.get_splash('aquarium') is not None


def test_load_code_flags_splash_shadowing_a_builtin(tmp_path):
    importlib.import_module('configsys.tui.splash')   # ensure 'braille-bar' is a known built-in
    shadow = SPLASH_PY.replace("name = 'aquarium'", "name = 'braille-bar'").replace('Aquarium', 'Plain')
    pdir = _plugin(tmp_path / 'plugins' / 'shdw',
                   '{ name: shdw  requires-abi: 1  code: splash.py }',
                   {'splash.py': shadow})
    tf = tmp_path / 'trust.hu'
    plugins.set_trust(tf, 'shdw', plugins.plugin_identity(pdir))
    conflicts = []
    plugins.load_code(tmp_path / 'plugins', tf, [{'source': 'github:x/shdw'}],
                      lambda cls: None, conflicts=conflicts)
    assert any("splash 'braille-bar'" in c for c in conflicts)


class _FakeWin:
    '''The handful of curses-window methods run_splash touches.'''
    def __init__(self, h=24, w=80):
        self._hw = (h, w)
        self.frames = 0
    def getmaxyx(self):
        return self._hw
    def nodelay(self, flag):
        pass
    def getch(self):
        return -1
    def noutrefresh(self):
        self.frames += 1
    def erase(self):
        pass
    def addstr(self, y, x, s, attr=0):
        pass
    def clearok(self, flag):
        self.cleared = flag


def test_run_splash_drives_a_provider_and_stops(monkeypatch):
    import curses

    from configsys.tui import splash as hostmod
    monkeypatch.setattr(curses, 'doupdate', lambda: None)
    monkeypatch.setattr(hostmod.time, 'sleep', lambda s: None)

    seen = []

    class Once(splashes.Splash):
        name = 'once'
        min_duration = 0.0
        def render(self, frame):
            seen.append(frame)
            return frame.progress >= 1.0        # at rest once full

    win = _FakeWin()
    hostmod.run_splash(win, pal=None, provider_cls=Once, is_done=lambda: True,
                       frac=lambda: 1.0, counts=lambda: (5, 5), label='x')
    assert len(seen) == 1                        # done immediately -> one frame then stop
    assert seen[0].progress == 1.0 and seen[0].done is True


def test_run_splash_drives_a_raw_truecolor_provider(monkeypatch):
    # a `raw` splash returns an ANSI STRING; the host writes it to the tty (bypassing curses colour)
    # and skips its own curses repaint, then resets colours + clearok's the screen on the way out.
    from configsys.tui import splash as hostmod
    monkeypatch.setattr(hostmod.time, 'sleep', lambda s: None)
    written = []
    monkeypatch.setattr(hostmod, '_tty_write', lambda s: written.append(s))

    class Raw(splashes.Splash):
        name = 'raw-one'
        raw = True
        min_duration = 0.0
        def render(self, frame):
            self.at_rest = frame.progress >= 1.0
            return '\033[1;1H\033[48;2;10;20;30m \033[0m'   # a truecolor frame string

    win = _FakeWin()
    hostmod.run_splash(win, pal=None, provider_cls=Raw, is_done=lambda: True,
                       frac=lambda: 1.0, counts=lambda: (5, 5), label='x')
    joined = ''.join(written)
    assert '\033[?25l' in joined and '48;2;10;20;30' in joined      # cursor hidden + the frame's SGR
    assert joined.rstrip().endswith('\033[?25h') or '\033[?25h' in joined   # cursor restored on exit
    assert win.frames == 0                                          # raw frames skip curses noutrefresh
    assert getattr(win, 'cleared', False) is True                  # clearok set so the TUI wipes it


def test_run_splash_linger_keeps_going_until_a_key(monkeypatch):
    # normally a done+at-rest splash returns on frame 1; with linger it keeps animating until a key
    import curses

    from configsys.tui import splash as hostmod
    monkeypatch.setattr(curses, 'doupdate', lambda: None)
    monkeypatch.setattr(hostmod.time, 'sleep', lambda s: None)

    n = {'frames': 0}

    class AtRest(splashes.Splash):
        name = 'atrest'
        min_duration = 0.0
        def render(self, frame):
            n['frames'] += 1
            return True                              # at rest immediately

    class LingerWin(_FakeWin):
        def getch(self):                             # -1 for a while, then a key ends it
            return ord('q') if n['frames'] >= 5 else -1

    hostmod.run_splash(LingerWin(), pal=_StubPal(), provider_cls=AtRest, is_done=lambda: True,
                       frac=lambda: 1.0, counts=lambda: (1, 1), label='x', linger=True)
    assert n['frames'] >= 5                           # did NOT stop at 'done'; ran until the keypress


def test_splash_on_off_follows_cli_env_config_default(monkeypatch, tmp_path):
    # the one override rule, CLI > env > config > default: --splash-linger > CONFIGSYS_NO_SPLASH >
    # CONFIGSYS_SPLASH=always|linger > the `splash:` setting (off) > shown when there's work
    import types

    from configsys.app import Context, build_parser
    from configsys.tui.startup import _chosen_splash, _splash_forced, _splash_linger
    for var in ('CONFIGSYS_EFFECTS', 'CONFIGSYS_COLOR', 'CONFIGSYS_COLOR_FLAG', 'NO_COLOR',
                'CONFIGSYS_SPLASH', 'CONFIGSYS_NO_SPLASH'):
        monkeypatch.delenv(var, raising=False)

    def ctx(setting, env):
        return types.SimpleNamespace(env=env, reporter=types.SimpleNamespace(level=0),
                                     config=types.SimpleNamespace(splash=lambda: setting,
                                                                  theme=lambda: {}))

    assert _chosen_splash(ctx(None, {})) == (True, None)                       # default
    assert _chosen_splash(ctx('off', {})) == (False, None)                     # config
    c = ctx('off', {'CONFIGSYS_SPLASH': 'always'})                             # env > config
    assert _chosen_splash(c) == (True, None) and _splash_forced(c)
    assert _chosen_splash(ctx(None, {'CONFIGSYS_NO_SPLASH': '1'})) == (False, None)
    assert _chosen_splash(ctx(None, {'CONFIGSYS_NO_SPLASH': '1',               # off beats force,
                                     'CONFIGSYS_SPLASH': 'always'})) == (False, None)   # env vs env
    # CLI > env: --splash-linger replaces both splash variables for the run (as --os does the OS pair)
    monkeypatch.setenv('CONFIGSYS_NO_SPLASH', '1')
    real = Context(build_parser().parse_args(['--home', str(tmp_path), '--os', 'pop', '--pretend',
                                              '--splash-linger', 'inspect']))
    c = ctx('off', real.env)
    assert _chosen_splash(c) == (True, None) and _splash_forced(c) and _splash_linger(c)


def test_run_splash_survives_a_broken_provider(monkeypatch):
    import curses

    from configsys.tui import splash as hostmod
    monkeypatch.setattr(curses, 'doupdate', lambda: None)
    monkeypatch.setattr(hostmod.time, 'sleep', lambda s: None)

    class Broken(splashes.Splash):
        name = 'broken'
        min_duration = 0.0
        def render(self, frame):
            raise RuntimeError('boom')

    win = _FakeWin()
    # a raising render must fall back to the text line and still finish (never brick startup)
    hostmod.run_splash(win, pal=_StubPal(), provider_cls=Broken, is_done=lambda: True,
                       frac=lambda: 0.5, counts=lambda: (1, 2), label='x')


class _StubPal:
    def get(self, role):
        return 0


def test_plain_splash_renders_and_signals_done():
    import configsys.tui.splash as host
    from configsys.splashes import SplashFrame
    p = host.BrailleBarSplash(_FakeWin(), _StubPal(), (24, 80), seed=0)
    mid = SplashFrame(progress=0.5, counts=(5, 10), label='checking', dt=0.03, elapsed=1.0, done=False)
    assert p.render(mid) is False            # still inspecting -> keep going
    end = SplashFrame(progress=1.0, counts=(10, 10), label='checking', dt=0.03, elapsed=2.0, done=True)
    assert p.render(end) is True             # done -> at rest, host may stop


def test_module_with_no_exports_is_skipped(tmp_path):
    pdir = _plugin(tmp_path / 'plugins' / 'empty',
                   '{ name: empty  requires-abi: 1  code: mod.py }',
                   {'mod.py': 'X = 1\n'})
    tf = tmp_path / 'trust.hu'
    plugins.set_trust(tf, 'empty', plugins.plugin_identity(pdir))
    loaded, skipped = plugins.load_code(tmp_path / 'plugins', tf, [{'source': 'github:x/empty'}],
                                        lambda cls: None)
    assert loaded == [] and 'no DRIVERS, SPLASHES or VCS' in dict(skipped)['empty']


# -- plugin name as an alias for its splash (config UX) -----------------------

def test_splash_plugins_and_plugin_name_alias(tmp_path):
    '''A user names the PLUGIN they installed (configsys-splash-blocks), not the provider it calls
    itself internally (blocks). resolve_splash_value maps the sole-splash plugin name -> provider;
    splash_plugins surfaces which plugin provides each splash (for the picker label).'''
    pdir = tmp_path / 'plugins' / 'configsys-splash-blocks'
    _plugin(pdir, '{ name: configsys-splash-blocks  requires-abi: 1'
                  '  provides: { splashes: [ blocks ] }  code: blocks.py }',
            {'blocks.py': 'X = 1\n'})
    decls = [{'source': 'file:/somewhere/configsys-splash-blocks'}]
    pd = tmp_path / 'plugins'

    assert plugins.splash_plugins(pd, decls) == {'blocks': 'configsys-splash-blocks'}
    # the plugin name resolves to its sole provider...
    assert plugins.resolve_splash_value('configsys-splash-blocks', pd, decls) == 'blocks'
    # ...a real provider name passes through (get_splash sees it once registered; here it's unknown
    # so it falls to the plugin map, which has no plugin named 'blocks' -> unchanged)
    assert plugins.resolve_splash_value('blocks', pd, decls) == 'blocks'
    # an unknown value is left alone (existing unknown->default degrade still applies)
    assert plugins.resolve_splash_value('nope', pd, decls) == 'nope'


def test_multi_splash_plugin_name_is_not_aliased(tmp_path):
    '''A plugin providing MORE than one splash can't be aliased by plugin name alone (ambiguous) —
    the value passes through so the user must name the provider.'''
    pdir = tmp_path / 'plugins' / 'combo'
    _plugin(pdir, '{ name: combo  requires-abi: 1  provides: { splashes: [ a  b ] }  code: c.py }',
            {'c.py': 'X = 1\n'})
    decls = [{'source': 'file:/x/combo'}]
    pd = tmp_path / 'plugins'
    assert plugins.splash_plugins(pd, decls) == {'a': 'combo', 'b': 'combo'}
    assert plugins.resolve_splash_value('combo', pd, decls) == 'combo'   # ambiguous -> unchanged


def test_splash_value_hint_flags_multi_splash_plugin(tmp_path):
    '''Setting a plugin that provides 2+ splashes is ambiguous (can't alias by plugin name) — the
    hint names the choices instead of the misleading "unavailable" fallback. A sole-splash plugin,
    a bare provider name, and off/unknown give no hint.'''
    _plugin(tmp_path / 'plugins' / 'combo',
            '{ name: combo  requires-abi: 1  provides: { splashes: [ a  b ] }  code: c.py }',
            {'c.py': 'X=1\n'})
    _plugin(tmp_path / 'plugins' / 'configsys-splash-blocks',
            '{ name: configsys-splash-blocks  requires-abi: 1'
            '  provides: { splashes: [ blocks ] }  code: b.py }', {'b.py': 'X=1\n'})
    pd = tmp_path / 'plugins'
    decls = [{'source': 'file:/x/combo'}, {'source': 'file:/x/configsys-splash-blocks'}]

    hint = plugins.splash_value_hint('combo', pd, decls)
    assert hint and 'multiple splashes' in hint and 'a, b' in hint
    assert plugins.splash_value_hint('configsys-splash-blocks', pd, decls) is None   # sole splash: fine
    assert plugins.splash_value_hint('blocks', pd, decls) is None                    # a provider name
    assert plugins.splash_value_hint('off', pd, decls) is None


# -- `splash: random` provider selection --------------------------------------

def test_random_splash_excludes_the_default_and_is_deterministic_with_rng():
    import random
    from configsys.tui import splash as _hostsplash          # registers the built-in default
    default = _hostsplash.DEFAULT_SPLASH

    class A(splashes.Splash):
        name = 'aq-a'
        def render(self, frame):
            return True

    class B(splashes.Splash):
        name = 'aq-b'
        def render(self, frame):
            return True
    splashes.register_splash(A)
    splashes.register_splash(B)

    picks = {splashes.random_splash(exclude=default, rng=random.Random(s)) for s in range(30)}
    assert picks == {'aq-a', 'aq-b'}                          # only the two plugin splashes, never default
    assert default not in picks


def test_random_splash_is_none_when_only_the_default_is_registered():
    from configsys.tui import splash as _hostsplash
    # snapshot fixture leaves only the built-ins; drop all but the default so there's nothing to pick
    for n in list(splashes._SPLASHES):
        if n != _hostsplash.DEFAULT_SPLASH:
            del splashes._SPLASHES[n]
    assert splashes.random_splash(exclude=_hostsplash.DEFAULT_SPLASH) is None


def test_config_set_splash_does_not_crash(tmp_path):
    '''`config set splash <value>` must not blow up on the splash-resolve warn path (it referenced
    an un-imported `plugins`). Covers 'random' and a plain provider name.'''
    from configsys.app import main
    home = ['--home', str(tmp_path), '--os', 'pop']
    assert main(home + ['config', 'set', 'splash', 'random']) == 0
    assert main(home + ['config', 'set', 'splash', 'blocks']) == 0


def _paced_worker(est):
    # a worker with a fixed estimate, bypassing __init__ (no ctx). Bands = time-share of `est`.
    import time
    from configsys.tui.menu import _InspectWorker
    from configsys import startuptiming
    w = _InspectWorker.__new__(_InspectWorker)
    w._i = w._total = w._pre_n = w._bat_n = 0
    w._est = est
    tot = sum(est[p] for p in startuptiming.PHASES)
    acc = 0.0
    w._band = {}
    for p in startuptiming.PHASES:
        lo = acc / tot; acc += est[p]; w._band[p] = (lo, acc / tot)
    now = time.monotonic()
    w._start = now
    w._t = {'head': now, 'detect': None, 'batch': None, 'inspect': None}
    return w


def test_inspect_worker_frac_is_time_paced_per_phase():
    # each phase's band is paced by ELAPSED TIME toward its learned duration (so the front-loaded scans
    # advance smoothly, not by lurching counts). Real ticks mark where each phase STARTS.
    import time
    from configsys.tui.menu import _PACE_CAP
    est = {'head': 0.3, 'detect': 1.6, 'batch': 1.8, 'inspect': 1.6}
    w = _paced_worker(est)
    tot = sum(est.values())

    # HEAD: at t=0 frac~0; as time elapses it advances within [0, head/tot], capped at _PACE_CAP
    assert w.frac() < 1e-3
    w._t['head'] = time.monotonic() - 0.15                     # halfway through head's 0.3s estimate
    head_hi = est['head'] / tot
    assert 0.3 * head_hi < w.frac() < 0.7 * head_hi

    # DETECT starts -> its band begins right where HEAD's ends (no dip); paces over est['detect']
    det_lo, det_hi = w._band['detect']
    w._t['detect'] = time.monotonic()
    assert abs(w.frac() - det_lo) < 5e-3                       # just started -> band floor
    w._t['detect'] = time.monotonic() - est['detect'] * 10    # long overrun -> capped short of band end
    assert det_lo < w.frac() <= det_lo + (det_hi - det_lo) * _PACE_CAP + 1e-9
    assert w.frac() < det_hi                                   # never a false 100% before the real end

    # INSPECT starts -> its band; the earlier bands are implicitly full (its lo == batch's hi)
    ins_lo, _ = w._band['inspect']
    w._t['inspect'] = time.monotonic()
    assert abs(w.frac() - ins_lo) < 5e-3
    # a skipped phase (detect width 0) collapses its band: head then flows straight into batch
    w2 = _paced_worker({'head': 0.3, 'detect': 0.0, 'batch': 1.8, 'inspect': 1.6})
    assert w2._band['detect'][0] == w2._band['detect'][1]      # zero-width band

    # phase_label tracks the phase
    w._total = w._bat_n = w._pre_n = 0
    assert w.phase_label() == 'loading configuration'
    w._pre_n = 8; assert w.phase_label() == 'scanning installed packages'
    w._bat_n = 5; assert w.phase_label() == 'reading package versions'
    w._total = 10; assert w.phase_label() == 'checking install state'


def test_startuptiming_load_update_roundtrip(tmp_path):
    import types
    from configsys import startuptiming
    paths = types.SimpleNamespace(startup_timing_file=tmp_path / 'st.json', state_dir=tmp_path)
    assert startuptiming.load(paths) == startuptiming._DEFAULTS      # missing -> defaults
    startuptiming.update(paths, {'detect': 3.0, 'inspect': 2.0})
    got = startuptiming.load(paths)
    # EMA pulls the estimate toward the sample (between default and sample)
    assert startuptiming._DEFAULTS['detect'] < got['detect'] < 3.0
    assert got['head'] == startuptiming._DEFAULTS['head']            # unmeasured phase unchanged
    startuptiming.update(paths, {'detect': -5})                      # bad sample ignored, floored
    assert startuptiming.load(paths)['detect'] >= startuptiming.MIN


def test_a_provider_whose_constructor_raises_falls_back_to_text(monkeypatch):
    # B16 / tui-theme-09: a buggy splash never bricks TUI start; a silly fps is clamped
    import curses

    from configsys.tui import splash as hostmod
    monkeypatch.setattr(curses, 'doupdate', lambda: None)
    sleeps = []
    monkeypatch.setattr(hostmod.time, 'sleep', lambda s: sleeps.append(s))
    texts = []
    monkeypatch.setattr(hostmod, '_draw_progress_text', lambda *a: texts.append(a))

    class Broken(splashes.Splash):
        name = 'broken'
        fps = -1
        min_duration = None
        def __init__(self, *a, **k):
            raise AttributeError("'Palette' object has no attribute 'depth'")

    hostmod.run_splash(_FakeWin(), pal=None, provider_cls=Broken, is_done=lambda: True,
                       frac=lambda: 1.0, counts=lambda: (1, 1), label='x')
    assert texts                                  # the plain progress line took over
    assert all(s <= 1.0 for s in sleeps)          # fps clamped to >= 1: no day-long sleep


class _QueueWin(_FakeWin):
    '''A fake window with a real key queue (getch pops it, -1 when empty).'''
    def __init__(self, keys):
        super().__init__()
        self.keys = list(keys)
    def getch(self):
        return self.keys.pop(0) if self.keys else -1


def test_run_splash_discards_typeahead_after_the_skip(monkeypatch):
    # tui-theme-10: keys mashed after the dismiss key must not reach Components as actions
    import curses

    from configsys.tui import splash as hostmod
    monkeypatch.setattr(curses, 'doupdate', lambda: None)
    monkeypatch.setattr(hostmod.time, 'sleep', lambda s: None)
    n = {'polls': 0}

    def is_done():
        n['polls'] += 1
        return n['polls'] > 6                        # inspection still running for six frames

    class Spin(splashes.Splash):
        name = 'spin'
        min_duration = 0.0
        def render(self, frame):
            return frame.done

    win = _QueueWin([ord(' '), ord('x'), ord('L'), ord('X')])
    hostmod.run_splash(win, pal=_StubPal(), provider_cls=Spin, is_done=is_done,
                       frac=lambda: 0.5, counts=lambda: (1, 2), label='x')
    assert win.keys == []                            # nothing left queued for the menu


def test_run_splash_resize_is_not_a_skip(monkeypatch):
    # tui-theme-10: KEY_RESIZE neither skips the animation nor ends a linger show
    import curses

    from configsys.tui import splash as hostmod
    monkeypatch.setattr(curses, 'doupdate', lambda: None)
    monkeypatch.setattr(hostmod.time, 'sleep', lambda s: None)
    n = {'frames': 0}

    class AtRest(splashes.Splash):
        name = 'atrest2'
        min_duration = 0.0
        def render(self, frame):
            n['frames'] += 1
            return True

    class ResizeWin(_FakeWin):
        def getch(self):
            if n['frames'] == 1:
                return curses.KEY_RESIZE
            return ord('q') if n['frames'] >= 4 else -1

    hostmod.run_splash(ResizeWin(), pal=_StubPal(), provider_cls=AtRest, is_done=lambda: True,
                       frac=lambda: 1.0, counts=lambda: (1, 1), label='x', linger=True)
    assert n['frames'] >= 4                          # the resize on frame 1 did not end it
