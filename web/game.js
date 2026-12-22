'use strict';

/*
 * Revive — canvas 2D game templates. No external assets.
 *
 *   window.ReviveGame.mount(canvas, params, onEvent)
 *     -> { start, restart, destroy, setParams, getState }
 *   window.ReviveGame.TEMPLATES = ['arena', 'platformer', 'racer', 'snake']
 *   window.ReviveGame.normalizeParams(params) -> normalized params (pure)
 *
 * params: {
 *   template:     'arena'|'platformer'|'racer'|'snake' (default 'arena')
 *   speed:        0.5..2   (default 1)    overall game speed multiplier
 *   gravity:      0..1     (default 0.3)  orb fall / platformer gravity
 *   enemyCount:   0..8     (default 3)    bots / patrols / rivals / blocks
 *   enemy_count:  alias of enemyCount (canonical name wins if both given)
 *   collectTarget:1..50    (default 10)   orbs / items / checkpoints / food
 *   collect_target: alias of collectTarget
 *   lives:        1..9     (default 3)    snake: retries
 *   mode:         'versus'|'coop'         (default 'versus')
 *   palette:      'lime'|'amber'|'cyan'|'magenta'|'mono' (default 'lime'),
 *                 or a '#rgb'/'#rrggbb' accent colour
 *   seed:         int      (default 1337) deterministic placement seed
 * }
 *
 * Move with WASD / arrow keys, Space starts/restarts (and jumps in
 * platformer). Versus: bots are hostile. Coop: bots help or do not harm.
 * Win at collectTarget, lose at 0 lives.
 *
 * onEvent({ type, message, score, lives, template }) fires on
 * 'start' | 'collect' | 'hit' | 'win' | 'lose' | 'restart'.
 * A winning collect fires 'collect' then 'win'; a fatal hit fires
 * 'hit' then 'lose'.
 *
 * Loadable in Node: window/document access is guarded and the api is
 * exported via module.exports when present.
 */
