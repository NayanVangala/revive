"""Tests for web/game.js: syntax, normalizeParams, templates, mount smoke.

Node is required for the JS checks; every test skips gracefully when
node is not on PATH (the source-grep checks still run).
"""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GAME_JS = ROOT / "web" / "game.js"
NODE = shutil.which("node")

TEMPLATES = ["arena", "platformer", "racer", "snake"]


def run_node(script):
    return subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=30,
        cwd=str(ROOT),
    )


@unittest.skipUnless(NODE, "node not available")
class TestGameJsNode(unittest.TestCase):
    def test_node_check_syntax(self):
        result = subprocess.run(
            [NODE, "--check", str(GAME_JS)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_normalize_params(self):
        script = r"""
const assert = require('assert');
const game = require('./web/game.js');
const n = game.normalizeParams;
assert.strictEqual(typeof game.mount, 'function');
assert.deepStrictEqual(game.TEMPLATES,
  ['arena', 'platformer', 'racer', 'snake']);

// Defaults.
let p = n();
assert.strictEqual(p.template, 'arena');
assert.strictEqual(p.enemyCount, 3);
assert.strictEqual(p.collectTarget, 10);
assert.strictEqual(p.lives, 3);
assert.strictEqual(p.speed, 1);
assert.strictEqual(p.gravity, 0.3);
assert.strictEqual(p.mode, 'versus');
assert.strictEqual(p.palette, 'lime');
assert.strictEqual(p.accent, '#BCF015');
assert.strictEqual(n(null).template, 'arena');
assert.strictEqual(n('junk').collectTarget, 10);

// Aliases, and canonical name wins when both are given.
p = n({enemy_count: 5, collect_target: 7});
assert.strictEqual(p.enemyCount, 5);
assert.strictEqual(p.enemy_count, 5);
assert.strictEqual(p.collectTarget, 7);
assert.strictEqual(p.collect_target, 7);
p = n({enemyCount: 2, enemy_count: 5, collectTarget: 4, collect_target: 9});
assert.strictEqual(p.enemyCount, 2);
assert.strictEqual(p.collectTarget, 4);

// Clamping + integer rounding.
p = n({speed: 99, gravity: -3, enemyCount: 99, collectTarget: 0, lives: 99});
assert.strictEqual(p.speed, 2);
assert.strictEqual(p.gravity, 0);
assert.strictEqual(p.enemyCount, 8);
assert.strictEqual(p.collectTarget, 1);
assert.strictEqual(p.lives, 9);
p = n({speed: 0, gravity: 5, enemy_count: -2, collect_target: 999, lives: 0});
assert.strictEqual(p.speed, 0.5);
assert.strictEqual(p.gravity, 1);
assert.strictEqual(p.enemyCount, 0);
assert.strictEqual(p.collectTarget, 50);
assert.strictEqual(p.lives, 1);
p = n({enemyCount: 3.6, collectTarget: 10.4, lives: 2.5});
assert.strictEqual(p.enemyCount, 4);
assert.strictEqual(p.collectTarget, 10);
assert.strictEqual(p.lives, 3);

// Template / mode / palette fallback and case-insensitivity.
for (const t of game.TEMPLATES) assert.strictEqual(n({template: t}).template, t);
assert.strictEqual(n({template: 'SNAKE'}).template, 'snake');
assert.strictEqual(n({template: 'bogus'}).template, 'arena');
assert.strictEqual(n({template: 42}).template, 'arena');
assert.strictEqual(n({mode: 'coop'}).mode, 'coop');
assert.strictEqual(n({mode: 'bogus'}).mode, 'versus');
for (const pal of ['lime', 'amber', 'cyan', 'magenta', 'mono']) {
  p = n({palette: pal});
  assert.strictEqual(p.palette, pal);
  assert.match(p.accent, /^#[0-9A-Fa-f]{6}$/);
}
assert.strictEqual(n({palette: 'bogus'}).palette, 'lime');
assert.strictEqual(n({palette: '#12abEF'}).accent, '#12abef');

// Purity: input is not mutated, output is a fresh object.
const input = {template: 'racer', enemy_count: 6};
const before = JSON.stringify(input);
const out = n(input);
assert.strictEqual(JSON.stringify(input), before);
assert.notStrictEqual(out, input);
console.log(JSON.stringify({ok: true}));
"""
        result = run_node(script)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertTrue(json.loads(result.stdout.strip())["ok"])

    def test_mount_each_template_and_switch(self):
        # Fake canvas/ctx: draw calls are no-ops, so this exercises
        # mount/init/draw/start/setParams(template switch)/restart/destroy
        # for every template without a browser.
        script = r"""
const assert = require('assert');
const game = require('./web/game.js');

function fakeCanvas() {
  const ctx = new Proxy({}, {
    get: (t, k) => (k in t ? t[k] : () => {}),
    set: (t, k, v) => { t[k] = v; return true; },
  });
  return {
    width: 0, height: 0, style: {},
    getContext: () => ctx,
    getAttribute: () => null,
    setAttribute: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    focus: () => {},
  };
}

const events = [];
const handle = game.mount(fakeCanvas(),
  {template: 'arena', enemy_count: 2, collect_target: 5, lives: 4,
   palette: 'cyan', mode: 'coop'},
  (e) => events.push(e));
for (const fn of ['start', 'restart', 'destroy', 'setParams', 'getState']) {
  assert.strictEqual(typeof handle[fn], 'function', fn);
}
let s = handle.getState();
assert.strictEqual(s.template, 'arena');
assert.strictEqual(s.target, 5);
assert.strictEqual(s.lives, 4);
assert.strictEqual(s.enemies.length, 2);
assert.strictEqual(s.params.palette, 'cyan');

handle.start();
assert.strictEqual(handle.getState().playing, true);

for (const t of ['platformer', 'racer', 'snake', 'arena']) {
  handle.setParams({template: t});
  s = handle.getState();
  assert.strictEqual(s.template, t);
  assert.strictEqual(s.score, 0);
  assert.strictEqual(s.playing, true, t + ' keeps playing across switch');
  handle.restart();
  assert.strictEqual(handle.getState().template, t);
}
s = handle.getState();
assert.ok(s.orbs.length > 0, 'arena orbs spawned');

handle.setParams({enemyCount: 6, lives: 2, collectTarget: 3});
s = handle.getState();
assert.strictEqual(s.enemies.length, 6);
assert.strictEqual(s.lives, 2);
assert.strictEqual(s.target, 3);

// Deterministic placement: same params -> same spawns.
const a = game.mount(fakeCanvas(), {template: 'snake'}, () => {});
const b = game.mount(fakeCanvas(), {template: 'snake'}, () => {});
assert.deepStrictEqual(a.getState().enemies, b.getState().enemies);
assert.deepStrictEqual(a.getState().food, b.getState().food);
a.destroy(); b.destroy();

// Let RAF/setTimeout frames step every template briefly, then destroy.
handle.setParams({template: 'snake'});
setTimeout(() => {
  handle.destroy();
  const types = events.map((e) => e.type);
  assert.ok(types.includes('start'), types.join(','));
  assert.ok(types.includes('restart'), types.join(','));
  for (const e of events) {
    assert.ok(['start', 'collect', 'hit', 'win', 'lose', 'restart']
      .includes(e.type), e.type);
    assert.strictEqual(typeof e.message, 'string');
    assert.strictEqual(typeof e.score, 'number');
    assert.strictEqual(typeof e.lives, 'number');
    assert.ok(game.TEMPLATES.includes(e.template), e.template);
  }
  console.log(JSON.stringify({ok: true, events: types.length}));
}, 120);
"""
        result = run_node(script)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertTrue(json.loads(result.stdout.strip())["ok"])


class TestGameJsSource(unittest.TestCase):
    """Grep-ish structural checks; run even without node."""

    @classmethod
    def setUpClass(cls):
        cls.src = GAME_JS.read_text(encoding="utf-8")

    def test_all_templates_present(self):
        for name in TEMPLATES:
            self.assertIn("'%s'" % name, self.src)
            self.assertIn(name, self.src)
        self.assertIn("TEMPLATES", self.src)
        self.assertIn("normalizeParams", self.src)

    def test_public_api_and_guards_present(self):
        for needle in [
            "mount", "start", "restart", "destroy", "setParams", "getState",
            "isFormTarget", "contentEditable", "preventDefault",
            "module.exports", "ReviveGame",
            "enemy_count", "collect_target", "collectTarget", "enemyCount",
            "palette", "versus", "coop",
        ]:
            self.assertIn(needle, self.src, needle)

    def test_no_external_assets(self):
        for needle in ["http://", "https://", "new Image", "fetch("]:
            self.assertNotIn(needle, self.src, needle)


if __name__ == "__main__":
    unittest.main()
