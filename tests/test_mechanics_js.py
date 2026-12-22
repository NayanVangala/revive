"""Tests for web/mechanics-engine.js.

Node is required for the JS checks; they skip gracefully when node is
not on PATH (the source-grep checks still run).
"""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE_JS = ROOT / "web" / "mechanics-engine.js"
NODE = shutil.which("node")

EXPECTED_MODULES = [
    "collect", "avoid", "chase", "shoot", "jump", "race",
    "snake_growth", "timer", "lives", "combo", "powerup",
    "patrol", "hazards", "keys_doors", "boss",
]


def run_node(script):
    return subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=30,
        cwd=str(ROOT),
    )


@unittest.skipUnless(NODE, "node not available")
class TestMechanicsNode(unittest.TestCase):
    def assert_node_ok(self, script):
        result = run_node(script)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertTrue(json.loads(result.stdout.strip().splitlines()[-1])["ok"])

    def test_node_check_syntax(self):
        result = subprocess.run(
            [NODE, "--check", str(ENGINE_JS)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_modules_and_validate_config(self):
        self.assert_node_ok(r"""
const assert = require('assert');
const m = require('./web/mechanics-engine.js');

assert.ok(Array.isArray(m.MODULES));
assert.ok(m.MODULES.length >= 12, 'at least 12 modules');
for (const name of ['collect','avoid','chase','shoot','jump','race',
    'snake_growth','timer','lives','combo','powerup','patrol',
    'hazards','keys_doors','boss']) {
  assert.ok(m.MODULES.includes(name), name);
}
assert.strictEqual(typeof m.validateConfig, 'function');
assert.strictEqual(typeof m.createSimulation, 'function');
assert.strictEqual(typeof m.createGame, 'function');

// Defaults + never throws on junk.
for (const junk of [undefined, null, 42, 'nope', [], {modules: 7},
    {palette: {}}, {speed: 'fast'}]) {
  const c = m.validateConfig(junk);
  assert.ok(Array.isArray(c.modules));
  assert.ok(Array.isArray(c.palette) && c.palette.length >= 3);
  for (const hex of c.palette) assert.match(hex, /^#[0-9a-f]{6}$/);
}
let c = m.validateConfig();
assert.strictEqual(c.speed, 1);
assert.strictEqual(c.lives, 3);
assert.strictEqual(c.collect_target, 10);

// Clamping every documented range, both ends.
c = m.validateConfig({speed: 99, gravity: 5, enemy_count: 99,
  collect_target: 999, lives: 99, timer_seconds: 9999});
assert.strictEqual(c.speed, 2);
assert.strictEqual(c.gravity, 1);
assert.strictEqual(c.enemy_count, 8);
assert.strictEqual(c.collect_target, 50);
assert.strictEqual(c.lives, 9);
assert.strictEqual(c.timer_seconds, 600);
c = m.validateConfig({speed: 0, gravity: -2, enemy_count: -3,
  collect_target: 0, lives: 0, timer_seconds: -5});
assert.strictEqual(c.speed, 0.5);
assert.strictEqual(c.gravity, 0);
assert.strictEqual(c.enemy_count, 0);
assert.strictEqual(c.collect_target, 1);
assert.strictEqual(c.lives, 1);
assert.strictEqual(c.timer_seconds, 0);

// camelCase aliases + nested params.
c = m.validateConfig({enemyCount: 5, collectTarget: 7, timerSeconds: 30});
assert.strictEqual(c.enemy_count, 5);
assert.strictEqual(c.collect_target, 7);
assert.strictEqual(c.timer_seconds, 30);
c = m.validateConfig({params: {speed: 1.5, lives: 5}});
assert.strictEqual(c.speed, 1.5);
assert.strictEqual(c.lives, 5);

// Unknown modules filtered, duplicates dropped, order kept.
c = m.validateConfig({modules: ['boss', 'bogus', 'collect', 'boss', 42]});
assert.deepStrictEqual(c.modules, ['boss', 'collect']);
c = m.validateConfig({modules: []});
assert.deepStrictEqual(c.modules, []);

// Palette: hex array sanitized/expanded, named palette, junk fallback.
c = m.validateConfig({palette: ['#ABC', 'junk', '#12abEF', '#aabbcc']});
assert.strictEqual(c.palette[0], '#aabbcc');
assert.strictEqual(c.palette[1], '#12abef');
c = m.validateConfig({palette: 'cyan'});
assert.strictEqual(c.paletteName, 'cyan');
assert.strictEqual(c.palette[0], '#22d3ee');
c = m.validateConfig({palette: 'not-a-palette'});
assert.strictEqual(c.palette[0], '#bcf015');
c = m.validateConfig({palette: '#ff0000'});
assert.strictEqual(c.palette[0], '#ff0000');

// Timer module with no explicit seconds gets a playable default.
c = m.validateConfig({modules: ['timer']});
assert.ok(c.timer_seconds > 0);
c = m.validateConfig({modules: ['timer'], timer_seconds: 0});
assert.strictEqual(c.timer_seconds, 0);

// Purity: input untouched.
const input = {modules: ['collect'], speed: 99, palette: ['#ABC']};
const before = JSON.stringify(input);
m.validateConfig(input);
assert.strictEqual(JSON.stringify(input), before);
console.log(JSON.stringify({ok: true}));
""")

    def test_object_modules_collect_and_boss(self):
        """Regression: server module objects {id,label,params} must
        not be dropped by sanitizeModules (was: zero modules)."""
        self.assert_node_ok(r"""
const assert = require('assert');
const m = require('./web/mechanics-engine.js');

// Server-shaped config: module objects, not id strings.
const serverCfg = {
  modules: [
    {id: 'collect', label: 'Collect', params: {target: 5, sparkle: true}},
    {id: 'boss', label: 'Boss fight', params: {health: 4}},
  ],
  collect_target: 5,
  boss_health: 4,
  lives: 9,
};
const before = JSON.stringify(serverCfg);
const c = m.validateConfig(serverCfg);
assert.deepStrictEqual(c.modules, ['collect', 'boss'],
  'object modules normalize to ids, none dropped');
assert.deepStrictEqual(c.moduleParams, {
  collect: {target: 5, sparkle: true},
  boss: {health: 4},
}, 'per-module params preserved in moduleParams');
assert.strictEqual(JSON.stringify(serverCfg), before, 'input untouched');
c.moduleParams.collect.target = 99;
assert.strictEqual(serverCfg.modules[0].params.target, 5,
  'moduleParams is a copy, not a reference into the input');

// Re-validating a validated config keeps moduleParams (createGame
// validates, then createSimulation validates again).
const again = m.validateConfig(m.validateConfig(serverCfg));
assert.deepStrictEqual(again.modules, ['collect', 'boss']);
assert.deepStrictEqual(again.moduleParams.collect,
  {target: 5, sparkle: true});
assert.deepStrictEqual(again.moduleParams.boss, {health: 4});

// Mixed strings + objects, unknown/junk entries, duplicates.
const mixed = m.validateConfig({modules: [
  'timer',
  {id: 'keys-doors', label: 'Keys', params: {hint: 'gold'}},
  {id: 'bogus', label: 'Nope', params: {x: 1}},
  {label: 'no id'},
  null, 42,
  {id: 'timer', params: {seconds: 60}},
]});
assert.deepStrictEqual(mixed.modules, ['timer', 'keys_doors']);
assert.deepStrictEqual(mixed.moduleParams.keys_doors, {hint: 'gold'});
assert.deepStrictEqual(mixed.moduleParams.timer, {seconds: 60},
  'duplicate object entry merges its params');
assert.ok(!('bogus' in mixed.moduleParams));

// Both modules active in a simulation built straight from the
// server config: orbs spawn for collect, boss spawns for boss.
const sim = m.createSimulation(serverCfg, 7);
assert.deepStrictEqual(sim.state.modules, ['collect', 'boss']);
assert.deepStrictEqual(sim.config.modules, ['collect', 'boss']);
assert.deepStrictEqual(sim.state.config.moduleParams.boss, {health: 4});
assert.ok(sim.state.orbs.length > 0, 'collect active: orbs spawned');
assert.ok(sim.state.boss, 'boss active: boss spawned');
assert.strictEqual(sim.state.boss.hp, 4);
assert.ok(sim.state.objective.includes('Collect'), sim.state.objective);
assert.ok(sim.state.objective.includes('Boss HP'), sim.state.objective);
sim.step({right: true, shoot: true});
assert.strictEqual(sim.state.tick, 1);
assert.strictEqual(sim.state.outcome, null);
console.log(JSON.stringify({ok: true}));
""")

    def test_simulation_deterministic(self):
        self.assert_node_ok(r"""
const assert = require('assert');
const m = require('./web/mechanics-engine.js');
const cfg = {modules: ['collect','chase','patrol','combo','powerup'],
  collect_target: 50, enemy_count: 4, lives: 9};
function run(seed) {
  const sim = m.createSimulation(cfg, seed);
  const inputs = [{right: true}, {down: true}, {left: true, shoot: true},
    {up: true}, {}];
  for (let i = 0; i < 240; i++) sim.step(inputs[i % inputs.length]);
  return sim.getState();
}
const a = run(1234);
const b = run(1234);
assert.deepStrictEqual(a, b, 'same seed + inputs => identical state');
assert.strictEqual(a.tick, 240);
assert.deepStrictEqual(a.modules, cfg.modules);
assert.ok(a.player && typeof a.player.x === 'number');
assert.strictEqual(typeof a.score, 'number');
assert.strictEqual(typeof a.lives, 'number');
assert.ok('outcome' in a);
assert.strictEqual(a.bots.length, 3, 'bots present');
const other = run(9876);
assert.notDeepStrictEqual(
  a.orbs.map(o => [o.x, o.y]), other.orbs.map(o => [o.x, o.y]),
  'different seed => different spawns');
// Stepping after an outcome is a no-op.
const done = m.createSimulation({modules: ['timer'], timer_seconds: 1}, 5);
for (let i = 0; i < 70; i++) done.step({});
assert.strictEqual(done.state.outcome, 'won', 'survive timer wins');
const tickAtEnd = done.state.tick;
done.step({right: true});
assert.strictEqual(done.state.tick, tickAtEnd);
console.log(JSON.stringify({ok: true}));
""")

    def test_collect_and_snake_sims(self):
        self.assert_node_ok(r"""
const assert = require('assert');
const m = require('./web/mechanics-engine.js');

// Collect: teleport onto orbs, score and win at target.
let sim = m.createSimulation(
  {modules: ['collect', 'combo'], collect_target: 3}, 42);
for (let i = 0; i < 3; i++) {
  const orb = sim.state.orbs[0];
  assert.ok(orb, 'orb spawned');
  sim.state.player.x = orb.x;
  sim.state.player.y = orb.y;
  sim.step({});
  assert.strictEqual(sim.state.collected, i + 1);
}
assert.strictEqual(sim.state.outcome, 'won');
assert.ok(sim.state.score >= 3);

// Snake growth: trail length grows on collect.
sim = m.createSimulation(
  {modules: ['snake_growth', 'collect'], collect_target: 10}, 9);
sim.step({right: true});
const before = sim.state.player.trail.length;
assert.ok(before >= 4, 'initial trail ' + before);
const orb = sim.state.orbs[0];
sim.state.player.x = orb.x;
sim.state.player.y = orb.y;
sim.step({right: true});
assert.strictEqual(sim.state.collected, 1);
assert.ok(sim.state.player.snakeLength > before,
  'snakeLength grew: ' + before + ' -> ' + sim.state.player.snakeLength);
assert.ok(sim.state.player.trail.length > before, 'trail grew');
for (let i = 0; i < 30; i++) sim.step({right: true});
assert.ok(sim.state.player.trail.length >= sim.state.player.snakeLength - 1);
console.log(JSON.stringify({ok: true}));
""")

    def test_boss_shoot_and_keys_door_sims(self):
        self.assert_node_ok(r"""
const assert = require('assert');
const m = require('./web/mechanics-engine.js');

// Shoot the boss down.
let sim = m.createSimulation(
  {modules: ['boss', 'shoot'], boss_health: 3, lives: 9}, 7);
assert.ok(sim.state.boss);
assert.strictEqual(sim.state.boss.hp, 3);
assert.strictEqual(sim.state.boss.maxHp, 3);
sim.state.player.x = sim.state.boss.x - 130;
sim.state.player.y = sim.state.boss.y;
sim.state.player.faceX = 1;
sim.state.player.faceY = 0;
let sawBullet = false;
for (let i = 0; i < 300 && !sim.state.outcome; i++) {
  sim.step({shoot: true});
  if (sim.state.bullets.length) sawBullet = true;
}
assert.ok(sawBullet, 'bullets fired');
assert.strictEqual(sim.state.boss.hp, 0);
assert.strictEqual(sim.state.outcome, 'won');

// Keys/doors: door is locked without the key, opens with it.
sim = m.createSimulation({modules: ['keys_doors']}, 11);
assert.ok(sim.state.key && sim.state.door);
sim.state.player.x = sim.state.door.x;
sim.state.player.y = sim.state.door.y;
sim.step({});
assert.strictEqual(sim.state.door.open, false, 'locked without key');
assert.strictEqual(sim.state.outcome, null);
sim.state.player.x = sim.state.key.x;
sim.state.player.y = sim.state.key.y;
sim.step({});
assert.strictEqual(sim.state.player.hasKey, true);
sim.state.player.x = sim.state.door.x;
sim.state.player.y = sim.state.door.y;
sim.step({});
assert.strictEqual(sim.state.door.open, true);
assert.strictEqual(sim.state.outcome, 'won');
console.log(JSON.stringify({ok: true}));
""")

    def test_race_timer_lives_powerup_sims(self):
        self.assert_node_ok(r"""
const assert = require('assert');
const m = require('./web/mechanics-engine.js');

// Race: gates in order complete a lap and win at laps target.
let sim = m.createSimulation({modules: ['race'], laps: 1}, 3);
assert.strictEqual(sim.state.checkpoints.length, 4);
for (let g = 0; g < 4; g++) {
  const gate = sim.state.checkpoints[sim.state.nextCheckpoint];
  sim.state.player.x = gate.x;
  sim.state.player.y = gate.y;
  sim.step({});
}
assert.strictEqual(sim.state.lap, 1);
assert.strictEqual(sim.state.outcome, 'won');
assert.ok(sim.state.bots.every(b => typeof b.score === 'number'));

// Timer expiry with open objectives loses.
sim = m.createSimulation(
  {modules: ['collect', 'timer'], collect_target: 50, timer_seconds: 1}, 3);
for (let i = 0; i < 70 && !sim.state.outcome; i++) sim.step({});
assert.strictEqual(sim.state.outcome, 'lost');
assert.strictEqual(sim.state.timeRemaining, 0);

// Lives: enemy contact costs a life, invulnerability prevents chaining.
sim = m.createSimulation(
  {modules: ['avoid', 'lives'], enemy_count: 1, lives: 3}, 3);
assert.strictEqual(sim.state.enemies.length, 1);
const en = sim.state.enemies[0];
sim.state.player.x = en.x;
sim.state.player.y = en.y;
sim.step({});
assert.strictEqual(sim.state.lives, 2);
assert.ok(sim.state.player.invulnTicks > 0);
sim.state.player.x = en.x;
sim.state.player.y = en.y;
sim.step({});
assert.strictEqual(sim.state.lives, 2, 'invulnerable, no chain hit');

// Powerup pickup grants speed, then shield on the next spawn cycle.
sim = m.createSimulation({modules: ['powerup']}, 3);
assert.ok(sim.state.powerup);
assert.strictEqual(sim.state.powerup.type, 'speed');
sim.state.player.x = sim.state.powerup.x;
sim.state.player.y = sim.state.powerup.y;
sim.step({});
assert.ok(sim.state.player.speedTicks > 0);

// Jump: gravity pulls the player back to a platform.
sim = m.createSimulation({modules: ['jump'], gravity: 0.5}, 3);
for (let i = 0; i < 5; i++) sim.step({});
assert.strictEqual(sim.state.player.grounded, true);
const groundY = sim.state.player.y;
sim.step({up: true});
let rose = false;
for (let i = 0; i < 90; i++) {
  sim.step({});
  if (sim.state.player.y < groundY - 30) rose = true;
}
assert.ok(rose, 'jumped up');
assert.strictEqual(sim.state.player.grounded, true, 'landed again');
console.log(JSON.stringify({ok: true}));
""")

    def test_create_game_stub_canvas(self):
        self.assert_node_ok(r"""
const assert = require('assert');

// Minimal browser stubs installed before createGame runs.
const listeners = {keydown: [], keyup: []};
const removed = [];
let rafQueue = [];
let rafSeq = 0;
const cancelled = [];
global.window = {
  addEventListener: (type, fn) => { (listeners[type] ||= []).push(fn); },
  removeEventListener: (type, fn) => {
    removed.push(type);
    listeners[type] = (listeners[type] || []).filter(f => f !== fn);
  },
};
const body = {tagName: 'BODY'};
global.document = {body: body, activeElement: body};
global.requestAnimationFrame = (cb) => { rafQueue.push(cb); return ++rafSeq; };
global.cancelAnimationFrame = (id) => { cancelled.push(id); };

const m = require('./web/mechanics-engine.js');
assert.strictEqual(global.window.ReviveMechanics, m,
  'global ReviveMechanics exposed');

function fakeCanvas() {
  const texts = [];
  const ctx = new Proxy({texts: texts}, {
    get: (t, k) => {
      if (k in t) return t[k];
      if (k === 'fillText') return (txt) => texts.push(String(txt));
      return () => {};
    },
    set: (t, k, v) => { t[k] = v; return true; },
  });
  const canvasListeners = {};
  return {
    width: 0, height: 0, style: {}, texts: texts,
    getContext: () => ctx,
    getAttribute: () => null,
    setAttribute: () => {},
    addEventListener: (type, fn) => { canvasListeners[type] = fn; },
    removeEventListener: (type) => { delete canvasListeners[type]; },
    focus: () => { global.document.activeElement = this; },
    _listeners: canvasListeners,
  };
}
function pump(frames, startTs) {
  let ts = startTs;
  for (let i = 0; i < frames; i++) {
    const queue = rafQueue;
    rafQueue = [];
    ts += 16.7;
    for (const cb of queue) cb(ts);
  }
  return ts;
}

const canvas = fakeCanvas();
let stateCalls = 0;
const outcomes = [];
const game = m.createGame(canvas,
  {modules: ['collect', 'avoid', 'combo'], collect_target: 5,
   palette: ['#123456', '#abcdef'], title: 'Test <b>Game</b>'},
  {onState: () => { stateCalls += 1; },
   onOutcome: (o) => outcomes.push(o)});
for (const fn of ['start', 'destroy', 'restart', 'getState',
    'applyRemotePlayers', 'setConfig']) {
  assert.strictEqual(typeof game[fn], 'function', fn);
}
let s = game.getState();
assert.deepStrictEqual(s.modules, ['collect', 'avoid', 'combo']);
assert.strictEqual(s.config.palette[0], '#123456', 'palette applied');
assert.strictEqual(s.running, false);
assert.ok(canvas.texts.some(t => t.includes('Test')),
  'title drawn as canvas text');

game.start();
assert.strictEqual(game.getState().running, true);
let ts = pump(30, 0);
s = game.getState();
assert.ok(s.tick > 10, 'sim advanced, tick=' + s.tick);
assert.ok(stateCalls >= 2, 'onState throttled calls: ' + stateCalls);

// Keyboard: form targets ignored, body game keys preventDefault.
const keydown = listeners.keydown[listeners.keydown.length - 1];
let prevented = 0;
const ev = (key, target) => ({
  key: key, target: target,
  preventDefault: () => { prevented += 1; },
});
const xBefore = game.getState().player.x;
keydown(ev('ArrowRight', {tagName: 'INPUT'}));
keydown(ev('ArrowRight', {tagName: 'DIV', isContentEditable: true}));
keydown(ev(' ', {tagName: 'BUTTON'}));
ts = pump(10, ts);
assert.strictEqual(prevented, 0, 'no preventDefault for form targets');
assert.strictEqual(game.getState().player.x, xBefore,
  'form-target keys do not move the player');
keydown(ev('ArrowRight', body));
assert.strictEqual(prevented, 1, 'body game key preventDefault while running');
ts = pump(20, ts);
assert.ok(game.getState().player.x > xBefore, 'arrow key moves player');
const keyup = listeners.keyup[listeners.keyup.length - 1];
keyup(ev('ArrowRight', body));

// Remote players sanitized and rendered by name.
game.applyRemotePlayers([
  {id: 'r1', name: '<script>x</script>', x: 200, y: 200, score: 4},
  {name: 'Far', x: 99999, y: -50},
  {name: 'Broken', x: 'nope', y: 10},
  'junk',
]);
s = game.getState();
assert.strictEqual(s.remotePlayers.length, 2);
assert.ok(s.remotePlayers[1].x <= 720 && s.remotePlayers[1].y >= 46);
assert.ok(canvas.texts.some(t => t.includes('script')),
  'remote name drawn via canvas text only');

// setConfig + restart reset the sim.
game.setConfig({modules: ['race'], laps: 1, palette: 'magenta'});
s = game.getState();
assert.deepStrictEqual(s.modules, ['race']);
assert.strictEqual(s.tick, 0);
assert.strictEqual(s.config.paletteName, 'magenta');
game.restart();
assert.strictEqual(game.getState().running, true);
ts = pump(5, ts);
assert.ok(game.getState().tick > 0);

// Destroy removes listeners, cancels RAF, stops stepping.
const tickBeforeDestroy = game.getState().tick;
game.destroy();
game.destroy(); // idempotent
assert.ok(removed.includes('keydown') && removed.includes('keyup'));
assert.ok(cancelled.length >= 1, 'RAF cancelled');
assert.strictEqual(game.getState().running, false);
pump(10, ts + 1000);
assert.strictEqual(game.getState().tick, tickBeforeDestroy);

// Outcome callback: survive-the-timer game.
const canvas2 = fakeCanvas();
const game2 = m.createGame(canvas2,
  {modules: ['timer'], timer_seconds: 1},
  {onOutcome: (o) => outcomes.push(o)});
game2.start();
pump(90, 0);
assert.deepStrictEqual(outcomes, ['won']);
assert.strictEqual(game2.getState().outcome, 'won');
assert.strictEqual(game2.getState().running, false);
game2.destroy();

delete global.window;
delete global.document;
delete global.requestAnimationFrame;
delete global.cancelAnimationFrame;
console.log(JSON.stringify({ok: true}));
""")

    def test_long_title_fits_overlay(self):
        self.assert_node_ok(r"""
const assert = require('assert');

let rafQueue = [];
global.window = {
  addEventListener: () => {},
  removeEventListener: () => {},
};
const body = {tagName: 'BODY'};
global.document = {body: body, activeElement: body};
global.requestAnimationFrame = (cb) => { rafQueue.push(cb); return rafQueue.length; };
global.cancelAnimationFrame = () => {};

const m = require('./web/mechanics-engine.js');

// Stub ctx whose measureText models bold text at 0.6 * fontSize per
// char; every fillText call is recorded with its font and position.
function fakeCanvas() {
  const calls = [];
  const ctx = {
    calls: calls,
    fillStyle: '', strokeStyle: '', lineWidth: 1, globalAlpha: 1,
    font: '', textAlign: '', textBaseline: '',
    fillRect: () => {}, strokeRect: () => {}, save: () => {},
    restore: () => {}, beginPath: () => {}, closePath: () => {},
    moveTo: () => {}, lineTo: () => {}, stroke: () => {}, fill: () => {},
    measureText: function (txt) {
      const size = parseFloat(/(\d+(?:\.\d+)?)px/.exec(this.font)[1]);
      return {width: String(txt).length * size * 0.6};
    },
    fillText: function (txt, x, y) {
      const size = parseFloat(/(\d+(?:\.\d+)?)px/.exec(this.font)[1]);
      calls.push({text: String(txt), x: x, y: y, size: size,
        align: this.textAlign,
        width: String(txt).length * size * 0.6});
    },
  };
  return {
    width: 0, height: 0, style: {}, ctx: ctx,
    getContext: () => ctx,
    getAttribute: () => null,
    setAttribute: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    focus: () => {},
  };
}

const LONG = 'Synthetic Fixture: Gem Vault Patrol (fictional demo game)';
// Panel is 460 wide centered on the 720 canvas: x in [130, 590].
// With padding the drawn title must stay inside [162, 558].
function assertTitleFits(canvas, what) {
  const drawn = canvas.ctx.calls.filter(c => c.text.startsWith('Synthetic'));
  assert.ok(drawn.length, what + ': title drawn');
  const t = drawn[drawn.length - 1];
  assert.strictEqual(t.align, 'center', what + ': centered');
  assert.ok(t.x - t.width / 2 >= 162,
    what + ': left edge ' + (t.x - t.width / 2) + ' inside panel padding');
  assert.ok(t.x + t.width / 2 <= 558,
    what + ': right edge ' + (t.x + t.width / 2) + ' inside panel padding');
  assert.ok(t.width <= 720 - 48, what + ': fits canvas width with padding');
  assert.ok(t.size < 36 || t.text.endsWith('…'),
    what + ': font shrunk and/or title truncated, got ' +
      t.size + 'px ' + JSON.stringify(t.text));
  return t;
}

const canvas = fakeCanvas();
const game = m.createGame(canvas,
  {modules: ['collect', 'patrol'], title: LONG});
const t = assertTitleFits(canvas, 'initial overlay');
assert.ok(t.text.endsWith('…'),
  'overlong title truncated with ellipsis: ' + JSON.stringify(t.text));

// Same guarantee after a setConfig redraw with another long title.
game.setConfig({modules: ['collect'],
  title: 'Synthetic Fixture: Gem Vault Patrol Returns Again And Again'});
assertTitleFits(canvas, 'setConfig overlay');
game.destroy();

// Short titles are untouched: full text at the full 36px.
const canvas2 = fakeCanvas();
const game2 = m.createGame(canvas2,
  {modules: ['collect'], title: 'Gem Vault'});
const short = canvas2.ctx.calls.filter(c => c.text === 'Gem Vault');
assert.ok(short.length, 'short title drawn verbatim');
assert.strictEqual(short[short.length - 1].size, 36,
  'short title keeps full font size');
game2.destroy();

delete global.window;
delete global.document;
delete global.requestAnimationFrame;
delete global.cancelAnimationFrame;
console.log(JSON.stringify({ok: true}));
""")


class TestMechanicsSource(unittest.TestCase):
    """Grep-ish structural checks; run even without node."""

    @classmethod
    def setUpClass(cls):
        cls.src = ENGINE_JS.read_text(encoding="utf-8")

    def test_all_modules_present(self):
        for name in EXPECTED_MODULES:
            self.assertIn("'%s'" % name, self.src, name)
        self.assertGreaterEqual(len(EXPECTED_MODULES), 12)

    def test_public_api_present(self):
        for needle in [
            "ReviveMechanics", "MODULES", "validateConfig",
            "createSimulation", "createGame", "applyRemotePlayers",
            "setConfig", "getState", "restart", "destroy", "start",
            "module.exports", "onState", "onOutcome",
            "enemy_count", "collect_target", "timer_seconds", "palette",
        ]:
            self.assertIn(needle, self.src, needle)

    def test_keyboard_guards_present(self):
        for needle in [
            "isFormTarget", "contentEditable", "preventDefault",
            "input", "textarea", "select", "button",
            "removeEventListener", "cancelAnimationFrame",
        ]:
            self.assertIn(needle, self.src, needle)

    def test_xss_safe_and_no_external_assets(self):
        for needle in [
            "innerHTML", "outerHTML", "document.write",
            "http://", "https://", "new Image", "fetch(",
        ]:
            self.assertNotIn(needle, self.src, needle)
        self.assertIn("fillText", self.src)


if __name__ == "__main__":
    unittest.main()