(function () {
  var W = 720;
  var H = 440;
  var ORB_COUNT = 5;
  var TEMPLATES = ['arena', 'platformer', 'racer', 'snake'];
  var PALETTES = {
    lime: '#BCF015',
    amber: '#FFB020',
    cyan: '#22D3EE',
    magenta: '#FF4DD8',
    mono: '#E5E7EB',
  };
  var DEFAULTS = {
    template: 'arena',
    speed: 1,
    gravity: 0.3,
    enemyCount: 3,
    collectTarget: 10,
    lives: 3,
    mode: 'versus',
    palette: 'lime',
    seed: 1337,
  };

  function clamp(v, min, max) {
    v = Number(v);
    if (!isFinite(v)) return min;
    return v < min ? min : v > max ? max : v;
  }

  // Deterministic PRNG: same seed -> same spawns / patrols every run.
  function mulberry32(seed) {
    var a = seed >>> 0;
    return function () {
      a |= 0;
      a = (a + 0x6D2B79F5) | 0;
      var t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  function pick(input, canonical, alias) {
    if (input[canonical] !== undefined) return input[canonical];
    if (alias && input[alias] !== undefined) return input[alias];
    return undefined;
  }

  // Pure: clamps ranges, resolves aliases, falls back on bad enum values.
  // Optional `base` (already-normalized params) makes it a partial update:
  // fields absent or invalid in `input` keep their base values.
  function normalizeParams(input, base) {
    var p = {};
    var k;
    for (k in DEFAULTS) p[k] = DEFAULTS[k];
    if (base && typeof base === 'object') {
      for (k in DEFAULTS) if (base[k] !== undefined) p[k] = base[k];
    }
    if (input && typeof input === 'object') {
      var v;
      v = pick(input, 'template');
      if (typeof v === 'string' && TEMPLATES.indexOf(v.toLowerCase()) !== -1) {
        p.template = v.toLowerCase();
      } else if (v !== undefined && !base) {
        p.template = DEFAULTS.template;
      }
      v = pick(input, 'speed');
      if (v !== undefined) p.speed = clamp(v, 0.5, 2);
      v = pick(input, 'gravity');
      if (v !== undefined) p.gravity = clamp(v, 0, 1);
      v = pick(input, 'enemyCount', 'enemy_count');
      if (v !== undefined) p.enemyCount = Math.round(clamp(v, 0, 8));
      v = pick(input, 'collectTarget', 'collect_target');
      if (v !== undefined) p.collectTarget = Math.round(clamp(v, 1, 50));
      v = pick(input, 'lives');
      if (v !== undefined) p.lives = Math.round(clamp(v, 1, 9));
      v = pick(input, 'mode');
      if (v === 'coop' || v === 'versus') p.mode = v;
      else if (v !== undefined && !base) p.mode = DEFAULTS.mode;
      v = pick(input, 'palette');
      if (typeof v === 'string' && PALETTES[v.toLowerCase()]) {
        p.palette = v.toLowerCase();
      } else if (typeof v === 'string' &&
          /^#(?:[0-9a-f]{3}|[0-9a-f]{6}|[0-9a-f]{8})$/i.test(v)) {
        p.palette = v.toLowerCase();
      } else if (v !== undefined && !base) {
        p.palette = DEFAULTS.palette;
      }
      v = pick(input, 'seed');
      if (v !== undefined) p.seed = Math.round(clamp(v, 0, 999999999));
    }
    // Snake_case mirrors + resolved accent, for either naming convention.
    p.enemy_count = p.enemyCount;
    p.collect_target = p.collectTarget;
    p.accent = PALETTES[p.palette] || p.palette;
    return p;
  }

  function dist2(ax, ay, bx, by) {
    var dx = ax - bx;
    var dy = ay - by;
    return dx * dx + dy * dy;
  }

  function mount(canvas, params, onEvent) {
    if (!canvas || typeof canvas.getContext !== 'function') {
      throw new Error('ReviveGame.mount: a canvas element is required');
    }
    var ctx = canvas.getContext('2d');
    var emit = typeof onEvent === 'function' ? onEvent : function () {};

    // Internal resolution is fixed; CSS scales it responsively.
    canvas.width = W;
    canvas.height = H;
    if (canvas.style) {
      canvas.style.width = '100%';
      canvas.style.maxWidth = W + 'px';
      canvas.style.height = 'auto';
      canvas.style.display = 'block';
      canvas.style.background = '#0b100b';
      canvas.style.touchAction = 'none';
    }
    if (typeof canvas.setAttribute === 'function' &&
        typeof canvas.getAttribute === 'function' &&
        !canvas.getAttribute('tabindex')) {
      canvas.setAttribute('tabindex', '0');
    }

    var state = {
      params: normalizeParams(params),
      score: 0,
      lives: DEFAULTS.lives,
      playing: false,
      over: false,
      won: false,
      time: 0,
      flash: '',
      flashUntil: 0,
      player: null,
      enemies: [],
      orbs: [],
      items: [],
      platforms: [],
      checkpoints: [],
      nextCheckpoint: 0,
      snake: null,
      food: null,
      hitCd: 0,
    };
    var rng = mulberry32(state.params.seed);
    var keys = {};
    var jumpQueued = false;
    var rafId = null;
    var lastTs = null;
    var destroyed = false;

    var raf = typeof requestAnimationFrame === 'function'
      ? requestAnimationFrame
      : function (cb) { return setTimeout(function () { cb(Date.now()); }, 16); };
    var cancelRaf = typeof cancelAnimationFrame === 'function'
      ? cancelAnimationFrame
      : clearTimeout;

    function accent() { return state.params.accent; }
    function template() { return state.params.template; }

    function newPlayer(x, y) {
      return {
        x: x, y: y, vx: 0, vy: 0, r: 14, w: 24, h: 32,
        invuln: 0, face: 1, grounded: false, angle: 0, vel: 0,
      };
    }

    // ---------- shared scoring / lives ----------

    function fire(type, message) {
      emit({
        type: type,
        message: message,
        score: state.score,
        lives: state.lives,
        template: template(),
      });
    }

    function flash(message) {
      state.flash = message;
      state.flashUntil = state.time + 1.6;
    }

    function collectPoint(message) {
      state.score += 1;
      fire('collect', message || ('Score ' + state.score));
      if (state.score >= state.params.collectTarget && !state.over) {
        state.over = true;
        state.won = true;
        state.playing = false;
        fire('win', 'You win! Score ' + state.score);
      }
    }

    // Returns true if the hit landed. `force` bypasses invulnerability
    // (falls, snake crashes). respawn() runs only if a life remains.
    function hitPlayer(message, respawn, force) {
      var pl = state.player;
      if (state.over) return false;
      if (!force && pl && pl.invuln > 0) return false;
      state.lives -= 1;
      if (state.lives <= 0) {
        state.lives = 0;
        fire('hit', message || 'Hit!');
        state.over = true;
        state.won = false;
        state.playing = false;
        fire('lose', 'Game over');
        return true;
      }
      flash(message || ('Ouch! ' + state.lives +
        (state.lives === 1 ? ' life' : ' lives') + ' left'));
      if (respawn) respawn();
      if (state.player) state.player.invuln = 1.5;
      fire('hit', (message ? message + ' ' : '') + state.lives + ' lives left');
      return true;
    }

    // ---------- arena (original template) ----------

    function spawnOrb() {
      return {
        x: 30 + rng() * (W - 60),
        y: 30 + rng() * (H * 0.45),
        vx: (rng() - 0.5) * 40,
        vy: 0,
        r: 9,
        pulse: rng() * Math.PI * 2,
      };
    }

    function spawnArenaEnemy(i) {
      // Spawn away from the centre so the player is not hit instantly.
      var corners = [
        [50, 50], [W - 50, 50], [50, H - 50], [W - 50, H - 50],
        [W / 2, 50], [W / 2, H - 50], [50, H / 2], [W - 50, H / 2],
      ];
      var c = corners[i % corners.length];
      return {
        x: c[0] + (rng() - 0.5) * 30,
        y: c[1] + (rng() - 0.5) * 30,
        vx: 0, vy: 0, r: 13,
        wx: 40 + rng() * (W - 80),
        wy: 40 + rng() * (H - 80),
        collectCd: 0,
      };
    }

    function initArena() {
      state.player = newPlayer(W / 2, H / 2);
      state.player.invuln = 1;
      state.enemies = [];
      syncEnemies();
      state.orbs = [];
      for (var i = 0; i < ORB_COUNT; i++) state.orbs.push(spawnOrb());
    }

    function nearestOrb(x, y) {
      var best = null;
      var bestD = Infinity;
      for (var i = 0; i < state.orbs.length; i++) {
        var d = dist2(x, y, state.orbs[i].x, state.orbs[i].y);
        if (d < bestD) { bestD = d; best = state.orbs[i]; }
      }
      return best;
    }

    function stepArena(dt) {
      var p = state.params;
      var sdt = dt * p.speed;
      var pl = state.player;
      if (pl.invuln > 0) pl.invuln -= sdt;

      var ix = (keys.right ? 1 : 0) - (keys.left ? 1 : 0);
      var iy = (keys.down ? 1 : 0) - (keys.up ? 1 : 0);
      var accel = 1500;
      pl.vx += ix * accel * sdt;
      pl.vy += iy * accel * sdt;
      pl.vy += p.gravity * 420 * sdt; // drift down; holding up overcomes it
      if (!ix) pl.vx *= Math.exp(-6 * sdt);
      if (!iy) pl.vy *= Math.exp(-3.5 * sdt);
      var maxV = 265;
      pl.vx = clamp(pl.vx, -maxV, maxV);
      pl.vy = clamp(pl.vy, -maxV, maxV);
      pl.x += pl.vx * sdt;
      pl.y += pl.vy * sdt;
      if (ix) pl.face = ix;
      pl.x = clamp(pl.x, pl.r, W - pl.r);
      pl.y = clamp(pl.y, pl.r, H - pl.r);
      if (pl.x === pl.r || pl.x === W - pl.r) pl.vx = 0;
      if (pl.y === pl.r || pl.y === H - pl.r) pl.vy = 0;

      for (var i = 0; i < state.orbs.length; i++) {
        var o = state.orbs[i];
        o.pulse += sdt * 4;
        o.vy += (30 + p.gravity * 520) * sdt;
        o.vy = Math.min(o.vy, 40 + p.gravity * 260);
        o.x += o.vx * sdt;
        o.y += o.vy * sdt;
        if (o.x < o.r || o.x > W - o.r) { o.vx *= -1; o.x = clamp(o.x, o.r, W - o.r); }
        if (o.y > H - o.r) { o.y = H - o.r; o.vy *= -0.35; o.vx *= 0.92; }
        if (o.y < o.r) { o.y = o.r; o.vy = Math.abs(o.vy); }
      }

      for (var e = 0; e < state.enemies.length; e++) {
        var bot = state.enemies[e];
        if (bot.collectCd > 0) bot.collectCd -= sdt;
        var tx;
        var ty;
        var botSpeed;
        if (p.mode === 'coop') {
          var target = nearestOrb(bot.x, bot.y);
          tx = target ? target.x : bot.wx;
          ty = target ? target.y : bot.wy;
          botSpeed = 105;
        } else {
          var orb = nearestOrb(bot.x, bot.y);
          var orbD = orb ? Math.sqrt(dist2(bot.x, bot.y, orb.x, orb.y)) : Infinity;
          var playerD = Math.sqrt(dist2(bot.x, bot.y, pl.x, pl.y));
          if (orb && orbD < 170 && orbD < playerD) {
            tx = orb.x; ty = orb.y;
          } else if (playerD < 300) {
            tx = pl.x; ty = pl.y;
          } else {
            tx = bot.wx; ty = bot.wy;
            if (dist2(bot.x, bot.y, tx, ty) < 24 * 24) {
              bot.wx = 40 + rng() * (W - 80);
              bot.wy = 40 + rng() * (H - 80);
            }
          }
          botSpeed = 138;
        }
        var dx = tx - bot.x;
        var dy = ty - bot.y;
        var len = Math.hypot(dx, dy) || 1;
        bot.vx = (dx / len) * botSpeed;
        bot.vy = (dy / len) * botSpeed;
        bot.x = clamp(bot.x + bot.vx * sdt, bot.r, W - bot.r);
        bot.y = clamp(bot.y + bot.vy * sdt, bot.r, H - bot.r);
      }

      for (var j = state.orbs.length - 1; j >= 0; j--) {
        var orb2 = state.orbs[j];
        var rr = pl.r + orb2.r;
        if (dist2(pl.x, pl.y, orb2.x, orb2.y) < rr * rr) {
          state.orbs.splice(j, 1);
          state.orbs.push(spawnOrb());
          flash('+1');
          collectPoint('Score ' + (state.score + 1));
          if (state.over) return;
          continue;
        }
        for (var b = 0; b < state.enemies.length; b++) {
          var bot2 = state.enemies[b];
          var br = bot2.r + orb2.r;
          if (dist2(bot2.x, bot2.y, orb2.x, orb2.y) >= br * br) continue;
          if (p.mode === 'coop') {
            if (bot2.collectCd > 0) break;
            bot2.collectCd = 1.2;
            state.orbs.splice(j, 1);
            state.orbs.push(spawnOrb());
            flash('Bot +1');
            collectPoint('Bot helped! Score ' + (state.score + 1));
            if (state.over) return;
          } else {
            state.orbs.splice(j, 1);
            state.orbs.push(spawnOrb());
            flash('Orb stolen!');
          }
          break;
        }
      }

      if (p.mode === 'versus') {
        for (var c = 0; c < state.enemies.length; c++) {
          var foe = state.enemies[c];
          var cr = pl.r + foe.r - 2;
          if (dist2(pl.x, pl.y, foe.x, foe.y) < cr * cr) {
            hitPlayer(null, function () {
              pl.x = W / 2; pl.y = H / 2; pl.vx = 0; pl.vy = 0;
            });
            break;
          }
        }
      }
    }

    function drawArena() {
      drawGrid();
      for (var i = 0; i < state.orbs.length; i++) {
        drawGlowDot(state.orbs[i].x, state.orbs[i].y,
          state.orbs[i].r + Math.sin(state.orbs[i].pulse) * 2, accent());
      }
      var coop = state.params.mode === 'coop';
      for (var e = 0; e < state.enemies.length; e++) {
        drawBot(state.enemies[e].x, state.enemies[e].y, state.enemies[e].r,
          coop ? '#37e0c8' : '#ff4d6d');
      }
      var pl = state.player;
      if (!blinking(pl)) {
        ctx.save();
        ctx.shadowColor = accent();
        ctx.shadowBlur = 16;
        ctx.fillStyle = '#ffffff';
        ctx.beginPath();
        ctx.arc(pl.x, pl.y, pl.r, 0, Math.PI * 2);
        ctx.fill();
        ctx.shadowBlur = 0;
        ctx.strokeStyle = accent();
        ctx.lineWidth = 3;
        ctx.stroke();
        ctx.fillStyle = '#101510';
        ctx.beginPath();
        ctx.arc(pl.x + pl.face * 5, pl.y - 2, 3, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
      }
    }

    // ---------- platformer ----------

    var PLATFORMS = [
      { x: 0, y: 404, w: 260, h: 36 },    // ground, with fall pits
      { x: 300, y: 404, w: 180, h: 36 },
      { x: 520, y: 404, w: 200, h: 36 },
      { x: 60, y: 330, w: 140, h: 14 },
      { x: 250, y: 285, w: 140, h: 14 },
      { x: 450, y: 330, w: 150, h: 14 },
      { x: 120, y: 215, w: 140, h: 14 },
      { x: 330, y: 180, w: 150, h: 14 },
      { x: 540, y: 215, w: 130, h: 14 },
      { x: 230, y: 110, w: 160, h: 14 },
      { x: 500, y: 95, w: 140, h: 14 },
      { x: 40, y: 120, w: 110, h: 14 },
    ];

    function platGravity() { return 500 + state.params.gravity * 1600; }

    function spawnPlatformItem() {
      // Items sit on raised platforms; seeded pick, replaced on collect
      // so any collectTarget stays reachable.
      var raised = state.platforms.slice(3);
      var plat = raised[Math.floor(rng() * raised.length)];
      return {
        x: plat.x + 18 + rng() * (plat.w - 36),
        y: plat.y - 16,
        r: 9,
        pulse: rng() * Math.PI * 2,
      };
    }

    function spawnPlatformEnemy(i) {
      var raised = state.platforms.slice(3);
      var plat = raised[(i * 2 + Math.floor(rng() * 2)) % raised.length];
      return {
        x: plat.x + 24 + rng() * Math.max(1, plat.w - 48),
        y: plat.y - 13,
        vx: (rng() < 0.5 ? -1 : 1) * (45 + rng() * 35),
        vy: 0, r: 13, plat: plat, collectCd: 0,
      };
    }

    function platRespawn() {
      var pl = state.player;
      pl.x = 70;
      pl.y = 404 - pl.h / 2;
      pl.vx = 0;
      pl.vy = 0;
      pl.face = 1;
    }

    function initPlatformer() {
      state.platforms = PLATFORMS.map(function (p) {
        return { x: p.x, y: p.y, w: p.w, h: p.h };
      });
      state.player = newPlayer(70, 404 - 16);
      state.player.invuln = 1;
      state.player.grounded = true;
      state.enemies = [];
      syncEnemies();
      state.items = [];
      var n = Math.min(state.params.collectTarget, 8);
      for (var i = 0; i < n; i++) state.items.push(spawnPlatformItem());
      state.orbs = state.items;
    }

    function stepPlatformer(dt) {
      var p = state.params;
      var sdt = dt * p.speed;
      var pl = state.player;
      if (pl.invuln > 0) pl.invuln -= sdt;

      var ix = (keys.right ? 1 : 0) - (keys.left ? 1 : 0);
      if (ix) pl.face = ix;
      var targetVx = ix * 255;
      pl.vx += (targetVx - pl.vx) * Math.min(1, 14 * sdt);

      if (jumpQueued && pl.grounded) {
        pl.vy = -(520 + p.gravity * 300);
        pl.grounded = false;
      }
      jumpQueued = false;

      pl.vy += platGravity() * sdt;
      pl.vy = Math.min(pl.vy, 760);
      var prevBottom = pl.y + pl.h / 2;
      pl.x = clamp(pl.x + pl.vx * sdt, pl.w / 2, W - pl.w / 2);
      pl.y += pl.vy * sdt;

      // One-way platforms: land on tops while falling.
      pl.grounded = false;
      if (pl.vy >= 0) {
        for (var i = 0; i < state.platforms.length; i++) {
          var plat = state.platforms[i];
          var bottom = pl.y + pl.h / 2;
          if (pl.x + pl.w / 2 > plat.x && pl.x - pl.w / 2 < plat.x + plat.w &&
              prevBottom <= plat.y + 8 && bottom >= plat.y) {
            pl.y = plat.y - pl.h / 2;
            pl.vy = 0;
            pl.grounded = true;
            break;
          }
        }
      }

      if (pl.y - pl.h / 2 > H + 10) {
        hitPlayer('You fell!', platRespawn, true);
        return;
      }

      for (var e = 0; e < state.enemies.length; e++) {
        var bot = state.enemies[e];
        if (bot.collectCd > 0) bot.collectCd -= sdt;
        bot.x += bot.vx * sdt;
        if (bot.x < bot.plat.x + bot.r) { bot.x = bot.plat.x + bot.r; bot.vx = Math.abs(bot.vx); }
        if (bot.x > bot.plat.x + bot.plat.w - bot.r) {
          bot.x = bot.plat.x + bot.plat.w - bot.r;
          bot.vx = -Math.abs(bot.vx);
        }
        bot.y = bot.plat.y - bot.r;
      }

      for (var j = state.items.length - 1; j >= 0; j--) {
        var item = state.items[j];
        item.pulse += sdt * 4;
        var got = dist2(pl.x, pl.y, item.x, item.y) < 27 * 27;
        var helper = false;
        if (!got && p.mode === 'coop') {
          for (var b = 0; b < state.enemies.length; b++) {
            var ally = state.enemies[b];
            if (ally.collectCd <= 0 &&
                dist2(ally.x, ally.y, item.x, item.y) < 24 * 24) {
              ally.collectCd = 1.5;
              got = true;
              helper = true;
              break;
            }
          }
        }
        if (got) {
          state.items.splice(j, 1);
          flash('+1');
          collectPoint(helper
            ? 'Bot helped! Score ' + (state.score + 1)
            : 'Score ' + (state.score + 1));
          if (state.over) return;
          state.items.push(spawnPlatformItem());
        }
      }
      state.orbs = state.items;

      if (p.mode === 'versus') {
        for (var c = 0; c < state.enemies.length; c++) {
          var foe = state.enemies[c];
          if (dist2(pl.x, pl.y, foe.x, foe.y) < 25 * 25) {
            hitPlayer(null, platRespawn);
            break;
          }
        }
      }
    }

    function drawPlatformer() {
      drawGrid();
      for (var i = 0; i < state.platforms.length; i++) {
        var plat = state.platforms[i];
        ctx.fillStyle = '#1c261c';
        ctx.fillRect(plat.x, plat.y, plat.w, plat.h);
        ctx.fillStyle = accent();
        ctx.fillRect(plat.x, plat.y, plat.w, 4);
      }
      for (var j = 0; j < state.items.length; j++) {
        var item = state.items[j];
        drawGlowDot(item.x, item.y, item.r + Math.sin(item.pulse) * 2, accent());
      }
      var coop = state.params.mode === 'coop';
      for (var e = 0; e < state.enemies.length; e++) {
        drawBot(state.enemies[e].x, state.enemies[e].y, state.enemies[e].r,
          coop ? '#37e0c8' : '#ff4d6d');
      }
      var pl = state.player;
      if (!blinking(pl)) {
        ctx.save();
        ctx.shadowColor = accent();
        ctx.shadowBlur = 14;
        ctx.fillStyle = '#ffffff';
        roundRect(pl.x - pl.w / 2, pl.y - pl.h / 2, pl.w, pl.h, 6);
        ctx.fill();
        ctx.shadowBlur = 0;
        ctx.strokeStyle = accent();
        ctx.lineWidth = 3;
        ctx.stroke();
        ctx.fillStyle = '#101510';
        ctx.beginPath();
        ctx.arc(pl.x + pl.face * 5, pl.y - 6, 3, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
      }
    }

    // ---------- racer ----------

    var TRACK = { cx: 360, cy: 232, rx: 252, ry: 130, width: 92, gates: 8 };

    function trackPoint(angle, lane) {
      lane = lane || 0;
      return {
        x: TRACK.cx + (TRACK.rx + lane) * Math.cos(angle),
        y: TRACK.cy + (TRACK.ry + lane * 0.6) * Math.sin(angle),
      };
    }

    function trackHeading(angle) {
      // Tangent for increasing angle (direction of travel).
      return Math.atan2(TRACK.ry * Math.cos(angle), -TRACK.rx * Math.sin(angle));
    }

    function spawnRival(i) {
      var count = Math.max(1, state.params.enemyCount);
      return {
        angle: Math.PI / 2 + ((i + 1) * Math.PI * 2) / (count + 2) +
          (rng() - 0.5) * 0.3,
        lane: (rng() - 0.5) * 48,
        angularSpeed: 0.5 + rng() * 0.28,
        x: 0, y: 0, vx: 0, vy: 0, r: 14, collectCd: 0,
      };
    }

    function placeRival(bot) {
      var pos = trackPoint(bot.angle, bot.lane);
      bot.x = pos.x;
      bot.y = pos.y;
      bot.heading = trackHeading(bot.angle);
    }

    function racerRespawn() {
      var pl = state.player;
      var last = state.checkpoints[
        (state.nextCheckpoint + TRACK.gates - 1) % TRACK.gates];
      pl.x = last.x;
      pl.y = last.y;
      pl.angle = trackHeading(last.angle);
      pl.vel = 0;
      pl.vx = 0;
      pl.vy = 0;
    }

    function initRacer() {
      state.checkpoints = [];
      for (var i = 0; i < TRACK.gates; i++) {
        var angle = Math.PI / 2 + (i * Math.PI * 2) / TRACK.gates;
        var pos = trackPoint(angle, 0);
        state.checkpoints.push({ x: pos.x, y: pos.y, angle: angle, r: 48 });
      }
      state.nextCheckpoint = 1;
      state.player = newPlayer(state.checkpoints[0].x, state.checkpoints[0].y);
      state.player.r = 14;
      state.player.angle = trackHeading(state.checkpoints[0].angle);
      state.player.invuln = 1;
      state.enemies = [];
      syncEnemies();
      state.enemies.forEach(placeRival);
      state.orbs = state.checkpoints;
      state.items = state.checkpoints;
    }

    function stepRacer(dt) {
      var p = state.params;
      var sdt = dt * p.speed;
      var pl = state.player;
      if (pl.invuln > 0) pl.invuln -= sdt;

      var throttle = (keys.up ? 1 : 0) - (keys.down ? 1 : 0);
      var steer = (keys.right ? 1 : 0) - (keys.left ? 1 : 0);
      if (throttle > 0) pl.vel += 280 * sdt;
      else if (throttle < 0) pl.vel -= (pl.vel > 10 ? 380 : 200) * sdt;
      pl.vel *= Math.exp(-0.55 * sdt);

      var qx = (pl.x - TRACK.cx) / TRACK.rx;
      var qy = (pl.y - TRACK.cy) / TRACK.ry;
      var radial = Math.sqrt(qx * qx + qy * qy);
      var offTrack = radial < 0.8 || radial > 1.2;
      if (offTrack) pl.vel *= Math.exp(-1.6 * sdt); // grass is slow
      pl.vel = clamp(pl.vel, -110, offTrack ? 150 : 335);

      pl.angle += steer * 2.5 * sdt * clamp(pl.vel / 150, -1, 1);
      pl.vx = Math.cos(pl.angle) * pl.vel;
      pl.vy = Math.sin(pl.angle) * pl.vel;
      pl.x = clamp(pl.x + pl.vx * sdt, 16, W - 16);
      pl.y = clamp(pl.y + pl.vy * sdt, 16, H - 16);
      pl.face = Math.cos(pl.angle) >= 0 ? 1 : -1;

      for (var e = 0; e < state.enemies.length; e++) {
        var bot = state.enemies[e];
        bot.angle += bot.angularSpeed * sdt * (p.mode === 'coop' ? 0.65 : 1);
        placeRival(bot);
      }

      var gate = state.checkpoints[state.nextCheckpoint];
      if (dist2(pl.x, pl.y, gate.x, gate.y) < gate.r * gate.r) {
        state.nextCheckpoint = (state.nextCheckpoint + 1) % TRACK.gates;
        flash('Checkpoint ' + (state.score + 1));
        collectPoint('Checkpoint ' + (state.score + 1) + ' / ' +
          p.collectTarget + ' — ' + state.time.toFixed(1) + 's');
        if (state.over) return;
      }

      if (p.mode === 'versus') {
        for (var c = 0; c < state.enemies.length; c++) {
          var foe = state.enemies[c];
          if (dist2(pl.x, pl.y, foe.x, foe.y) < 28 * 28) {
            hitPlayer('Crash!', racerRespawn);
            break;
          }
        }
      }
    }

    function drawEllipseStroke(rx, ry, style, width, dash) {
      ctx.save();
      ctx.strokeStyle = style;
      ctx.lineWidth = width;
      if (dash && ctx.setLineDash) ctx.setLineDash(dash);
      ctx.beginPath();
      if (ctx.ellipse) {
        ctx.ellipse(TRACK.cx, TRACK.cy, rx, ry, 0, 0, Math.PI * 2);
      } else {
        ctx.translate(TRACK.cx, TRACK.cy);
        ctx.scale(1, ry / rx);
        ctx.arc(0, 0, rx, 0, Math.PI * 2);
      }
      ctx.stroke();
      ctx.restore();
    }

    function drawCar(x, y, angle, body, stripe) {
      ctx.save();
      ctx.translate(x, y);
      ctx.rotate(angle);
      ctx.fillStyle = '#101510';
      ctx.fillRect(-13, -13, 9, 6);
      ctx.fillRect(5, -13, 9, 6);
      ctx.fillRect(-13, 7, 9, 6);
      ctx.fillRect(5, 7, 9, 6);
      ctx.shadowColor = body;
      ctx.shadowBlur = 12;
      ctx.fillStyle = body;
      roundRect(-17, -10, 34, 20, 6);
      ctx.fill();
      ctx.shadowBlur = 0;
      ctx.fillStyle = stripe;
      ctx.fillRect(-17, -3, 34, 6);
      ctx.fillStyle = '#101510';
      roundRect(-4, -7, 11, 14, 3);
      ctx.fill();
      ctx.restore();
    }

    function drawRacer() {
      // Track band, edges, dashed centre line.
      drawEllipseStroke(TRACK.rx, TRACK.ry, '#232b23', TRACK.width);
      drawEllipseStroke(TRACK.rx + TRACK.width / 2,
        TRACK.ry + TRACK.width / 2 * 0.6, 'rgba(255,255,255,0.35)', 3);
      drawEllipseStroke(TRACK.rx - TRACK.width / 2,
        TRACK.ry - TRACK.width / 2 * 0.6, 'rgba(255,255,255,0.35)', 3);
      drawEllipseStroke(TRACK.rx, TRACK.ry, 'rgba(255,255,255,0.4)', 2, [14, 14]);

      for (var i = 0; i < state.checkpoints.length; i++) {
        var gate = state.checkpoints[i];
        var isNext = i === state.nextCheckpoint;
        ctx.save();
        ctx.strokeStyle = isNext ? accent() : 'rgba(255,255,255,0.25)';
        ctx.lineWidth = isNext ? 4 : 2;
        if (isNext) { ctx.shadowColor = accent(); ctx.shadowBlur = 16; }
        ctx.beginPath();
        ctx.arc(gate.x, gate.y, isNext ? 26 + Math.sin(state.time * 5) * 3 : 18,
          0, Math.PI * 2);
        ctx.stroke();
        ctx.shadowBlur = 0;
        ctx.fillStyle = isNext ? accent() : 'rgba(255,255,255,0.5)';
        ctx.font = 'bold 14px system-ui, sans-serif';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(String(i + 1), gate.x, gate.y);
        ctx.restore();
      }

      var coop = state.params.mode === 'coop';
      for (var e = 0; e < state.enemies.length; e++) {
        var bot = state.enemies[e];
        drawCar(bot.x, bot.y, bot.heading || 0,
          coop ? '#37e0c8' : '#ff4d6d', '#ffffff');
      }
      var pl = state.player;
      if (!blinking(pl)) drawCar(pl.x, pl.y, pl.angle, '#ffffff', accent());
    }

    // ---------- snake ----------

    var CELL = 20;
    var COLS = W / CELL;          // 36
    var SNAKE_TOP = 40;
    var ROWS = (H - SNAKE_TOP) / CELL; // 20

    function cellCenter(gx, gy) {
      return { x: gx * CELL + CELL / 2, y: SNAKE_TOP + gy * CELL + CELL / 2 };
    }

    function snakeCells() { return state.snake ? state.snake.cells : []; }

    function cellTaken(gx, gy, ignoreFood) {
      var cells = snakeCells();
      for (var i = 0; i < cells.length; i++) {
        if (cells[i].gx === gx && cells[i].gy === gy) return true;
      }
      for (var e = 0; e < state.enemies.length; e++) {
        if (state.enemies[e].gx === gx && state.enemies[e].gy === gy) return true;
      }
      if (!ignoreFood && state.food &&
          state.food.gx === gx && state.food.gy === gy) return true;
      return false;
    }

    function randomFreeCell() {
      for (var tries = 0; tries < 400; tries++) {
        var gx = Math.floor(rng() * COLS);
        var gy = Math.floor(rng() * ROWS);
        // Keep the centre respawn lane clear of blocks/food surprises.
        if (Math.abs(gx - 18) <= 5 && gy === 10) continue;
        if (!cellTaken(gx, gy, false)) return { gx: gx, gy: gy };
      }
      return { gx: 2, gy: 2 };
    }

    function spawnFood() {
      var cell = randomFreeCell();
      var pos = cellCenter(cell.gx, cell.gy);
      state.food = { gx: cell.gx, gy: cell.gy, x: pos.x, y: pos.y, r: 8 };
      state.orbs = [state.food];
      state.items = [state.food];
    }

    function regenBlocks() {
      state.enemies = [];
      for (var i = 0; i < state.params.enemyCount; i++) {
        var cell = randomFreeCell();
        var pos = cellCenter(cell.gx, cell.gy);
        state.enemies.push({
          gx: cell.gx, gy: cell.gy, x: pos.x, y: pos.y,
          vx: 0, vy: 0, r: 10, collectCd: 0,
        });
      }
    }

    function resetSnakeCells() {
      state.snake = {
        cells: [
          { gx: 18, gy: 10 }, { gx: 17, gy: 10 },
          { gx: 16, gy: 10 }, { gx: 15, gy: 10 },
        ],
        dir: { x: 1, y: 0 },
        queue: [],
        acc: 0,
      };
      var head = cellCenter(18, 10);
      state.player.x = head.x;
      state.player.y = head.y;
      state.player.face = 1;
    }

    function initSnake() {
      state.player = newPlayer(0, 0);
      state.player.r = 10;
      state.food = null;
      state.enemies = [];
      resetSnakeCells();
      regenBlocks();   // blocks avoid the snake
      spawnFood();     // food avoids snake + blocks
    }

    function queueSnakeDir(dx, dy) {
      if (!state.snake) return;
      var last = state.snake.queue.length
        ? state.snake.queue[state.snake.queue.length - 1]
        : state.snake.dir;
      if ((dx === -last.x && dy === -last.y) || (dx === last.x && dy === last.y)) {
        return; // no reversing into yourself
      }
      if (state.snake.queue.length < 3) state.snake.queue.push({ x: dx, y: dy });
    }

    function snakeTick() {
      var snake = state.snake;
      if (snake.queue.length) snake.dir = snake.queue.shift();
      var head = snake.cells[0];
      var nx = head.gx + snake.dir.x;
      var ny = head.gy + snake.dir.y;
      var eating = state.food && nx === state.food.gx && ny === state.food.gy;

      var crash = null;
      if (nx < 0 || nx >= COLS || ny < 0 || ny >= ROWS) crash = 'Wall!';
      if (!crash && state.params.mode === 'versus') {
        for (var e = 0; e < state.enemies.length; e++) {
          if (state.enemies[e].gx === nx && state.enemies[e].gy === ny) {
            crash = 'Block!';
            break;
          }
        }
      }
      if (!crash) {
        var body = eating ? snake.cells : snake.cells.slice(0, -1);
        for (var i = 0; i < body.length; i++) {
          if (body[i].gx === nx && body[i].gy === ny) { crash = 'Self!'; break; }
        }
      }
      if (crash) {
        hitPlayer(crash, resetSnakeCells, true);
        return;
      }

      snake.cells.unshift({ gx: nx, gy: ny });
      if (eating) {
        flash('+1');
        collectPoint('Food ' + (state.score + 1) + ' / ' +
          state.params.collectTarget);
        if (state.over) return;
        spawnFood();
      } else {
        snake.cells.pop();
      }
      var pos = cellCenter(nx, ny);
      state.player.x = pos.x;
      state.player.y = pos.y;
      state.player.face = snake.dir.x || state.player.face;
    }

    function stepSnake(dt) {
      var sdt = dt * state.params.speed;
      if (state.player.invuln > 0) state.player.invuln -= sdt;
      state.snake.acc += sdt;
      var interval = 0.15;
      var guard = 0;
      while (state.snake.acc >= interval && !state.over && guard < 8) {
        state.snake.acc -= interval;
        snakeTick();
        guard += 1;
      }
    }

    function drawSnake() {
      ctx.save();
      for (var gy = 0; gy < ROWS; gy++) {
        for (var gx = 0; gx < COLS; gx++) {
          if ((gx + gy) % 2 === 0) {
            ctx.fillStyle = 'rgba(255,255,255,0.025)';
            ctx.fillRect(gx * CELL, SNAKE_TOP + gy * CELL, CELL, CELL);
          }
        }
      }
      ctx.strokeStyle = accent();
      ctx.lineWidth = 2;
      ctx.strokeRect(1, SNAKE_TOP + 1, W - 2, H - SNAKE_TOP - 2);
      ctx.restore();

      var coop = state.params.mode === 'coop';
      for (var e = 0; e < state.enemies.length; e++) {
        var block = state.enemies[e];
        ctx.save();
        ctx.fillStyle = coop ? '#1d4a44' : '#5c1a28';
        ctx.strokeStyle = coop ? '#37e0c8' : '#ff4d6d';
        ctx.lineWidth = 2;
        roundRect(block.gx * CELL + 2, SNAKE_TOP + block.gy * CELL + 2,
          CELL - 4, CELL - 4, 4);
        ctx.fill();
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(block.x - 5, block.y - 5);
        ctx.lineTo(block.x + 5, block.y + 5);
        ctx.moveTo(block.x + 5, block.y - 5);
        ctx.lineTo(block.x - 5, block.y + 5);
        ctx.stroke();
        ctx.restore();
      }

      if (state.food) drawGlowDot(state.food.x, state.food.y, 8, accent());

      var cells = snakeCells();
      for (var i = cells.length - 1; i >= 0; i--) {
        var pos = cellCenter(cells[i].gx, cells[i].gy);
        ctx.save();
        if (i === 0) { ctx.shadowColor = accent(); ctx.shadowBlur = 14; }
        ctx.fillStyle = i === 0 ? '#ffffff' : accent();
        ctx.globalAlpha = i === 0 ? 1 : Math.max(0.45, 1 - i * 0.03);
        roundRect(pos.x - 9, pos.y - 9, 18, 18, 5);
        ctx.fill();
        ctx.restore();
      }
      if (cells.length) {
        var headPos = cellCenter(cells[0].gx, cells[0].gy);
        ctx.fillStyle = '#101510';
        ctx.beginPath();
        ctx.arc(headPos.x + state.snake.dir.x * 4 - state.snake.dir.y * 4,
          headPos.y + state.snake.dir.y * 4 - state.snake.dir.x * 4, 2.2, 0, Math.PI * 2);
        ctx.arc(headPos.x + state.snake.dir.x * 4 + state.snake.dir.y * 4,
          headPos.y + state.snake.dir.y * 4 + state.snake.dir.x * 4, 2.2, 0, Math.PI * 2);
        ctx.fill();
      }
    }

    // ---------- shared drawing ----------

    function blinking(pl) {
      return pl.invuln > 0 && state.playing &&
        Math.floor(state.time * 10) % 2 === 0;
    }

    function roundRect(x, y, w, h, r) {
      ctx.beginPath();
      if (ctx.roundRect) { ctx.roundRect(x, y, w, h, r); return; }
      ctx.moveTo(x + r, y);
      ctx.arcTo(x + w, y, x + w, y + h, r);
      ctx.arcTo(x + w, y + h, x, y + h, r);
      ctx.arcTo(x, y + h, x, y, r);
      ctx.arcTo(x, y, x + w, y, r);
      ctx.closePath();
    }

    function drawGrid() {
      ctx.save();
      ctx.globalAlpha = 0.07;
      ctx.strokeStyle = accent();
      ctx.lineWidth = 1;
      ctx.beginPath();
      for (var gx = 40; gx < W; gx += 40) { ctx.moveTo(gx, 0); ctx.lineTo(gx, H); }
      for (var gy = 40; gy < H; gy += 40) { ctx.moveTo(0, gy); ctx.lineTo(W, gy); }
      ctx.stroke();
      ctx.restore();
      ctx.strokeStyle = accent();
      ctx.lineWidth = 2;
      ctx.strokeRect(1, 1, W - 2, H - 2);
    }

    function drawGlowDot(x, y, r, color) {
      ctx.save();
      ctx.shadowColor = color;
      ctx.shadowBlur = 18;
      ctx.fillStyle = color;
      ctx.beginPath();
      ctx.arc(x, y, Math.max(3, r * 0.72), 0, Math.PI * 2);
      ctx.fill();
      ctx.shadowBlur = 0;
      ctx.fillStyle = '#ffffff';
      ctx.beginPath();
      ctx.arc(x, y, 3.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    }

    function drawBot(x, y, r, color) {
      ctx.save();
      ctx.shadowColor = color;
      ctx.shadowBlur = 12;
      ctx.fillStyle = color;
      ctx.beginPath();
      ctx.arc(x, y, r, 0, Math.PI * 2);
      ctx.fill();
      ctx.shadowBlur = 0;
      ctx.fillStyle = '#101510';
      ctx.beginPath();
      ctx.arc(x - 4, y - 2, 2.4, 0, Math.PI * 2);
      ctx.arc(x + 4, y - 2, 2.4, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    }

    var INSTRUCTIONS = {
      arena: 'Collect orbs. WASD / arrows to move, Space to start.',
      platformer: 'Collect items. A/D or arrows, W / Up / Space to jump.',
      racer: 'Hit checkpoints in order. W accelerate, A/D steer, S brake.',
      snake: 'Eat food, avoid walls, blocks and yourself. WASD / arrows.',
    };

    function drawHud() {
      var p = state.params;
      ctx.save();
      ctx.fillStyle = 'rgba(0,0,0,0.5)';
      ctx.fillRect(10, 10, 452, 40);
      ctx.font = 'bold 17px system-ui, sans-serif';
      ctx.textBaseline = 'middle';
      ctx.textAlign = 'left';
      ctx.fillStyle = accent();
      ctx.fillText('Score ' + state.score + ' / ' + p.collectTarget, 20, 31);
      ctx.fillStyle = '#ffffff';
      ctx.fillText(template().toUpperCase() + ' ' +
        (p.mode === 'coop' ? 'COOP' : 'VERSUS'), 158, 31);
      for (var i = 0; i < p.lives; i++) {
        ctx.beginPath();
        ctx.arc(330 + i * 16, 30, 5.5, 0, Math.PI * 2);
        ctx.fillStyle = i < state.lives ? '#ff4d6d' : 'rgba(255,255,255,0.18)';
        ctx.fill();
      }
      ctx.font = '13px system-ui, sans-serif';
      ctx.fillStyle = 'rgba(255,255,255,0.75)';
      ctx.textAlign = 'right';
      var right = 'Lives ' + state.lives;
      if (template() === 'racer') right += '  ' + state.time.toFixed(1) + 's';
      if (template() === 'snake' && state.snake) {
        right += '  Len ' + state.snake.cells.length;
      }
      ctx.fillText(right, W - 16, 24);
      ctx.textAlign = 'left';

      if (state.flash && state.time < state.flashUntil) {
        ctx.font = 'bold 20px system-ui, sans-serif';
        ctx.textAlign = 'center';
        ctx.fillStyle = accent();
        ctx.fillText(state.flash, W / 2, 68);
        ctx.textAlign = 'left';
      }

      if (!state.playing) {
        ctx.fillStyle = 'rgba(0,0,0,0.62)';
        ctx.fillRect(0, 0, W, H);
        ctx.textAlign = 'center';
        ctx.fillStyle = accent();
        ctx.font = 'bold 40px system-ui, sans-serif';
        var title = state.over
          ? (state.won ? 'YOU WIN!' : 'GAME OVER')
          : 'REVIVE ' + template().toUpperCase();
        ctx.fillText(title, W / 2, H / 2 - 34);
        ctx.fillStyle = '#ffffff';
        ctx.font = '17px system-ui, sans-serif';
        var sub = state.over
          ? 'Final score ' + state.score + ' / ' + p.collectTarget +
            ' — press Space or Restart'
          : 'Target ' + p.collectTarget + '. ' + INSTRUCTIONS[template()];
        ctx.fillText(sub, W / 2, H / 2 + 8);
        ctx.textAlign = 'left';
      }
      ctx.restore();
    }

    function draw() {
      if (!ctx) return;
      ctx.fillStyle = '#0b100b';
      ctx.fillRect(0, 0, W, H);
      if (template() === 'platformer') drawPlatformer();
      else if (template() === 'racer') drawRacer();
      else if (template() === 'snake') drawSnake();
      else drawArena();
      drawHud();
    }

    // ---------- lifecycle ----------

    function syncEnemies() {
      if (template() === 'snake') {
        if (state.snake) regenBlocks();
        return;
      }
      var spawn = template() === 'platformer' ? spawnPlatformEnemy
        : template() === 'racer' ? spawnRival
        : spawnArenaEnemy;
      while (state.enemies.length < state.params.enemyCount) {
        state.enemies.push(spawn(state.enemies.length));
      }
      state.enemies.length = Math.min(
        state.enemies.length, state.params.enemyCount);
      if (template() === 'racer') state.enemies.forEach(placeRival);
    }

    function reset() {
      var idx = TEMPLATES.indexOf(template());
      rng = mulberry32(state.params.seed + idx * 1013);
      state.score = 0;
      state.lives = state.params.lives;
      state.over = false;
      state.won = false;
      state.time = 0;
      state.flash = '';
      state.flashUntil = 0;
      state.enemies = [];
      state.orbs = [];
      state.items = [];
      state.platforms = [];
      state.checkpoints = [];
      state.snake = null;
      state.food = null;
      keys = {};
      jumpQueued = false;
      if (template() === 'platformer') initPlatformer();
      else if (template() === 'racer') initRacer();
      else if (template() === 'snake') initSnake();
      else initArena();
    }

    function step(dt) {
      state.time += dt * state.params.speed;
      if (template() === 'platformer') stepPlatformer(dt);
      else if (template() === 'racer') stepRacer(dt);
      else if (template() === 'snake') stepSnake(dt);
      else stepArena(dt);
    }

    function frame(ts) {
      if (destroyed) return;
      rafId = raf(frame);
      if (lastTs === null) lastTs = ts;
      var dt = Math.min((ts - lastTs) / 1000, 0.05);
      lastTs = ts;
      if (state.playing && !state.over && dt > 0) step(dt);
      draw();
    }

    function ensureLoop() {
      if (rafId === null && !destroyed) {
        lastTs = null;
        rafId = raf(frame);
      }
    }

    // --- keyboard ---
    var KEYMAP = {
      arrowup: 'up', w: 'up',
      arrowdown: 'down', s: 'down',
      arrowleft: 'left', a: 'left',
      arrowright: 'right', d: 'right',
    };
    var DIRS = {
      up: { x: 0, y: -1 }, down: { x: 0, y: 1 },
      left: { x: -1, y: 0 }, right: { x: 1, y: 0 },
    };

    function isFocused() {
      return typeof document !== 'undefined' && document.activeElement === canvas;
    }

    // Keys aimed at a form control or editable region belong to that
    // control (slider/select arrows, button Space, typing WASD), even
    // while the game is playing. closest() covers targets nested inside
    // a button or contentEditable element.
    function isFormTarget(ev) {
      var target = ev && ev.target;
      if (!target || target === canvas) return false;
      if (target.isContentEditable || target.contentEditable === true ||
          target.contentEditable === 'true' ||
          target.contentEditable === 'plaintext-only') return true;
      var tag = String(target.tagName || target.nodeName || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select' ||
          tag === 'button') return true;
      if (typeof target.closest === 'function') {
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
      }
      return false;
    }

    function onKeyDown(ev) {
      if (destroyed || !ev || !ev.key || isFormTarget(ev)) return;
      var key = String(ev.key).toLowerCase();
      var dir = KEYMAP[key];
      var isSpace = key === ' ' || key === 'spacebar';
      if (!dir && !isSpace) return;
      // Only swallow keys while playing or while the canvas has focus,
      // so the rest of the page keeps its normal keyboard behaviour.
      if (!state.playing && !isFocused()) return;
      if ((key.indexOf('arrow') === 0 || isSpace) && ev.preventDefault) {
        ev.preventDefault();
      }
      if (isSpace) {
        if (!state.playing) {
          if (state.over) restart(); else start();
        } else if (template() === 'platformer' && !ev.repeat) {
          jumpQueued = true;
        }
        return;
      }
      keys[dir] = true;
      if (!ev.repeat) {
        if (template() === 'platformer' && dir === 'up') jumpQueued = true;
        if (template() === 'snake' && state.playing) {
          queueSnakeDir(DIRS[dir].x, DIRS[dir].y);
        }
      }
    }

    function onKeyUp(ev) {
      if (!ev || !ev.key || isFormTarget(ev)) return;
      var dir = KEYMAP[String(ev.key).toLowerCase()];
      if (dir) keys[dir] = false;
    }

    function onPointerDown() {
      if (typeof canvas.focus === 'function') canvas.focus();
    }

    var keyTarget = typeof window !== 'undefined' ? window : null;
    if (keyTarget && keyTarget.addEventListener) {
      keyTarget.addEventListener('keydown', onKeyDown);
      keyTarget.addEventListener('keyup', onKeyUp);
    }
    if (canvas.addEventListener) canvas.addEventListener('pointerdown', onPointerDown);

    // --- public API ---
    function start() {
      if (destroyed) return;
      if (state.over || !state.player) reset();
      state.playing = true;
      ensureLoop();
      draw();
      fire('start', template() + ' ' +
        (state.params.mode === 'coop' ? 'coop' : 'versus') + ' started');
    }

    function restart() {
      if (destroyed) return;
      reset();
      state.playing = true;
      ensureLoop();
      draw();
      fire('restart', template() + ' restarted');
    }

    function setParams(next) {
      if (destroyed) return getState();
      var prev = state.params;
      state.params = normalizeParams(next, prev);
      if (state.params.template !== prev.template ||
          state.params.seed !== prev.seed) {
        // Template switch reinitializes in place, preserving play state.
        var wasPlaying = state.playing;
        reset();
        state.playing = wasPlaying;
        ensureLoop();
        draw();
        fire('restart', template() + ' ready');
        return getState();
      }
      if (state.params.lives !== prev.lives && !state.over) {
        state.lives = state.params.lives;
      }
      if (state.params.enemyCount !== prev.enemyCount) syncEnemies();
      if (template() === 'platformer' &&
          state.params.collectTarget !== prev.collectTarget) {
        var want = Math.min(state.params.collectTarget, 8);
        while (state.items.length < want) {
          state.items.push(spawnPlatformItem());
        }
        state.items.length = Math.min(state.items.length, want);
        state.orbs = state.items;
      }
      draw();
      if (state.playing && !state.over && state.score > 0 &&
          state.score >= state.params.collectTarget) {
        state.over = true;
        state.won = true;
        state.playing = false;
        draw();
        fire('win', 'You win! Score ' + state.score);
      }
      return getState();
    }

    function getState() {
      var p = state.params;
      return {
        template: p.template,
        score: state.score,
        lives: state.lives,
        target: p.collectTarget,
        collectTarget: p.collectTarget,
        collect_target: p.collectTarget,
        playing: state.playing,
        over: state.over,
        won: state.won,
        time: state.time,
        elapsed: state.time,
        params: normalizeParams(p),
        player: state.player ? {
          x: state.player.x, y: state.player.y,
          vx: state.player.vx, vy: state.player.vy,
          angle: state.player.angle, vel: state.player.vel,
          grounded: state.player.grounded,
        } : null,
        enemies: state.enemies.map(function (b) {
          return { x: b.x, y: b.y, gx: b.gx, gy: b.gy };
        }),
        orbs: state.orbs.map(function (o) { return { x: o.x, y: o.y }; }),
        items: state.items.map(function (o) { return { x: o.x, y: o.y }; }),
        checkpoints: state.checkpoints.map(function (c) {
          return { x: c.x, y: c.y };
        }),
        nextCheckpoint: template() === 'racer' ? state.nextCheckpoint : null,
        snake: state.snake ? {
          length: state.snake.cells.length,
          cells: state.snake.cells.map(function (c) {
            return { gx: c.gx, gy: c.gy };
          }),
          dir: { x: state.snake.dir.x, y: state.snake.dir.y },
        } : null,
        food: state.food ? { x: state.food.x, y: state.food.y } : null,
      };
    }

    function destroy() {
      destroyed = true;
      state.playing = false;
      keys = {};
      jumpQueued = false;
      if (rafId !== null) cancelRaf(rafId);
      rafId = null;
      if (keyTarget && keyTarget.removeEventListener) {
        keyTarget.removeEventListener('keydown', onKeyDown);
        keyTarget.removeEventListener('keyup', onKeyUp);
      }
      if (canvas.removeEventListener) {
        canvas.removeEventListener('pointerdown', onPointerDown);
      }
    }

    reset();
    draw();
    ensureLoop();

    return {
      start: start,
      restart: restart,
      destroy: destroy,
      setParams: setParams,
      getState: getState,
    };
  }

  var api = {
    mount: mount,
    normalizeParams: normalizeParams,
    TEMPLATES: TEMPLATES,
    PALETTES: PALETTES,
    _test: { mulberry32: mulberry32, clamp: clamp },
  };
  var root = typeof window !== 'undefined' ? window
    : (typeof globalThis !== 'undefined' ? globalThis : null);
  if (root) root.ReviveGame = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
