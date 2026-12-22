'use strict';

/*
 * Revive phase 2 - composable mechanics engine. No external deps.
 *
 * Browser:  window.ReviveMechanics.createGame(canvas, config, callbacks)
 *           -> { start, destroy, restart, getState,
 *                applyRemotePlayers, setConfig }
 * Node:     const { MODULES, validateConfig, createSimulation,
 *                   createGame } = require('./web/mechanics-engine.js');
 *
 * config: {
 *   modules: ['collect','avoid','chase','shoot','jump','race',
 *             'snake_growth','timer','lives','combo','powerup',
 *             'patrol','hazards','keys_doors','boss'],
 *             // entries may also be server objects:
 *             // {id: 'collect', label: 'Collect', params: {...}}
 *             // validateConfig normalizes them to id strings and
 *             // preserves params in its `moduleParams` map.
 *   speed: 0.5..2, gravity: 0..1, enemy_count: 0..8,
 *   collect_target: 1..50, lives: 1..9, timer_seconds: 0..600,
 *   palette: ['#BCF015', ...] | 'lime'|'amber'|'cyan'|'magenta'|
 *            'mono'|'beamy', seed: int, laps: 1..5,
 *   boss_health: 1..100, title: string, mode: 'versus'|'coop'
 * }
 * camelCase aliases (enemyCount, collectTarget, timerSeconds,
 * bossHealth) and a nested `params` object are also accepted.
 *
 * Win objectives compose: every objective module present must be
 * completed (collect target, race laps, key+door, boss defeated).
 * With no objective module, surviving the timer wins. Losing all
 * lives, or the timer expiring with objectives open, loses.
 *
 * createSimulation(config, seed) is pure and deterministic: no DOM,
 * no Date, no Math.random. step({left,right,up,down,shoot}) advances
 * one fixed 1/60 tick and returns the live plain-data state.
 *
 * All rendering is canvas text/shapes; user strings (title, remote
 * player names) are only ever drawn with fillText, never as HTML.
 */
