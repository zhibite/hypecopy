(function () {
  'use strict';

  function tickClock() {
    var el = document.getElementById('clock');
    if (!el) return;
    var d = new Date(Date.now() + 8 * 3600 * 1000);
    el.textContent = d.toISOString().slice(0, 19).replace('T', ' ');
  }
  tickClock();
  setInterval(tickClock, 1000);

  function bjTime(ts) {
    var d = new Date((Number(ts) + 8 * 3600) * 1000);
    return d.toISOString().slice(5, 16).replace('T', ' ');
  }

  function money(v) {
    var n = Number(v);
    if (!isFinite(n)) return '--';
    return '$' + n.toLocaleString('en-US', { maximumFractionDigits: 2, minimumFractionDigits: 2 });
  }

  function drawEquity() {
    var canvas = document.getElementById('equityChart');
    if (!canvas) return;
    var wrap = canvas.parentElement;
    var hours = Number(canvas.getAttribute('data-hours') || 48);
    fetch('/api/equity?hours=' + hours, { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        var rows = (data && data.rows) || [];
        if (rows.length < 2) {
          if (wrap) wrap.classList.add('empty');
          return;
        }
        if (wrap) wrap.classList.remove('empty');
        paint(canvas, rows);
      })
      .catch(function () {
        if (wrap) wrap.classList.add('empty');
      });
  }

  function paint(canvas, rows) {
    var dpr = window.devicePixelRatio || 1;
    var cssW = canvas.clientWidth || canvas.parentElement.clientWidth || 800;
    var cssH = 220;
    canvas.width = Math.floor(cssW * dpr);
    canvas.height = Math.floor(cssH * dpr);
    var ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);

    var padL = 64, padR = 14, padT = 14, padB = 26;
    var w = cssW - padL - padR, h = cssH - padT - padB;
    var vals = rows.map(function (r) { return Number(r.equity); });
    var min = Math.min.apply(null, vals), max = Math.max.apply(null, vals);
    if (!isFinite(min) || !isFinite(max)) return;
    if (max === min) { max += 1; min -= 1; }
    var pad = (max - min) * 0.12;
    min -= pad; max += pad;
    var firstTs = Number(rows[0].ts), lastTs = Number(rows[rows.length - 1].ts);
    var span = Math.max(1, lastTs - firstTs);

    function x(ts) { return padL + (Number(ts) - firstTs) / span * w; }
    function y(v) { return padT + (max - v) / (max - min) * h; }

    ctx.font = '11px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    ctx.fillStyle = '#6b7280';
    ctx.strokeStyle = '#1e1e3a';
    ctx.lineWidth = 1;
    for (var i = 0; i <= 4; i++) {
      var v = min + (max - min) * i / 4;
      var yy = y(v);
      ctx.beginPath();
      ctx.moveTo(padL, yy);
      ctx.lineTo(padL + w, yy);
      ctx.stroke();
      ctx.textAlign = 'right';
      ctx.textBaseline = 'middle';
      ctx.fillText(money(v), padL - 8, yy);
    }

    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    var ticks = Math.min(5, rows.length);
    for (var j = 0; j < ticks; j++) {
      var idx = Math.round(j * (rows.length - 1) / Math.max(1, ticks - 1));
      ctx.fillText(bjTime(rows[idx].ts), x(rows[idx].ts), padT + h + 8);
    }

    var grad = ctx.createLinearGradient(0, padT, 0, padT + h);
    grad.addColorStop(0, 'rgba(124, 58, 237, 0.28)');
    grad.addColorStop(1, 'rgba(124, 58, 237, 0.01)');
    ctx.beginPath();
    ctx.moveTo(x(rows[0].ts), padT + h);
    rows.forEach(function (r) { ctx.lineTo(x(r.ts), y(Number(r.equity))); });
    ctx.lineTo(x(rows[rows.length - 1].ts), padT + h);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    ctx.beginPath();
    rows.forEach(function (r, idx) {
      var px = x(r.ts), py = y(Number(r.equity));
      if (idx === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
    });
    ctx.strokeStyle = '#a78bfa';
    ctx.lineWidth = 2;
    ctx.lineJoin = 'round';
    ctx.stroke();

    var last = rows[rows.length - 1];
    var lx = x(last.ts), ly = y(Number(last.equity));
    ctx.beginPath();
    ctx.arc(lx, ly, 3.5, 0, Math.PI * 2);
    ctx.fillStyle = '#a78bfa';
    ctx.fill();
    ctx.fillStyle = '#e0e0e0';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'bottom';
    ctx.font = '12px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    ctx.fillText(money(last.equity), lx - 6, ly - 6);
  }

  var resizeTimer = null;
  window.addEventListener('resize', function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(drawEquity, 200);
  });

  drawEquity();
  setInterval(drawEquity, 60000);
})();
