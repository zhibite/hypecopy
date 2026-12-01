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

  // -- Scout: per-candidate simulated equity curve -------------------------
  function scoutRows() {
    var el = document.getElementById('scoutCurveData');
    if (!el) return [];
    try {
      var rows = JSON.parse(el.textContent || '[]');
      if (!Array.isArray(rows)) return [];
      return rows.filter(function (r) {
        return isFinite(Number(r.ts)) && isFinite(Number(r.equity));
      });
    } catch (e) {
      return [];
    }
  }

  function drawScout() {
    var canvas = document.getElementById('scoutChart');
    if (!canvas) return;
    var wrap = document.getElementById('scoutChartWrap');
    var tooltip = document.getElementById('scoutTooltip');
    var rows = scoutRows();
    if (rows.length < 2) {
      if (wrap) wrap.classList.add('empty');
      return;
    }
    if (wrap) wrap.classList.remove('empty');

    var dpr = window.devicePixelRatio || 1;
    var cssW = canvas.clientWidth || (wrap ? wrap.clientWidth : 800) || 800;
    var cssH = 260;
    canvas.width = Math.floor(cssW * dpr);
    canvas.height = Math.floor(cssH * dpr);
    var ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    var padL = 70, padR = 16, padT = 16, padB = 28;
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
    var hover = -1;

    function paint() {
      ctx.clearRect(0, 0, cssW, cssH);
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
      grad.addColorStop(0, 'rgba(167, 139, 250, 0.24)');
      grad.addColorStop(1, 'rgba(167, 139, 250, 0.01)');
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
      if (hover < 0) {
        ctx.beginPath();
        ctx.arc(lx, ly, 4, 0, Math.PI * 2);
        ctx.fillStyle = '#a78bfa';
        ctx.fill();
        ctx.strokeStyle = '#12122a';
        ctx.lineWidth = 2;
        ctx.stroke();
        ctx.fillStyle = '#e0e0e0';
        ctx.textAlign = 'right';
        ctx.textBaseline = 'bottom';
        ctx.font = '12px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
        ctx.fillText(money(last.equity), lx - 7, ly - 7);
      } else {
        var hr = rows[hover];
        var hx = x(hr.ts), hy = y(Number(hr.equity));
        ctx.strokeStyle = '#3f3f5f';
        ctx.lineWidth = 1;
        ctx.setLineDash([3, 4]);
        ctx.beginPath();
        ctx.moveTo(hx, padT);
        ctx.lineTo(hx, padT + h);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.beginPath();
        ctx.arc(hx, hy, 5, 0, Math.PI * 2);
        ctx.fillStyle = '#a78bfa';
        ctx.fill();
        ctx.strokeStyle = '#12122a';
        ctx.lineWidth = 2;
        ctx.stroke();
      }
    }

    function nearest(clientX) {
      var rect = canvas.getBoundingClientRect();
      var px = clientX - rect.left;
      var target = firstTs + (px - padL) / w * span;
      var best = 0, bestDist = Infinity;
      for (var i = 0; i < rows.length; i++) {
        var d = Math.abs(Number(rows[i].ts) - target);
        if (d < bestDist) { bestDist = d; best = i; }
      }
      return best;
    }

    canvas.onmousemove = function (ev) {
      hover = nearest(ev.clientX);
      paint();
      if (tooltip) {
        var row = rows[hover];
        var rect = canvas.getBoundingClientRect();
        var wrapRect = wrap.getBoundingClientRect();
        var left = ev.clientX - wrapRect.left + 14;
        var top = rect.top - wrapRect.top + y(Number(row.equity)) - 18;
        left = Math.max(8, Math.min(left, wrapRect.width - 150));
        top = Math.max(4, top);
        tooltip.innerHTML = '<b>' + bjTime(row.ts) + '</b><br>权益 ' + money(row.equity);
        tooltip.style.left = left + 'px';
        tooltip.style.top = top + 'px';
        tooltip.style.display = 'block';
      }
    };
    canvas.onmouseleave = function () {
      hover = -1;
      if (tooltip) tooltip.style.display = 'none';
      paint();
    };
    paint();
  }

  function pollScoutStatus() {
    var el = document.getElementById('scoutRunState');
    if (!el) return;
    var wasRunning = el.getAttribute('data-running') === '1';
    var startedMarker = window.location.search.indexOf('started=1') >= 0;
    var idleTicks = 0;
    var reloaded = false;

    function tick() {
      fetch('/api/scout/status', { credentials: 'same-origin' })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (data) {
          var st = (data && data.status) || {};
          var running = !!st.running;
          if (running) {
            wasRunning = true;
            idleTicks = 0;
            el.setAttribute('data-running', '1');
            el.className = 'pill warn';
            var txt = '运行中 ' + (st.done || 0) + '/' + (st.total || 0);
            if (st.current) txt += ' · ' + String(st.current).slice(0, 28);
            el.textContent = txt;
            return;
          }
          idleTicks += 1;
          // A run can finish between the redirect and the first poll.  Give
          // the started redirect two ticks to see "running", then reload so
          // the results table picks up what the background thread wrote.
          var grace = wasRunning ? 1 : (startedMarker ? 2 : 0);
          if ((wasRunning || startedMarker) && !reloaded && idleTicks >= grace) {
            reloaded = true;
            window.location.reload();
          }
        })
        .catch(function () {});
    }
    tick();
    setInterval(tick, 3000);
  }

  var resizeTimer = null;
  window.addEventListener('resize', function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () {
      drawEquity();
      drawScout();
    }, 200);
  });

  drawEquity();
  drawScout();
  pollScoutStatus();
  setInterval(drawEquity, 60000);
})();