(function () {
  var W = 720;
  var H = 440;
  var HUD_H = 46;
  var TICK = 1 / 60;

  var MODULES = [
    'collect', 'avoid', 'chase', 'shoot', 'jump', 'race',
    'snake_growth', 'timer', 'lives', 'combo', 'powerup',
    'patrol', 'hazards', 'keys_doors', 'boss',
  ];

  // Palette arrays are accent-first: [primary, secondary, tertiary,
  // warm, danger]. The dark square background stays constant so any
  // user-supplied accent array reads on it.
  var PALETTES = {
    lime: ['#bcf015', '#22d3ee', '#ff4dd8', '#ffb020', '#ff4d6d'],
    amber: ['#ffb020', '#ff6b35', '#bcf015', '#22d3ee', '#ff4d6d'],
    cyan: ['#22d3ee', '#4d7cff', '#bcf015', '#ff4dd8', '#ff4d6d'],
    magenta: ['#ff4dd8', '#9d4dff', '#22d3ee', '#ffb020', '#ff4d6d'],
    mono: ['#e5e7eb', '#9ca3af', '#ffffff', '#6b7280', '#ff4d6d'],
    beamy: ['#bcf015', '#ffd23f', '#ff6b9d', '#4dc9ff', '#ff4d6d'],
    butter: ['#ffd23f', '#bcf015', '#ff6b9d', '#4dc9ff', '#ff4d6d'],
  };
  var BG = '#0b100b';
  var PANEL = '#141c14';
  var INK = '#f4f7f0';

  var DEFAULT_MODULES = ['collect', 'avoid', 'timer', 'lives'];
  var DEFAULTS = {
    speed: 1,
    gravity: 0.3,
    enemy_count: 3,
    collect_target: 10,
    lives: 3,
    timer_seconds: 0,
    seed: 1337,
    laps: 2,
    boss_health: 12,
  };

  // ---------- small pure helpers ----------

  function clampNum(v, min, max, fallback) {
    var n = Number(v);
    if (!isFinite(n)) return fallback;
    return n < min ? min : n > max ? max : n;
  }

  function clampInt(v, min, max, fallback) {
    return Math.round(clampNum(v, min, max, fallback));
  }

  function mulberry32(seed) {
    var a = (seed >>> 0) || 1;
    return function () {
      a |= 0;
      a = (a + 0x6D2B79F5) | 0;
      var t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  function normalizeHex(v) {
    if (typeof v !== 'string') return null;
    var s = v.trim().toLowerCase();
    var m = /^#([0-9a-f]{3}|[0-9a-f]{6})$/.exec(s);
    if (!m) return null;
    if (m[1].length === 3) {
      return '#' + m[1][0] + m[1][0] + m[1][1] + m[1][1] + m[1][2] + m[1][2];
    }
    return '#' + m[1];
  }

  function sanitizePalette(raw) {
    // Returns { colors: [5 hex], name: string|null }.
    var fallback = PALETTES.lime.slice();
    if (typeof raw === 'string') {
      var name = raw.trim().toLowerCase();
      if (PALETTES[name]) return { colors: PALETTES[name].slice(), name: name };
      var single = normalizeHex(raw);
      if (single) {
        var filled = [single];
        for (var i = 0; i < fallback.length && filled.length < 5; i++) {
          if (filled.indexOf(fallback[i]) === -1) filled.push(fallback[i]);
        }
        return { colors: filled, name: null };
      }
      return { colors: fallback, name: 'lime' };
    }
    if (Array.isArray(raw)) {
      var colors = [];
      for (var j = 0; j < raw.length && colors.length < 8; j++) {
        var item = raw[j];
        var hex = normalizeHex(item);
        if (!hex && typeof item === 'string' &&
            PALETTES[item.trim().toLowerCase()]) {
          hex = PALETTES[item.trim().toLowerCase()][0];
        }
        if (hex && colors.indexOf(hex) === -1) colors.push(hex);
      }
      if (colors.length) {
        for (var k = 0; k < fallback.length && colors.length < 5; k++) {
          if (colors.indexOf(fallback[k]) === -1) colors.push(fallback[k]);
        }
        return { colors: colors, name: null };
      }
    }
    return { colors: fallback, name: 'lime' };
  }

  function isPlainObject(v) {
    return !!v && typeof v === 'object' && !Array.isArray(v);
  }

  // Deep-copy JSON-safe param values with size/depth caps. Functions,
  // non-finite numbers and prototype-polluting keys are dropped, so
  // the result is always safe to clone/serialize with the config.
  function sanitizeParamValue(v, depth) {
    if (v === null || typeof v === 'boolean') return v;
    if (typeof v === 'number') return isFinite(v) ? v : undefined;
    if (typeof v === 'string') return safeText(v, 200);
    if (depth >= 4) return undefined;
    if (Array.isArray(v)) {
      var arr = [];
      for (var i = 0; i < v.length && arr.length < 32; i++) {
        var item = sanitizeParamValue(v[i], depth + 1);
        if (item !== undefined) arr.push(item);
      }
      return arr;
    }
    if (isPlainObject(v)) {
      var obj = {};
      var count = 0;
      for (var key in v) {
        if (!Object.prototype.hasOwnProperty.call(v, key)) continue;
        if (key === '__proto__' || key === 'constructor' ||
            key === 'prototype') continue;
        if (count >= 32) break;
        var val = sanitizeParamValue(v[key], depth + 1);
        if (val === undefined) continue;
        obj[safeText(key, 64)] = val;
        count += 1;
      }
      return obj;
    }
    return undefined;
  }

  function sanitizeModuleParams(raw) {
    if (!isPlainObject(raw)) return null;
    var out = sanitizeParamValue(raw, 0);
    return isPlainObject(out) && Object.keys(out).length ? out : null;
  }

  function normalizeModuleName(v) {
    if (typeof v !== 'string') return null;
    var name = v.trim().toLowerCase().replace(/-/g, '_');
    return MODULES.indexOf(name) !== -1 ? name : null;
  }

  // Accepts module id strings and server module objects
  // ({id, label, params}); mixed lists are fine. Returns the
  // normalized id list plus a moduleParams map preserving each
  // object's params (later duplicates merge into the first entry).
  function sanitizeModules(raw) {
    if (raw === undefined || raw === null) {
      return { modules: DEFAULT_MODULES.slice(), moduleParams: {} };
    }
    var list = null;
    if (Array.isArray(raw)) list = raw;
    else if (typeof raw === 'string') list = raw.split(/[,\s]+/);
    if (!list) {
      return { modules: DEFAULT_MODULES.slice(), moduleParams: {} };
    }
    var out = [];
    var moduleParams = {};
    for (var i = 0; i < list.length; i++) {
      var entry = list[i];
      var name = null;
      var params = null;
      if (typeof entry === 'string') {
        name = normalizeModuleName(entry);
      } else if (isPlainObject(entry)) {
        name = normalizeModuleName(
          entry.id !== undefined ? entry.id
            : entry.name !== undefined ? entry.name
            : entry.module);
        params = sanitizeModuleParams(entry.params);
      }
      if (!name) continue;
      if (out.indexOf(name) === -1) out.push(name);
      if (params) {
        var merged = moduleParams[name] || {};
        for (var pk in params) merged[pk] = params[pk];
        moduleParams[name] = merged;
      }
    }
    // An explicitly empty list stays empty (free-play / survival);
    // a list of only unknown names also filters down to empty.
    return { modules: out, moduleParams: moduleParams };
  }

  function pick(src, names) {
    for (var i = 0; i < names.length; i++) {
      if (src[names[i]] !== undefined) return src[names[i]];
    }
    return undefined;
  }

  function safeText(v, maxLen) {
    if (typeof v !== 'string') return '';
    return v.replace(/[\u0000-\u001f\u007f]/g, ' ').slice(0, maxLen || 48);
  }

  /*
   * Pure config validation. Never throws, never mutates its input.
   * Unknown modules are filtered, module objects ({id, label,
   * params}) normalize to id strings with params preserved in
   * `moduleParams`, numeric params are clamped to the documented
   * ranges, palette resolves to an array of hex colours.
   */
  function validateConfig(config) {
    try {
      var src = {};
      if (config && typeof config === 'object' && !Array.isArray(config)) {
        if (config.params && typeof config.params === 'object' &&
            !Array.isArray(config.params)) {
          var pk;
          for (pk in config.params) src[pk] = config.params[pk];
        }
        var k;
        for (k in config) {
          if (k !== 'params') src[k] = config[k];
        }
      }
      var sanitized = sanitizeModules(
        pick(src, ['modules', 'mechanics', 'mechanic_modules']));
      var modules = sanitized.modules;
      // Preserve per-module params. An already-validated config
      // carries them in `moduleParams` (its modules are plain id
      // strings by then), so carry those forward for active modules
      // and let explicit {id, params} entries override per key.
      var moduleParams = {};
      var priorParams = pick(src, ['moduleParams', 'module_params']);
      if (isPlainObject(priorParams)) {
        for (var priorId in priorParams) {
          var priorName = normalizeModuleName(priorId);
          if (!priorName || modules.indexOf(priorName) === -1) continue;
          var priorClean = sanitizeModuleParams(priorParams[priorId]);
          if (priorClean) moduleParams[priorName] = priorClean;
        }
      }
      for (var paramId in sanitized.moduleParams) {
        var mergedParams = moduleParams[paramId] || {};
        for (var paramKey in sanitized.moduleParams[paramId]) {
          mergedParams[paramKey] = sanitized.moduleParams[paramId][paramKey];
        }
        moduleParams[paramId] = mergedParams;
      }
      var pal = sanitizePalette(src.palette);
      // Idempotent: re-validating an already-validated config (palette
      // already an array) keeps its named palette.
      if (!pal.name && typeof src.paletteName === 'string' &&
          PALETTES[src.paletteName.toLowerCase()]) {
        pal.name = src.paletteName.toLowerCase();
      }

      var timerRaw = pick(src, ['timer_seconds', 'timerSeconds', 'timer']);
      var timer = timerRaw === undefined
        ? (modules.indexOf('timer') !== -1 ? 90 : 0)
        : clampInt(timerRaw, 0, 600, 0);

      var out = {
        modules: modules,
        moduleParams: moduleParams,
        speed: clampNum(src.speed, 0.5, 2, DEFAULTS.speed),
        gravity: clampNum(src.gravity, 0, 1, DEFAULTS.gravity),
        enemy_count: clampInt(
          pick(src, ['enemy_count', 'enemyCount', 'enemies']),
          0, 8, DEFAULTS.enemy_count),
        collect_target: clampInt(
          pick(src, ['collect_target', 'collectTarget', 'target']),
          1, 50, DEFAULTS.collect_target),
        lives: clampInt(src.lives, 1, 9, DEFAULTS.lives),
        timer_seconds: timer,
        palette: pal.colors,
        paletteName: pal.name,
        seed: clampInt(src.seed, 0, 999999999, DEFAULTS.seed),
        laps: clampInt(src.laps, 1, 5, DEFAULTS.laps),
        boss_health: clampInt(
          pick(src, ['boss_health', 'bossHealth']),
          1, 100, DEFAULTS.boss_health),
        title: safeText(src.title || src.name, 48),
        mode: src.mode === 'coop' ? 'coop' : 'versus',
      };
      // camelCase mirrors for either naming convention.
      out.enemyCount = out.enemy_count;
      out.collectTarget = out.collect_target;
      out.timerSeconds = out.timer_seconds;
      out.bossHealth = out.boss_health;
      return out;
    } catch (err) {
      var pal2 = sanitizePalette(null);
      return {
        modules: DEFAULT_MODULES.slice(),
        moduleParams: {},
        speed: DEFAULTS.speed,
        gravity: DEFAULTS.gravity,
        enemy_count: DEFAULTS.enemy_count,
        enemyCount: DEFAULTS.enemy_count,
        collect_target: DEFAULTS.collect_target,
        collectTarget: DEFAULTS.collect_target,
        lives: DEFAULTS.lives,
        timer_seconds: 90,
        timerSeconds: 90,
        palette: pal2.colors,
        paletteName: pal2.name,
        seed: DEFAULTS.seed,
        laps: DEFAULTS.laps,
        boss_health: DEFAULTS.boss_health,
        bossHealth: DEFAULTS.boss_health,
        title: '',
        mode: 'versus',
      };
    }
  }

  function clone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function has(cfg, name) {
    return cfg.modules.indexOf(name) !== -1;
  }

  function dist(ax, ay, bx, by) {
    var dx = ax - bx;
    var dy = ay - by;
    return Math.sqrt(dx * dx + dy * dy);
  }

  function sanitizeRemotePlayers(list, palette) {
    var out = [];
    if (!Array.isArray(list)) return out;
    for (var i = 0; i < list.length && out.length < 16; i++) {
      var p = list[i];
      if (!p || typeof p !== 'object') continue;
      var x = Number(p.x);
      var y = Number(p.y);
      if (!isFinite(x) || !isFinite(y)) continue;
      out.push({
        id: safeText(String(p.id == null ? i : p.id), 32),
        name: safeText(p.name || p.label || ('P' + (i + 1)), 24) || ('P' + (i + 1)),
        x: clampNum(x, 14, W - 14, W / 2),
        y: clampNum(y, HUD_H + 14, H - 14, H / 2),
        score: clampInt(p.score, 0, 99999, 0),
        color: normalizeHex(p.color) ||
          palette[(i + 1) % palette.length],
      });
    }
    return out;
  }

  // ---------- deterministic simulation ----------

  var PLATFORMS = [
    { x: 0, y: 404, w: 720, h: 36 },
    { x: 56, y: 330, w: 150, h: 14 },
    { x: 286, y: 286, w: 150, h: 14 },
    { x: 514, y: 330, w: 150, h: 14 },
    { x: 140, y: 212, w: 150, h: 14 },
    { x: 430, y: 212, w: 150, h: 14 },
    { x: 286, y: 138, w: 150, h: 14 },
  ];

  function createSimulation(config, seed) {
    var cfg = validateConfig(config);
    if (seed !== undefined) cfg.seed = clampInt(seed, 0, 999999999, cfg.seed);
    var rng = mulberry32(cfg.seed);

    var jumping = has(cfg, 'jump');
    var wantsOrbs = has(cfg, 'collect') || has(cfg, 'snake_growth');
    var enemyKinds = [];
    if (has(cfg, 'chase')) enemyKinds.push('chase');
    if (has(cfg, 'patrol')) enemyKinds.push('patrol');
    if (has(cfg, 'avoid')) enemyKinds.push('avoid');
    if (has(cfg, 'hazards')) enemyKinds.push('hazard');

    var state = {
      tick: 0,
      timeSeconds: 0,
      score: 0,
      collected: 0,
      kills: 0,
      lives: cfg.lives,
      combo: 0,
      comboMultiplier: 1,
      comboTimer: 0,
      timerSeconds: cfg.timer_seconds,
      timeRemaining: cfg.timer_seconds,
      modules: cfg.modules.slice(),
      config: clone(cfg),
      player: {
        x: 90,
        y: jumping ? 404 - 14 : 248,
        vx: 0, vy: 0, r: 14, size: 28,
        faceX: 1, faceY: 0,
        grounded: jumping,
        invulnTicks: 0,
        shield: false,
        shieldTicks: 0,
        speedTicks: 0,
        shootCooldown: 0,
        hasKey: false,
        trail: [],
        snakeLength: has(cfg, 'snake_growth') ? 4 : 0,
      },
      enemies: [],
      orbs: [],
      bullets: [],
      bots: [],
      remotePlayers: [],
      checkpoints: [],
      nextCheckpoint: 0,
      lap: 0,
      laps: cfg.laps,
      key: null,
      door: null,
      boss: null,
      powerup: null,
      platforms: jumping ? clone(PLATFORMS) : [],
      outcome: null,
      status: 'playing',
      playing: true,
      message: '',
      objective: '',
    };

    var timerTicksLeft = cfg.timer_seconds * 60;
    var powerupRespawnTicks = 0;
    var powerupCount = 0;
    var trailHistory = [];

    function randX(margin) {
      return margin + rng() * (W - margin * 2);
    }
    function randY() {
      return HUD_H + 36 + rng() * (H - HUD_H - 92);
    }
    function spawnPoint() {
      // In jump mode pickups sit just above a platform so they are
      // always reachable; otherwise anywhere in the play field.
      if (jumping) {
        var plat = PLATFORMS[1 + Math.floor(rng() * (PLATFORMS.length - 1))];
        return {
          x: plat.x + 20 + rng() * Math.max(1, plat.w - 40),
          y: plat.y - 22,
        };
      }
      return { x: randX(48), y: randY() };
    }

    function spawnOrb() {
      var p = spawnPoint();
      return { x: p.x, y: p.y, r: 10, pulse: rng() * Math.PI * 2 };
    }

    if (wantsOrbs) {
      for (var oi = 0; oi < 5; oi++) state.orbs.push(spawnOrb());
    }

    // Enemies: kinds cycle across the requested enemy modules, so a
    // chase+patrol+hazards config gets a mix of all three.
    if (enemyKinds.length) {
      var corners = [
        [W - 70, HUD_H + 60], [W - 70, H - 70], [70, HUD_H + 60],
        [W / 2, HUD_H + 56], [W / 2, H - 64], [70, H - 70],
        [W - 70, H / 2], [W / 2, H / 2],
      ];
      for (var ei = 0; ei < cfg.enemy_count; ei++) {
        var kind = enemyKinds[ei % enemyKinds.length];
        var c = corners[ei % corners.length];
        var ex = c[0] + (rng() - 0.5) * 36;
        var ey = jumping && kind !== 'hazard'
          ? 404 - 14
          : c[1] + (rng() - 0.5) * 30;
        if (kind === 'hazard') {
          ey = jumping ? 404 - 12 : c[1] + (rng() - 0.5) * 30;
        }
        var angle = rng() * Math.PI * 2;
        state.enemies.push({
          kind: kind,
          x: clampNum(ex, 24, W - 24, W - 70),
          y: clampNum(ey, HUD_H + 24, H - 24, H / 2),
          vx: Math.cos(angle) * 1.4,
          vy: Math.sin(angle) * 1.4,
          r: kind === 'hazard' ? 13 : 14,
          size: kind === 'hazard' ? 26 : 28,
          axis: rng() < 0.5 ? 'x' : 'y',
          dir: rng() < 0.5 ? -1 : 1,
          min: 0, max: 0,
          phase: rng() * Math.PI * 2,
        });
        var en = state.enemies[state.enemies.length - 1];
        if (en.axis === 'x') {
          en.min = Math.max(30, en.x - 130);
          en.max = Math.min(W - 30, en.x + 130);
        } else {
          en.min = Math.max(HUD_H + 30, en.y - 100);
          en.max = Math.min(H - 30, en.y + 100);
        }
        if (jumping && kind === 'patrol') {
          en.axis = 'x';
          en.min = Math.max(30, en.x - 130);
          en.max = Math.min(W - 30, en.x + 130);
        }
      }
    }

    if (has(cfg, 'race')) {
      state.checkpoints = [
        { x: 96, y: HUD_H + 64, r: 36 },
        { x: W - 96, y: HUD_H + 64, r: 36 },
        { x: W - 96, y: H - 64, r: 36 },
        { x: 96, y: H - 64, r: 36 },
      ];
    }

    if (has(cfg, 'keys_doors')) {
      var kp = spawnPoint();
      state.key = { x: Math.max(kp.x, W / 2), y: kp.y, r: 12, taken: false };
      state.door = {
        x: W - 44,
        y: jumping ? 404 - 34 : H / 2 + 20,
        w: 44, h: 68, open: false,
      };
    }

    if (has(cfg, 'boss')) {
      state.boss = {
        x: W - 110,
        y: jumping ? 404 - 38 : H / 2 + 20,
        vx: 0, vy: 0, r: 38, size: 76,
        hp: cfg.boss_health,
        maxHp: cfg.boss_health,
        phase: rng() * Math.PI * 2,
        hitTicks: 0,
      };
    }

    function spawnPowerup() {
      var p = spawnPoint();
      var type = powerupCount % 2 === 0 ? 'speed' : 'shield';
      powerupCount += 1;
      state.powerup = { x: p.x, y: p.y, r: 12, type: type, pulse: 0 };
    }
    if (has(cfg, 'powerup')) spawnPowerup();

    // Bots: simple collectors / racers that run alongside the player.
    var botNames = ['BOT A', 'BOT B', 'BOT C'];
    for (var bi = 0; bi < 3; bi++) {
      state.bots.push({
        name: botNames[bi],
        x: 90 + bi * 44,
        y: jumping ? 404 - 14 : 320 + bi * 30,
        vx: 0, vy: 0, r: 12, size: 24,
        score: 0,
        lap: 0,
        nextCheckpoint: 0,
        speedFactor: 0.72 + rng() * 0.34,
        targetX: randX(60),
        targetY: randY(),
        retargetTicks: 0,
        color: cfg.palette[(bi + 1) % cfg.palette.length],
      });
    }

    function objectiveText() {
      var parts = [];
      if (wantsOrbs) {
        parts.push('Collect ' + state.collected + '/' + cfg.collect_target);
      }
      if (has(cfg, 'race')) {
        parts.push('Lap ' + Math.min(state.lap + 1, cfg.laps) + '/' + cfg.laps +
          ' gate ' + (state.nextCheckpoint + 1) + '/4');
      }
      if (has(cfg, 'keys_doors')) {
        parts.push(state.player.hasKey ? 'Reach the door' : 'Find the key');
      }
      if (has(cfg, 'boss') && state.boss) {
        parts.push('Boss HP ' + Math.max(0, state.boss.hp) + '/' + state.boss.maxHp);
      }
      if (!parts.length) {
        parts.push(cfg.timer_seconds > 0 ? 'Survive the timer' : 'Free play');
      }
      return parts.join('  |  ');
    }
    state.objective = objectiveText();

    function objectivesDone() {
      var any = false;
      if (wantsOrbs) {
        any = true;
        if (state.collected < cfg.collect_target) return false;
      }
      if (has(cfg, 'race')) {
        any = true;
        if (state.lap < cfg.laps) return false;
      }
      if (has(cfg, 'keys_doors')) {
        any = true;
        if (!state.door || !state.door.open) return false;
      }
      if (has(cfg, 'boss')) {
        any = true;
        if (!state.boss || state.boss.hp > 0) return false;
      }
      return any;
    }

    function finish(outcome, message) {
      if (state.outcome) return;
      state.outcome = outcome;
      state.status = outcome;
      state.playing = false;
      state.message = message;
    }

    function checkWin() {
      if (!state.outcome && objectivesDone()) {
        finish('won', 'You win! Score ' + state.score);
      }
    }

    function bumpCombo() {
      if (!has(cfg, 'combo')) {
        state.combo = 0;
        state.comboMultiplier = 1;
        return 1;
      }
      state.combo += 1;
      state.comboTimer = 180;
      state.comboMultiplier = Math.min(5, 1 + Math.floor(state.combo / 3));
      return state.comboMultiplier;
    }

    function addScore(base) {
      var mult = bumpCombo();
      state.score += base * mult;
      return mult;
    }

    function hitPlayer(source) {
      var pl = state.player;
      if (state.outcome || pl.invulnTicks > 0) return false;
      if (pl.shield) {
        pl.shield = false;
        pl.shieldTicks = 0;
        pl.invulnTicks = 90;
        state.message = 'Shield blocked the hit!';
        return true;
      }
      state.lives -= 1;
      state.combo = 0;
      state.comboMultiplier = 1;
      state.comboTimer = 0;
      pl.invulnTicks = 90;
      // Knock back toward the start so one enemy cannot chain hits.
      pl.x = 90;
      pl.y = jumping ? 404 - 14 : 248;
      pl.vx = 0;
      pl.vy = 0;
      if (state.lives <= 0) {
        state.lives = 0;
        finish('lost', 'Game over');
      } else {
        state.message = (source || 'Hit!') + ' ' + state.lives +
          (state.lives === 1 ? ' life' : ' lives') + ' left';
      }
      return true;
    }

    function stepPlayer(input) {
      var pl = state.player;
      var ix = (input.right ? 1 : 0) - (input.left ? 1 : 0);
      var iy = (input.down ? 1 : 0) - (input.up ? 1 : 0);
      if (ix || iy) {
        var len = Math.sqrt(ix * ix + iy * iy);
        pl.faceX = ix / len;
        pl.faceY = iy / len;
      }
      var boost = pl.speedTicks > 0 ? 1.55 : 1;
      var move = 3.2 * cfg.speed * boost;

      if (jumping) {
        pl.vx = ix * move;
        if (input.up && pl.grounded) {
          pl.vy = -(10.5 + cfg.gravity * 3.5);
          pl.grounded = false;
        }
        pl.vy += 0.32 + cfg.gravity * 0.55;
        if (pl.vy > 14) pl.vy = 14;
        var prevBottom = pl.y + pl.r;
        pl.x = clampNum(pl.x + pl.vx, pl.r, W - pl.r, pl.x);
        pl.y += pl.vy;
        pl.grounded = false;
        if (pl.vy >= 0) {
          for (var i = 0; i < state.platforms.length; i++) {
            var plat = state.platforms[i];
            var bottom = pl.y + pl.r;
            if (pl.x + pl.r > plat.x && pl.x - pl.r < plat.x + plat.w &&
                prevBottom <= plat.y + 10 && bottom >= plat.y) {
              pl.y = plat.y - pl.r;
              pl.vy = 0;
              pl.grounded = true;
              break;
            }
          }
        }
        if (pl.y < HUD_H + pl.r) { pl.y = HUD_H + pl.r; pl.vy = Math.max(0, pl.vy); }
        if (pl.y > H - pl.r) { pl.y = H - pl.r; pl.vy = 0; pl.grounded = true; }
      } else {
        pl.vx = ix * move;
        pl.vy = iy * move;
        pl.x = clampNum(pl.x + pl.vx, pl.r, W - pl.r, pl.x);
        pl.y = clampNum(pl.y + pl.vy, HUD_H + pl.r, H - pl.r, pl.y);
      }

      if (pl.invulnTicks > 0) pl.invulnTicks -= 1;
      if (pl.speedTicks > 0) pl.speedTicks -= 1;
      if (pl.shieldTicks > 0) {
        pl.shieldTicks -= 1;
        if (pl.shieldTicks === 0) pl.shield = false;
      }
      if (pl.shootCooldown > 0) pl.shootCooldown -= 1;

      // Snake trail: keep a position history, sample segments from it.
      if (has(cfg, 'snake_growth')) {
        trailHistory.unshift({ x: pl.x, y: pl.y });
        if (trailHistory.length > 400) trailHistory.length = 400;
        refreshTrail();
      }
    }

    // Rebuild trail segments from history. Called after movement and
    // again after a collect, so growth is visible the same tick.
    function refreshTrail() {
      var pl = state.player;
      pl.snakeLength = 4 + state.collected * 2;
      pl.trail = [];
      for (var s = 0; s < pl.snakeLength; s++) {
        var idx = Math.min(trailHistory.length - 1, (s + 1) * 7);
        var pt = trailHistory[idx] || { x: pl.x, y: pl.y };
        pl.trail.push({ x: pt.x, y: pt.y });
      }
    }

    function stepShooting(input) {
      var pl = state.player;
      var canShoot = has(cfg, 'shoot') || has(cfg, 'boss');
      if (canShoot && input.shoot && pl.shootCooldown <= 0) {
        pl.shootCooldown = 12;
        state.bullets.push({
          x: pl.x + pl.faceX * 20,
          y: pl.y + pl.faceY * 20,
          vx: pl.faceX * 8.5,
          vy: pl.faceY * 8.5,
          r: 5,
          lifeTicks: 70,
        });
      }
      for (var i = state.bullets.length - 1; i >= 0; i--) {
        var b = state.bullets[i];
        b.x += b.vx;
        b.y += b.vy;
        b.lifeTicks -= 1;
        var dead = b.lifeTicks <= 0 || b.x < 0 || b.x > W ||
          b.y < HUD_H || b.y > H;
        if (!dead && state.boss && state.boss.hp > 0 &&
            Math.abs(b.x - state.boss.x) < state.boss.r + b.r &&
            Math.abs(b.y - state.boss.y) < state.boss.r + b.r) {
          state.boss.hp -= 1;
          state.boss.hitTicks = 8;
          addScore(2);
          state.message = state.boss.hp > 0
            ? 'Boss HP ' + state.boss.hp
            : 'Boss down!';
          dead = true;
          checkWin();
        }
        if (!dead) {
          for (var e = 0; e < state.enemies.length; e++) {
            var en = state.enemies[e];
            if (en.kind === 'hazard') continue;
            if (dist(b.x, b.y, en.x, en.y) < en.r + b.r + 2) {
              state.kills += 1;
              addScore(3);
              state.message = 'Enemy down! +' + (3 * state.comboMultiplier);
              // Respawn at a far corner so shoot stays playable.
              en.x = en.x < W / 2 ? W - 60 : 60;
              en.y = jumping ? 404 - 14 : HUD_H + 60 + rng() * (H - HUD_H - 120);
              dead = true;
              break;
            }
          }
        }
        if (dead) state.bullets.splice(i, 1);
      }
    }

    function stepEnemies() {
      var pl = state.player;
      for (var i = 0; i < state.enemies.length; i++) {
        var en = state.enemies[i];
        en.phase += 0.06;
        if (en.kind === 'chase') {
          var d = dist(en.x, en.y, pl.x, pl.y) || 1;
          var sp = 1.45 * cfg.speed;
          en.vx = ((pl.x - en.x) / d) * sp;
          en.vy = jumping ? 0 : ((pl.y - en.y) / d) * sp;
          en.x += en.vx;
          en.y += en.vy;
        } else if (en.kind === 'patrol') {
          var psp = 1.7 * cfg.speed * en.dir;
          if (en.axis === 'x') {
            en.x += psp;
            if (en.x < en.min) { en.x = en.min; en.dir = 1; }
            if (en.x > en.max) { en.x = en.max; en.dir = -1; }
          } else {
            en.y += psp;
            if (en.y < en.min) { en.y = en.min; en.dir = 1; }
            if (en.y > en.max) { en.y = en.max; en.dir = -1; }
          }
        } else if (en.kind === 'avoid') {
          en.x += en.vx * cfg.speed;
          en.y += (jumping ? 0 : en.vy * cfg.speed);
          if (en.x < 26 || en.x > W - 26) {
            en.vx *= -1;
            en.x = clampNum(en.x, 26, W - 26, en.x);
          }
          if (!jumping && (en.y < HUD_H + 26 || en.y > H - 26)) {
            en.vy *= -1;
            en.y = clampNum(en.y, HUD_H + 26, H - 26, en.y);
          }
          if (jumping) en.y = 404 - 14;
        }
        // hazard: static.
        en.x = clampNum(en.x, 20, W - 20, en.x);
        en.y = clampNum(en.y, HUD_H + 20, H - 20, en.y);
        if (dist(en.x, en.y, pl.x, pl.y) < en.r + pl.r - 3) {
          hitPlayer(en.kind === 'hazard' ? 'Hazard!' : 'Hit!');
          if (state.outcome) return;
        }
      }

      if (state.boss && state.boss.hp > 0) {
        var boss = state.boss;
        if (boss.hitTicks > 0) boss.hitTicks -= 1;
        boss.phase += 0.03;
        if (jumping) {
          boss.x += Math.sin(boss.phase) * 1.1 * cfg.speed;
          boss.x = clampNum(boss.x, W / 2, W - 52, boss.x);
          boss.y = 404 - 38;
        } else {
          var bd = dist(boss.x, boss.y, pl.x, pl.y) || 1;
          boss.vx = ((pl.x - boss.x) / bd) * 0.85 * cfg.speed;
          boss.vy = ((pl.y - boss.y) / bd) * 0.85 * cfg.speed;
          boss.x = clampNum(boss.x + boss.vx, 52, W - 52, boss.x);
          boss.y = clampNum(boss.y + boss.vy, HUD_H + 52, H - 52, boss.y);
        }
        if (Math.abs(pl.x - boss.x) < boss.r + pl.r - 6 &&
            Math.abs(pl.y - boss.y) < boss.r + pl.r - 6) {
          hitPlayer('Boss hit!');
        }
      }
    }

    function stepBots() {
      for (var i = 0; i < state.bots.length; i++) {
        var bot = state.bots[i];
        var tx = bot.targetX;
        var ty = bot.targetY;
        if (has(cfg, 'race') && state.checkpoints.length) {
          var gate = state.checkpoints[bot.nextCheckpoint];
          tx = gate.x; ty = gate.y;
        } else if (state.orbs.length) {
          var best = null;
          var bestD = Infinity;
          for (var o = 0; o < state.orbs.length; o++) {
            var d = dist(bot.x, bot.y, state.orbs[o].x, state.orbs[o].y);
            if (d < bestD) { bestD = d; best = state.orbs[o]; }
          }
          if (best) { tx = best.x; ty = best.y; }
        }
        var dd = dist(bot.x, bot.y, tx, ty) || 1;
        var sp = 2.1 * cfg.speed * bot.speedFactor;
        bot.vx = ((tx - bot.x) / dd) * sp;
        bot.vy = jumping ? 0 : ((ty - bot.y) / dd) * sp;
        bot.x = clampNum(bot.x + bot.vx, 16, W - 16, bot.x);
        bot.y = jumping
          ? 404 - 14
          : clampNum(bot.y + bot.vy, HUD_H + 16, H - 16, bot.y);
        if (bot.retargetTicks > 0) bot.retargetTicks -= 1;

        if (has(cfg, 'race') && state.checkpoints.length) {
          var g = state.checkpoints[bot.nextCheckpoint];
          if (dist(bot.x, bot.y, g.x, g.y) < g.r) {
            bot.nextCheckpoint = (bot.nextCheckpoint + 1) % state.checkpoints.length;
            bot.score += 1;
            if (bot.nextCheckpoint === 0) bot.lap += 1;
          }
        } else if (state.orbs.length && bot.retargetTicks <= 0) {
          for (var j = 0; j < state.orbs.length; j++) {
            if (dist(bot.x, bot.y, state.orbs[j].x, state.orbs[j].y) < 22) {
              bot.score += 1;
              bot.retargetTicks = 150;
              // Bot banks its own point; the orb respawns so the
              // player's target stays reachable.
              state.orbs[j] = spawnOrb();
              break;
            }
          }
        }
      }
    }

    function stepPickups() {
      var pl = state.player;
      for (var i = state.orbs.length - 1; i >= 0; i--) {
        var orb = state.orbs[i];
        orb.pulse += 0.08;
        if (dist(pl.x, pl.y, orb.x, orb.y) < pl.r + orb.r + 4) {
          state.orbs.splice(i, 1);
          state.collected += 1;
          if (has(cfg, 'snake_growth')) refreshTrail();
          var mult = addScore(1);
          state.message = mult > 1 ? '+' + mult + ' combo!' : '+1';
          if (state.collected < cfg.collect_target) {
            state.orbs.push(spawnOrb());
          }
          checkWin();
          if (state.outcome) return;
        }
      }

      if (state.powerup) {
        state.powerup.pulse += 0.08;
        if (dist(pl.x, pl.y, state.powerup.x, state.powerup.y) <
            pl.r + state.powerup.r + 4) {
          if (state.powerup.type === 'speed') {
            pl.speedTicks = 300;
            state.message = 'Speed boost!';
          } else {
            pl.shield = true;
            pl.shieldTicks = 900;
            state.message = 'Shield up!';
          }
          state.powerup = null;
          powerupRespawnTicks = 420;
        }
      } else if (has(cfg, 'powerup') && powerupRespawnTicks > 0) {
        powerupRespawnTicks -= 1;
        if (powerupRespawnTicks === 0) spawnPowerup();
      }

      if (state.key && !state.key.taken &&
          dist(pl.x, pl.y, state.key.x, state.key.y) < pl.r + state.key.r + 6) {
        state.key.taken = true;
        pl.hasKey = true;
        state.message = 'Key! Reach the door.';
      }
      if (state.door && !state.door.open &&
          Math.abs(pl.x - state.door.x) < state.door.w / 2 + pl.r &&
          Math.abs(pl.y - state.door.y) < state.door.h / 2 + pl.r) {
        if (pl.hasKey) {
          state.door.open = true;
          addScore(5);
          state.message = 'Door open!';
          checkWin();
        } else {
          state.message = 'Locked. Find the key.';
        }
      }

      if (has(cfg, 'race') && state.checkpoints.length) {
        var gate = state.checkpoints[state.nextCheckpoint];
        if (dist(pl.x, pl.y, gate.x, gate.y) < gate.r) {
          state.nextCheckpoint =
            (state.nextCheckpoint + 1) % state.checkpoints.length;
          addScore(2);
          if (state.nextCheckpoint === 0) {
            state.lap += 1;
            state.message = state.lap >= cfg.laps
              ? 'Finish!'
              : 'Lap ' + (state.lap + 1) + '!';
          } else {
            state.message = 'Gate ' + state.nextCheckpoint + '/4';
          }
          checkWin();
        }
      }
    }

    function step(input) {
      if (state.outcome) return state;
      var inp = input && typeof input === 'object' ? input : {};
      state.tick += 1;
      state.timeSeconds = state.tick * TICK;

      if (has(cfg, 'combo') && state.comboTimer > 0) {
        state.comboTimer -= 1;
        if (state.comboTimer === 0) {
          state.combo = 0;
          state.comboMultiplier = 1;
        }
      }

      stepPlayer(inp);
      stepShooting(inp);
      if (!state.outcome) stepPickups();
      if (!state.outcome) stepEnemies();
      if (!state.outcome) stepBots();

      if (!state.outcome && cfg.timer_seconds > 0) {
        timerTicksLeft -= 1;
        if (timerTicksLeft <= 0) {
          timerTicksLeft = 0;
          state.timeRemaining = 0;
          state.timerSeconds = 0;
          if (objectivesDone() || !hasObjectiveModule()) {
            finish('won', 'You survived! Score ' + state.score);
          } else {
            finish('lost', 'Time up!');
          }
        }
      }
      if (cfg.timer_seconds > 0 && !state.outcome) {
        state.timeRemaining = Math.ceil(timerTicksLeft / 60);
        state.timerSeconds = state.timeRemaining;
      }
      state.objective = objectiveText();
      return state;
    }

    function hasObjectiveModule() {
      return wantsOrbs || has(cfg, 'race') ||
        has(cfg, 'keys_doors') || has(cfg, 'boss');
    }

    return {
      state: state,
      config: cfg,
      step: step,
      getState: function () { return clone(state); },
      applyRemotePlayers: function (list) {
        state.remotePlayers = sanitizeRemotePlayers(list, cfg.palette);
        return state.remotePlayers;
      },
    };
  }

  // ---------- browser game ----------

  function isFormTarget(ev, canvas) {
    var target = ev && ev.target;
    if (!target || target === canvas) return false;
    if (target.isContentEditable || target.contentEditable === true ||
        target.contentEditable === 'true' ||
        target.contentEditable === 'plaintext-only') return true;
    var tag = String(target.tagName || target.nodeName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select' ||
        tag === 'button') return true;
    if (typeof target.closest === 'function') {
      try {
        var match = target.closest(
          'input, textarea, select, button, [contenteditable]');
        if (match) {
          var matchTag = String(match.tagName || match.nodeName || '')
            .toLowerCase();
          if (matchTag === 'input' || matchTag === 'textarea' ||
              matchTag === 'select' || matchTag === 'button' ||
              match.isContentEditable) return true;
          var editable = typeof match.getAttribute === 'function'
            ? match.getAttribute('contenteditable')
            : match.contentEditable;
          if (editable !== 'false') return true;
        }
      } catch (err) { /* closest is best-effort */ }
    }
    return false;
  }

  function createGame(canvas, config, callbacks) {
    if (!canvas || typeof canvas.getContext !== 'function') {
      throw new Error('ReviveMechanics.createGame: a canvas is required');
    }
    var ctx = canvas.getContext('2d');
    var cb = callbacks && typeof callbacks === 'object' ? callbacks : {};
    var onState = typeof cb.onState === 'function' ? cb.onState : null;
    var onOutcome = typeof cb.onOutcome === 'function' ? cb.onOutcome : null;

    var cfg = validateConfig(config);
    var sim = createSimulation(cfg);
    var running = false;
    var destroyed = false;
    var outcomeSent = false;
    var keys = { left: false, right: false, up: false, down: false, shoot: false };
    var rafId = null;
    var lastTs = null;
    var accumulator = 0;
    var frameCount = 0;

    canvas.width = W;
    canvas.height = H;
    if (canvas.style) {
      canvas.style.width = '100%';
      canvas.style.maxWidth = W + 'px';
      canvas.style.height = 'auto';
      canvas.style.display = 'block';
      canvas.style.background = BG;
      canvas.style.touchAction = 'none';
    }
    if (typeof canvas.setAttribute === 'function' &&
        typeof canvas.getAttribute === 'function' &&
        !canvas.getAttribute('tabindex')) {
      canvas.setAttribute('tabindex', '0');
    }

    function win() {
      return typeof window !== 'undefined' ? window : null;
    }
    function doc() {
      return typeof document !== 'undefined' ? document : null;
    }
    function raf(cbFn) {
      if (typeof requestAnimationFrame === 'function') {
        return requestAnimationFrame(cbFn);
      }
      return setTimeout(function () { cbFn(Date.now()); }, 16);
    }
    function cancelRaf(id) {
      if (typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(id);
      } else {
        clearTimeout(id);
      }
    }

    function snapshot() {
      var s = sim.getState();
      s.running = running;
      s.destroyed = destroyed;
      return s;
    }

    function emitState(force) {
      if (!onState) return;
      if (!force && frameCount % 6 !== 0) return;
      try { onState(snapshot()); } catch (err) { /* callback is host code */ }
    }

    function emitOutcomeIfNeeded() {
      var outcome = sim.state.outcome;
      if (outcome && !outcomeSent) {
        outcomeSent = true;
        running = false;
        if (onOutcome) {
          try { onOutcome(outcome, snapshot()); } catch (err) { /* host */ }
        }
        emitState(true);
      }
    }

    // ----- drawing (square Beamy aesthetic, canvas text only) -----

    function square(x, y, size, fill, stroke) {
      var half = size / 2;
      if (fill) {
        ctx.fillStyle = fill;
        ctx.fillRect(x - half, y - half, size, size);
      }
      if (stroke) {
        ctx.strokeStyle = stroke;
        ctx.lineWidth = 3;
        ctx.strokeRect(x - half, y - half, size, size);
      }
    }

    function diamond(x, y, size, fill, stroke) {
      var half = size / 2;
      ctx.beginPath();
      ctx.moveTo(x, y - half);
      ctx.lineTo(x + half, y);
      ctx.lineTo(x, y + half);
      ctx.lineTo(x - half, y);
      ctx.closePath();
      if (fill) { ctx.fillStyle = fill; ctx.fill(); }
      if (stroke) {
        ctx.strokeStyle = stroke;
        ctx.lineWidth = 3;
        ctx.stroke();
      }
    }

    function label(text, x, y, color, size, align) {
      ctx.fillStyle = color;
      ctx.font = 'bold ' + (size || 13) + 'px system-ui, sans-serif';
      ctx.textAlign = align || 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(String(text), x, y);
    }

    function textWidth(text, size) {
      ctx.font = 'bold ' + size + 'px system-ui, sans-serif';
      if (typeof ctx.measureText === 'function') {
        var measured = ctx.measureText(String(text));
        if (measured && isFinite(measured.width)) return measured.width;
      }
      // Fallback for stubs without measureText: rough bold advance.
      return String(text).length * size * 0.62;
    }

    // Draw text guaranteed to fit maxWidth: shrink the font toward
    // minSize first, then truncate with an ellipsis if it still
    // overflows (long game titles in the overlay panel).
    function fittedLabel(text, x, y, color, size, align, maxWidth, minSize) {
      var s = String(text);
      var sz = size || 13;
      var floor = minSize || Math.max(10, Math.floor(sz / 2));
      if (maxWidth > 0) {
        while (sz > floor && textWidth(s, sz) > maxWidth) {
          sz = Math.max(floor, sz - 2);
        }
        if (textWidth(s, sz) > maxWidth) {
          while (s.length > 1 && textWidth(s + '…', sz) > maxWidth) {
            s = s.slice(0, -1);
          }
          s = s.replace(/\s+$/, '') + '…';
          if (textWidth(s, sz) > maxWidth) s = '…';
        }
      }
      label(s, x, y, color, sz, align);
    }

    function draw() {
      if (!ctx) return;
      var st = sim.state;
      var pal = cfg.palette;
      var primary = pal[0];
      var secondary = pal[1 % pal.length];
      var tertiary = pal[2 % pal.length];
      var warm = pal[3 % pal.length];
      var danger = pal[4 % pal.length];
      var pl = st.player;

      ctx.fillStyle = BG;
      ctx.fillRect(0, 0, W, H);

      // Square grid.
      ctx.save();
      ctx.globalAlpha = 0.08;
      ctx.strokeStyle = primary;
      ctx.lineWidth = 1;
      ctx.beginPath();
      for (var gx = 40; gx < W; gx += 40) {
        ctx.moveTo(gx, HUD_H);
        ctx.lineTo(gx, H);
      }
      for (var gy = HUD_H + 40; gy < H; gy += 40) {
        ctx.moveTo(0, gy);
        ctx.lineTo(W, gy);
      }
      ctx.stroke();
      ctx.restore();
      ctx.strokeStyle = primary;
      ctx.lineWidth = 3;
      ctx.strokeRect(2, HUD_H + 2, W - 4, H - HUD_H - 4);

      // Platforms.
      for (var pi = 0; pi < st.platforms.length; pi++) {
        var plat = st.platforms[pi];
        ctx.fillStyle = PANEL;
        ctx.fillRect(plat.x, plat.y, plat.w, plat.h);
        ctx.fillStyle = primary;
        ctx.fillRect(plat.x, plat.y, plat.w, 5);
      }

      // Race gates.
      for (var ci = 0; ci < st.checkpoints.length; ci++) {
        var gate = st.checkpoints[ci];
        var isNext = ci === st.nextCheckpoint && !st.outcome;
        square(gate.x, gate.y, isNext ? 52 : 40, null,
          isNext ? primary : 'rgba(255,255,255,0.35)');
        label(String(ci + 1), gate.x, gate.y,
          isNext ? primary : 'rgba(255,255,255,0.6)', 16);
      }

      // Door + key.
      if (st.door) {
        ctx.fillStyle = st.door.open ? primary : PANEL;
        ctx.fillRect(st.door.x - st.door.w / 2, st.door.y - st.door.h / 2,
          st.door.w, st.door.h);
        ctx.strokeStyle = warm;
        ctx.lineWidth = 3;
        ctx.strokeRect(st.door.x - st.door.w / 2, st.door.y - st.door.h / 2,
          st.door.w, st.door.h);
        label(st.door.open ? 'OPEN' : 'EXIT', st.door.x, st.door.y,
          st.door.open ? BG : warm, 11);
      }
      if (st.key && !st.key.taken) {
        diamond(st.key.x, st.key.y, 26, warm, INK);
        label('KEY', st.key.x, st.key.y + 24, warm, 10);
      }

      // Orbs + powerup.
      for (var oi = 0; oi < st.orbs.length; oi++) {
        var orb = st.orbs[oi];
        var pulse = 20 + Math.sin(orb.pulse) * 4;
        diamond(orb.x, orb.y, pulse, primary, INK);
      }
      if (st.powerup) {
        var pw = 26 + Math.sin(st.powerup.pulse) * 4;
        square(st.powerup.x, st.powerup.y, pw, tertiary, INK);
        label(st.powerup.type === 'speed' ? 'SPD' : 'SHD',
          st.powerup.x, st.powerup.y, BG, 10);
      }

      // Snake trail.
      for (var ti = pl.trail.length - 1; ti >= 0; ti--) {
        var seg = pl.trail[ti];
        ctx.save();
        ctx.globalAlpha = Math.max(0.3, 1 - ti * 0.05);
        square(seg.x, seg.y, 22, primary, null);
        ctx.restore();
      }

      // Bots + remote players.
      for (var bi = 0; bi < st.bots.length; bi++) {
        var bot = st.bots[bi];
        square(bot.x, bot.y, bot.size, bot.color, BG);
        label(bot.name, bot.x, bot.y - 22, bot.color, 10);
      }
      for (var ri = 0; ri < st.remotePlayers.length; ri++) {
        var rp = st.remotePlayers[ri];
        square(rp.x, rp.y, 26, rp.color, INK);
        label(rp.name, rp.x, rp.y - 24, rp.color, 11);
      }

      // Enemies / hazards.
      for (var ei = 0; ei < st.enemies.length; ei++) {
        var en = st.enemies[ei];
        if (en.kind === 'hazard') {
          diamond(en.x, en.y, 30, danger, INK);
          label('!', en.x, en.y, INK, 15);
        } else {
          square(en.x, en.y, en.size, danger, BG);
          square(en.x - 6, en.y - 3, 5, BG, null);
          square(en.x + 6, en.y - 3, 5, BG, null);
        }
      }

      // Boss.
      if (st.boss && st.boss.hp > 0) {
        var boss = st.boss;
        square(boss.x, boss.y, boss.size,
          boss.hitTicks > 0 ? INK : danger, warm);
        square(boss.x - 16, boss.y - 10, 10, BG, null);
        square(boss.x + 16, boss.y - 10, 10, BG, null);
        ctx.fillStyle = BG;
        ctx.fillRect(boss.x - 22, boss.y + 16, 44, 8);
        label('BOSS', boss.x, boss.y - boss.r - 14, danger, 12);
      }

      // Bullets.
      for (var bu = 0; bu < st.bullets.length; bu++) {
        square(st.bullets[bu].x, st.bullets[bu].y, 9, warm, null);
      }

      // Player (blink while invulnerable).
      var blinking = pl.invulnTicks > 0 && running &&
        Math.floor(st.tick / 6) % 2 === 0;
      if (!blinking) {
        if (pl.shield) square(pl.x, pl.y, 42, null, tertiary);
        square(pl.x, pl.y, pl.size, INK, primary);
        square(pl.x + pl.faceX * 7, pl.y + pl.faceY * 7, 7, BG, null);
        if (pl.hasKey) diamond(pl.x + 18, pl.y - 18, 14, warm, INK);
      }

      drawHud(st, pal);

      if (!running || st.outcome) {
        ctx.fillStyle = 'rgba(0,0,0,0.66)';
        ctx.fillRect(0, HUD_H, W, H - HUD_H);
        var panelW = 460;
        var panelH = 168;
        var panelX = (W - panelW) / 2;
        var panelY = HUD_H + (H - HUD_H - panelH) / 2;
        ctx.fillStyle = PANEL;
        ctx.fillRect(panelX, panelY, panelW, panelH);
        ctx.strokeStyle = primary;
        ctx.lineWidth = 4;
        ctx.strokeRect(panelX, panelY, panelW, panelH);
        // Title (and the other overlay lines) must fit inside the
        // panel with padding, never clip at the canvas edges: a
        // 48-char title at 36px is far wider than the 460px panel.
        var overlayMaxW = Math.min(panelW - 64, W - 48);
        var title = st.outcome === 'won' ? 'YOU WIN!'
          : st.outcome === 'lost' ? 'GAME OVER'
          : (cfg.title || 'REVIVE');
        fittedLabel(title, W / 2, panelY + 44, primary, 36,
          'center', overlayMaxW, 18);
        var sub = st.outcome
          ? 'Final score ' + st.score + ' - press Space or Restart'
          : st.objective;
        fittedLabel(sub, W / 2, panelY + 88, INK, 15,
          'center', overlayMaxW, 11);
        var help = 'WASD / arrows move' +
          ((has(cfg, 'shoot') || has(cfg, 'boss')) ? ' - Space shoots' : '') +
          (has(cfg, 'jump') ? ' - W / Up jumps' : '') +
          (st.outcome ? '' : ' - Space starts');
        fittedLabel(help, W / 2, panelY + 122, secondary, 13,
          'center', overlayMaxW, 10);
        if (st.message && st.outcome) {
          fittedLabel(st.message, W / 2, panelY + 146, warm, 13,
            'center', overlayMaxW, 10);
        }
      }
    }

    function drawHud(st, pal) {
      var primary = pal[0];
      var secondary = pal[1 % pal.length];
      var warm = pal[3 % pal.length];
      var danger = pal[4 % pal.length];
      ctx.fillStyle = PANEL;
      ctx.fillRect(0, 0, W, HUD_H);
      ctx.fillStyle = primary;
      ctx.fillRect(0, HUD_H - 3, W, 3);

      label('SCORE ' + st.score, 14, 16, primary, 15, 'left');
      label(st.objective, 14, 35, 'rgba(255,255,255,0.75)', 11, 'left');

      var right = [];
      if (cfg.timer_seconds > 0) right.push('TIME ' + st.timeRemaining);
      if (has(cfg, 'combo')) right.push('COMBO x' + st.comboMultiplier);
      if (st.boss && has(cfg, 'boss')) {
        right.push('BOSS ' + Math.max(0, st.boss.hp) + '/' + st.boss.maxHp);
      }
      if (right.length) {
        label(right.join('   '), W - 14, 16, secondary, 14, 'right');
      }

      // Lives as squares.
      for (var i = 0; i < cfg.lives; i++) {
        square(W - 22 - i * 20, 34, 13,
          i < st.lives ? danger : 'rgba(255,255,255,0.16)', null);
      }
      label('LIVES ' + st.lives, W - 22 - cfg.lives * 20 - 8, 34,
        INK, 11, 'right');

      // Boss health bar.
      if (st.boss && has(cfg, 'boss')) {
        var barW = 220;
        var barX = (W - barW) / 2;
        ctx.fillStyle = 'rgba(255,255,255,0.15)';
        ctx.fillRect(barX, 8, barW, 12);
        var frac = Math.max(0, st.boss.hp) / st.boss.maxHp;
        ctx.fillStyle = danger;
        ctx.fillRect(barX, 8, barW * frac, 12);
        ctx.strokeStyle = warm;
        ctx.lineWidth = 2;
        ctx.strokeRect(barX, 8, barW, 12);
      }

      if (st.message && running && !st.outcome) {
        label(st.message, W / 2, HUD_H + 18, warm, 14);
      }
    }

    // ----- loop -----

    function frame(ts) {
      if (destroyed) return;
      rafId = raf(frame);
      frameCount += 1;
      if (lastTs === null || typeof ts !== 'number') lastTs = ts;
      var dt = Math.min(Math.max((ts - lastTs) / 1000, 0), 0.05);
      lastTs = ts;
      if (running && !sim.state.outcome) {
        accumulator += dt;
        var guard = 0;
        while (accumulator >= TICK && guard < 5) {
          sim.step(keys);
          accumulator -= TICK;
          guard += 1;
          if (sim.state.outcome) break;
        }
        if (guard >= 5) accumulator = 0;
        emitOutcomeIfNeeded();
        emitState(false);
      }
      draw();
    }

    function ensureLoop() {
      if (rafId === null && !destroyed) {
        lastTs = null;
        rafId = raf(frame);
      }
    }

    function resetSim() {
      var remotes = sim.state.remotePlayers;
      sim = createSimulation(cfg);
      sim.state.remotePlayers = remotes;
      outcomeSent = false;
      accumulator = 0;
      keys = { left: false, right: false, up: false, down: false, shoot: false };
    }

    // ----- keyboard -----

    var KEYMAP = {
      arrowup: 'up', w: 'up',
      arrowdown: 'down', s: 'down',
      arrowleft: 'left', a: 'left',
      arrowright: 'right', d: 'right',
    };

    function isFocused() {
      var d = doc();
      return !!d && d.activeElement === canvas;
    }

    function isBodyOrCanvas(target) {
      if (target === canvas) return true;
      var d = doc();
      if (d && target === d.body) return true;
      var tag = String((target && (target.tagName || target.nodeName)) || '')
        .toLowerCase();
      return tag === 'body';
    }

    function onKeyDown(ev) {
      if (destroyed || !ev || !ev.key || isFormTarget(ev, canvas)) return;
      var key = String(ev.key).toLowerCase();
      var dir = KEYMAP[key];
      var isSpace = key === ' ' || key === 'spacebar';
      if (!dir && !isSpace) return;
      var focused = isFocused();
      if (!running && !focused) return;
      if (typeof ev.preventDefault === 'function' &&
          (focused || (running && isBodyOrCanvas(ev.target)))) {
        ev.preventDefault();
      }
      if (isSpace) {
        if (!running) {
          if (sim.state.outcome) restart();
          else start();
        } else {
          keys.shoot = true;
        }
        return;
      }
      keys[dir] = true;
    }

    function onKeyUp(ev) {
      if (!ev || !ev.key) return;
      var key = String(ev.key).toLowerCase();
      var dir = KEYMAP[key];
      if (dir) keys[dir] = false;
      if (key === ' ' || key === 'spacebar') keys.shoot = false;
    }

    function onPointerDown() {
      if (typeof canvas.focus === 'function') canvas.focus();
    }

    var keyTarget = win();
    if (keyTarget && typeof keyTarget.addEventListener === 'function') {
      keyTarget.addEventListener('keydown', onKeyDown);
      keyTarget.addEventListener('keyup', onKeyUp);
    }
    if (typeof canvas.addEventListener === 'function') {
      canvas.addEventListener('pointerdown', onPointerDown);
    }

    // ----- public API -----

    function start() {
      if (destroyed) return snapshot();
      if (sim.state.outcome) resetSim();
      running = true;
      ensureLoop();
      draw();
      emitState(true);
      return snapshot();
    }

    function restart() {
      if (destroyed) return snapshot();
      resetSim();
      running = true;
      ensureLoop();
      draw();
      emitState(true);
      return snapshot();
    }

    function setConfig(next) {
      if (destroyed) return snapshot();
      var wasRunning = running;
      cfg = validateConfig(next);
      resetSim();
      running = wasRunning;
      ensureLoop();
      draw();
      emitState(true);
      return snapshot();
    }

    function applyRemotePlayers(players) {
      sim.applyRemotePlayers(players);
      draw();
      return snapshot();
    }

    function destroy() {
      if (destroyed) return;
      destroyed = true;
      running = false;
      keys = { left: false, right: false, up: false, down: false, shoot: false };
      if (rafId !== null) cancelRaf(rafId);
      rafId = null;
      if (keyTarget && typeof keyTarget.removeEventListener === 'function') {
        keyTarget.removeEventListener('keydown', onKeyDown);
        keyTarget.removeEventListener('keyup', onKeyUp);
      }
      if (typeof canvas.removeEventListener === 'function') {
        canvas.removeEventListener('pointerdown', onPointerDown);
      }
    }

    draw();
    ensureLoop();

    return {
      start: start,
      destroy: destroy,
      restart: restart,
      getState: snapshot,
      applyRemotePlayers: applyRemotePlayers,
      setConfig: setConfig,
    };
  }

  var api = {
    MODULES: MODULES,
    PALETTES: PALETTES,
    validateConfig: validateConfig,
    createSimulation: createSimulation,
    createGame: createGame,
    WIDTH: W,
    HEIGHT: H,
  };

  var root = typeof window !== 'undefined' ? window
    : (typeof globalThis !== 'undefined' ? globalThis : null);
  if (root) root.ReviveMechanics = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
