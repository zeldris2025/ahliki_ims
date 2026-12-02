/* Ah Liki IMS: the moving pool light behind the menu (and the sign-in page).
   Draws water caustics into every <canvas class="water"> with a small WebGL shader.
   Colours come from the --water-* tokens in main.css. Half resolution, at most
   30 frames a second, stopped while the tab is hidden, while the canvas is off
   screen, when the viewer pauses it (remembered per browser) and under reduced
   motion, where it draws one still frame. Without WebGL the CSS gradient behind
   the canvas shows instead. */
(function () {
  'use strict';
  var canvases = document.querySelectorAll('canvas.water');
  if (!canvases.length) return;

  var reduce = window.matchMedia('(prefers-reduced-motion: reduce)');
  var KEY = 'ims.water.paused';
  var store = {
    get: function () { try { return localStorage.getItem(KEY) === '1'; } catch (e) { return false; } },
    set: function (v) { try { localStorage.setItem(KEY, v ? '1' : '0'); } catch (e) {} }
  };
  var paused = store.get();

  function hex(name, fallback) {
    var v = getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback;
    var m = /^#?([0-9a-f]{6})$/i.exec(v);
    var n = parseInt(m ? m[1] : fallback.slice(1), 16);
    return [(n >> 16 & 255) / 255, (n >> 8 & 255) / 255, (n & 255) / 255];
  }

  var VERT = 'attribute vec2 p; void main(){ gl_Position = vec4(p, 0.0, 1.0); }';
  var FRAG = [
    'precision mediump float;',
    'uniform vec2 uRes; uniform float uTime; uniform float uScale; uniform float uUnit;',
    'uniform vec3 uDeep; uniform vec3 uShade; uniform vec3 uLight;',
    /* A warped sine lattice: its zero lines bend into the bright net that light
       makes through a moving water surface. */
    'float net(vec2 p, float t) {',
    '  vec2 q = p;',
    '  for (int k = 0; k < 3; k++) {',
    '    float f = float(k);',
    '    q += vec2(sin(q.y * 1.3 + t * 0.8 + f * 1.7), cos(q.x * 1.1 - t * 0.6 + f * 2.3)) * 0.55;',
    '  }',
    '  return exp(-abs(sin(q.x) * sin(q.y)) * 12.0);',
    '}',
    'void main() {',
    '  vec2 uv = gl_FragCoord.xy / uUnit;',
    '  vec2 p = uv * uScale;',
    '  float t = uTime;',
    '  float b = net(p * 1.37 + 4.1, t * 1.21 + 2.0);',
    '  float a = net(p, t);',
    '  float c = clamp(a * 0.62 + b * 0.42, 0.0, 1.0);',
    '  float r = clamp(net(p + vec2(0.03, 0.0), t) * 0.62 + b * 0.42, 0.0, 1.0);',
    '  float l = clamp(net(p - vec2(0.03, 0.0), t) * 0.62 + b * 0.42, 0.0, 1.0);',
    '  vec3 col = mix(uDeep, uShade, smoothstep(0.0, 1.0, gl_FragCoord.y / uRes.y));',
    '  col = mix(col, uLight, c * 0.82);',
    '  col.r += (r - c) * 0.07;',
    '  col.b += (l - c) * 0.09;',
    '  gl_FragColor = vec4(col, 1.0);',
    '}'
  ].join('\n');

  var pools = [];

  function makePool(canvas) {
    var gl = canvas.getContext('webgl', { antialias: false, alpha: false, premultipliedAlpha: false, preserveDrawingBuffer: false });
    if (!gl) return null;
    function shader(type, src) {
      var s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s);
      return gl.getShaderParameter(s, gl.COMPILE_STATUS) ? s : null;
    }
    var vs = shader(gl.VERTEX_SHADER, VERT), fs = shader(gl.FRAGMENT_SHADER, FRAG);
    if (!vs || !fs) return null;
    var prog = gl.createProgram();
    gl.attachShader(prog, vs); gl.attachShader(prog, fs); gl.linkProgram(prog);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) return null;
    gl.useProgram(prog);
    var buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
    var loc = gl.getAttribLocation(prog, 'p');
    gl.enableVertexAttribArray(loc);
    gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
    var u = {
      res: gl.getUniformLocation(prog, 'uRes'), time: gl.getUniformLocation(prog, 'uTime'),
      scale: gl.getUniformLocation(prog, 'uScale'), unit: gl.getUniformLocation(prog, 'uUnit'), deep: gl.getUniformLocation(prog, 'uDeep'),
      shade: gl.getUniformLocation(prog, 'uShade'), light: gl.getUniformLocation(prog, 'uLight')
    };
    gl.uniform3fv(u.deep, hex('--water-deep', '#6fb2cf'));
    gl.uniform3fv(u.shade, hex('--water-shade', '#a9dbe8'));
    gl.uniform3fv(u.light, hex('--water-light', '#fdfcf6'));
    gl.uniform1f(u.scale, parseFloat(canvas.dataset.scale || '14'));

    var pool = { canvas: canvas, gl: gl, u: u, visible: true };
    pool.resize = function () {
      var dpr = Math.min(window.devicePixelRatio || 1, 2) * 0.5;
      var w = Math.max(1, Math.round(canvas.clientWidth * dpr));
      var h = Math.max(1, Math.round(canvas.clientHeight * dpr));
      if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; gl.viewport(0, 0, w, h); }
      gl.uniform2f(u.res, w, h);
      gl.uniform1f(u.unit, 500 * dpr); /* the lattice is measured in CSS pixels: 14 units per 500px */
    };
    pool.draw = function (seconds) {
      gl.uniform1f(u.time, seconds);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
    };
    return pool;
  }

  /* Wall-clock time, so the water carries on across page loads instead of restarting. */
  function now() { return (Date.now() % 1e7) / 1000 * 0.42; }

  function drawAll() { pools.forEach(function (p) { if (p.visible) p.draw(now()); }); }
  function running() { return !paused && !reduce.matches && !document.hidden; }

  var raf = 0, last = 0;
  function frame(ts) {
    raf = 0;
    if (!running()) return;
    if (ts - last >= 33) { last = ts; drawAll(); }
    raf = requestAnimationFrame(frame);
  }
  function update() {
    if (running()) { if (!raf) raf = requestAnimationFrame(frame); }
    else { if (raf) cancelAnimationFrame(raf); raf = 0; drawAll(); }
  }

  canvases.forEach(function (c) {
    var p = makePool(c);
    if (!p) return;
    p.resize();
    pools.push(p);
  });
  if (!pools.length) return;

  if ('ResizeObserver' in window) {
    var ro = new ResizeObserver(function () { pools.forEach(function (p) { p.resize(); p.draw(now()); }); });
    pools.forEach(function (p) { ro.observe(p.canvas); });
  }
  if ('IntersectionObserver' in window) {
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) {
        pools.forEach(function (p) { if (p.canvas === e.target) p.visible = e.isIntersecting; });
      });
      update();
    });
    pools.forEach(function (p) { io.observe(p.canvas); });
  }
  document.addEventListener('visibilitychange', update);
  if (reduce.addEventListener) reduce.addEventListener('change', update);

  /* The pause control: anything that moves for more than five seconds can be stopped. */
  document.querySelectorAll('#waterToggle, [data-water-toggle]').forEach(function (btn) {
    function label() {
      btn.setAttribute('aria-pressed', paused ? 'true' : 'false');
      var text = paused ? 'Play the moving water' : 'Pause the moving water';
      btn.setAttribute('aria-label', text); btn.title = text;
    }
    label();
    if (reduce.matches) btn.hidden = true;
    btn.addEventListener('click', function () { paused = !paused; store.set(paused); label(); update(); });
  });

  drawAll();
  update();
})();
