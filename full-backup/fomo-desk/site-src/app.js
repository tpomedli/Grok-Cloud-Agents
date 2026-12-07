/* FOMO Desk UI — paper/sample simulation only. No wallet, no payments. */
(function () {
  "use strict";

  var state = {
    data: null,
    selectedMint: null,
    quoteTimer: null,
    quoting: false,
    busy: false
  };

  function $(id) { return document.getElementById(id); }

  function money(n) {
    var v = Number(n);
    if (!isFinite(v)) return "—";
    return "$" + v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function px(n) {
    var v = Number(n);
    if (!isFinite(v)) return "—";
    if (v === 0) return "0";
    if (v >= 1) return v.toLocaleString("en-US", { maximumFractionDigits: 4 });
    return v.toFixed(6).replace(/0+$/, "").replace(/\.$/, "");
  }

  function qtyFmt(n) {
    var v = Number(n);
    if (!isFinite(v)) return "—";
    return v.toLocaleString("en-US", { maximumFractionDigits: 4 });
  }

  function shortMint(m) {
    if (!m || m.length < 12) return m || "—";
    return m.slice(0, 6) + "…" + m.slice(-4);
  }

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function nowCtLabel() {
    try {
      return new Date().toLocaleString("en-US", {
        timeZone: "America/Chicago",
        hour: "numeric",
        minute: "2-digit",
        hour12: true
      }) + " CT";
    } catch (e) {
      return new Date().toISOString();
    }
  }

  function setStatus(text, kind) {
    var el = $("status-bar");
    el.textContent = text;
    el.classList.remove("is-clicking", "is-bought", "is-skip");
    if (kind) el.classList.add("is-" + kind);
  }

  function findCoin(mint) {
    return (state.data.coins || []).find(function (c) { return c.mint === mint; }) || null;
  }

  function hasOpenPosition(mint) {
    return (state.data.positions || []).some(function (p) { return p.mint === mint; });
  }

  function pathMint() {
    var m = (location.pathname || "").match(/^\/coin\/([^/]+)\/?$/);
    if (!m) return null;
    try { return decodeURIComponent(m[1]); } catch (e) { return m[1]; }
  }

  function isCoinPage() {
    return document.body.classList.contains("is-coin-page") || !!pathMint();
  }

  function visiblePositions() {
    var rows = state.data.positions || [];
    if (state.pageMint) {
      rows = rows.filter(function (p) { return p.mint === state.pageMint; });
    }
    return rows;
  }

  function visibleActivity() {
    var items = state.data.activity || [];
    if (state.pageMint) {
      items = items.filter(function (a) { return a.mint === state.pageMint; });
    }
    return items;
  }

  function renderCoinPage() {
    if (!isCoinPage()) return;
    var mint = state.pageMint || pathMint();
    state.pageMint = mint;
    state.selectedMint = mint;
    var coin = findCoin(mint);
    var missing = $("coin-missing");
    var panel = $("coin-panel");
    var missMint = $("missing-mint");
    if (missMint) missMint.textContent = mint || "—";
    if (!coin) {
      if (missing) missing.hidden = false;
      if (panel) panel.hidden = true;
      document.title = "FOMO Desk — not in desk data";
      setStatus("not in desk data", "skip");
    } else {
      if (missing) missing.hidden = true;
      if (panel) panel.hidden = false;
      document.title = "FOMO Desk — " + (coin.symbol || "coin");
    }
    var priceEl = $("coin-price");
    var liqEl = $("coin-liquidity");
    if (priceEl) priceEl.textContent = coin ? px(coin.price_usd) : "—";
    if (liqEl) liqEl.textContent = coin ? money(coin.liquidity_usd) : "—";
    renderBuy();
  }

  /**
   * Executor re-checks + dip-entry rules (paper simulation of the spec).
   */
  function evaluate(coin, sizeUsd, freeCash) {
    var checks = [];
    var skip = null;

    var liqNow = Number(coin.liquidity_usd);
    var liqScan = Number(coin.scanner_liq_usd);
    var liqDrop = liqScan > 0 ? (liqScan - liqNow) / liqScan : 0;
    var liqOk = !(liqScan > 0 && liqDrop > 0.20);
    checks.push({
      ok: liqOk,
      label: liqOk
        ? "Liquidity vs Scanner: " + (liqDrop * 100).toFixed(1) + "% change"
        : "liquidity dropping"
    });
    if (!liqOk) skip = skip || "liquidity dropping";

    var price = Number(coin.price_usd);
    var analystPx = Number(coin.analyst_price_usd);
    var runUp = analystPx > 0 ? (price - analystPx) / analystPx : 0;
    var runOk = !(analystPx > 0 && runUp > 0.15);
    checks.push({
      ok: runOk,
      label: runOk
        ? "Price vs Analyst: " + (runUp * 100).toFixed(1) + "%"
        : "ran before the click"
    });
    if (!runOk) skip = skip || "ran before the click";

    var cashOk = Number(freeCash) >= Number(sizeUsd) && Number(sizeUsd) > 0;
    checks.push({
      ok: cashOk,
      label: cashOk ? "Free cash covers size" : "no free cash"
    });
    if (!cashOk) skip = skip || "no free cash";

    var tw = coin.tokenWarnings || {};
    var tradeOk = tw.selling !== false && tw.buying !== false;
    checks.push({
      ok: tradeOk,
      label: tradeOk ? "FOMO buying & selling on" : "FOMO: selling off"
    });
    if (!tradeOk) skip = skip || "FOMO: selling off";

    var devOk = !(Number(coin.creator_balance) < Number(coin.analyst_creator_balance));
    checks.push({
      ok: devOk,
      label: devOk ? "Creator balance unchanged" : "dev sold while we waited"
    });
    if (!devOk) skip = skip || "dev sold while we waited";

    var high10 = Number(coin.high10) || 0;
    var dipVsHigh = high10 > 0 ? (high10 - price) / high10 : 0;
    var crash = high10 > 0 && price < high10 * 0.65;
    var crashPct = Math.round(dipVsHigh * 100);
    checks.push({
      ok: !crash,
      label: crash ? ("crash -" + crashPct + "%") : "Not a crash vs high10"
    });
    if (crash) skip = skip || ("crash -" + crashPct + "%");

    var dip = high10 > 0 && price < high10 * 0.85;
    var sells = Number(coin.uniqueSells5m) || 0;
    var buys = Number(coin.uniqueBuys5m) || 0;
    var sellOk = buys <= 0 ? sells === 0 : sells <= 1.5 * buys;
    var dipOk = dip && sellOk;
    checks.push({
      ok: dipOk,
      label: dipOk
        ? ("Dip " + (dipVsHigh * 100).toFixed(1) + "% under high10, sells/buys ok")
        : "no dip"
    });
    if (!dipOk && !crash) skip = skip || "no dip";

    if (hasOpenPosition(coin.mint)) {
      checks.push({ ok: false, label: "Already have an open position (no 2nd buy)" });
      skip = skip || "already open";
    }

    return { checks: checks, skip: skip };
  }

  function previewState(coin) {
    var size = Number(coin.sizeUsd) || 0;
    var ev = evaluate(coin, size, state.data.balances.free_cash);
    return ev.skip ? ev.skip : "ready";
  }

  function renderBalances() {
    var b = state.data.balances;
    $("free-cash").textContent = money(b.free_cash);
    $("equity").textContent = money(b.equity_usd);
  }

  function renderCards() {
    var grid = $("coin-grid");
    if (!grid) return;
    grid.innerHTML = "";
    (state.data.coins || []).forEach(function (coin) {
      var preview = previewState(coin);
      var card = document.createElement("a");
      card.href = "/coin/" + encodeURIComponent(coin.mint);
      card.className = "coin-card" + (preview !== "ready" ? " is-blocked" : "") +
        (state.selectedMint === coin.mint ? " is-selected" : "");
      card.id = "coin-card-" + coin.mint;
      card.setAttribute("data-testid", "coin-card");
      card.setAttribute("data-mint", coin.mint);
      card.setAttribute("data-symbol", coin.symbol);
      card.setAttribute("aria-label", "Open " + coin.symbol + " coin page");
      var pct = Number(coin.pctOfCash);
      var pctLabel = isFinite(pct) ? pct.toFixed(1) + "%" : "—";
      card.innerHTML =
        '<div class="card-top">' +
          "<span class=\"card-symbol\">" + coin.symbol + "</span>" +
          "<span class=\"card-score\">Score " + (coin.score != null ? coin.score : "—") + "</span>" +
        "</div>" +
        "<code class=\"card-mint\" data-testid=\"card-contract-address\">" + coin.mint + "</code>" +
        "<dl class=\"card-metrics\">" +
          "<div><dt>Price</dt><dd>" + px(coin.price_usd) + "</dd></div>" +
          "<div><dt>Liquidity</dt><dd>" + money(coin.liquidity_usd) + "</dd></div>" +
          "<div><dt>Size (Brain)</dt><dd>" + money(coin.sizeUsd) + "</dd></div>" +
          "<div><dt>% of cash</dt><dd>" + pctLabel + "</dd></div>" +
        "</dl>" +
        "<div class=\"card-state\">" + (preview === "ready" ? "Ready for dip buy" : preview) + "</div>";
      grid.appendChild(card);
    });
    if (!(state.data.coins || []).length) {
      grid.innerHTML = '<p class="empty">' + (state.data.bridge ? "No Brain-locked orders waiting." : "No sample candidates.") + '</p>';
    }
  }

  function renderChecks(checks) {
    var ul = $("checks-list");
    ul.innerHTML = checks.map(function (c) {
      return "<li class=\"" + (c.ok ? "ok" : "fail") + "\">" +
        (c.ok ? "✓ " : "✗ ") + c.label + "</li>";
    }).join("");
  }

  function clearQuote() {
    $("quote-panel").classList.remove("is-ready", "is-bad");
    $("quote-amount-out").textContent = "Waiting for quote…";
    $("quote-price-impact").textContent = "—";
  }

  function computeQuote(coin, sizeUsd) {
    var price = Number(coin.price_usd);
    var liq = Number(coin.liquidity_usd) || 1;
    var size = Number(sizeUsd);
    if (!(price > 0) || !(size > 0)) return null;
    var impactPct = (size / liq) * 100;
    if (impactPct > 99) impactPct = 99;
    var amountOut = (size / price) * (1 - impactPct / 100);
    return { amountOut: amountOut, impactPct: impactPct, tooHigh: impactPct > 8 };
  }

  function scheduleQuote() {
    clearTimeout(state.quoteTimer);
    clearQuote();
    var coin = findCoin(state.selectedMint);
    if (!coin) return;
    var size = Number($("buy-amount-usd").value);
    if (!(size > 0)) return;
    state.quoting = true;
    $("quote-amount-out").textContent = "Fetching quote…";
    state.quoteTimer = setTimeout(function () {
      state.quoting = false;
      var q = computeQuote(coin, size);
      var panel = $("quote-panel");
      if (!q) {
        panel.classList.add("is-bad");
        $("quote-amount-out").textContent = "No quote";
        $("quote-price-impact").textContent = "—";
        return;
      }
      panel.classList.add(q.tooHigh ? "is-bad" : "is-ready");
      $("quote-amount-out").textContent = qtyFmt(q.amountOut) + " " + coin.symbol;
      $("quote-price-impact").textContent = q.impactPct.toFixed(2) + "%" +
        (q.tooHigh ? " (too high)" : "");
    }, 400);
  }

  function renderBuy() {
    var coin = findCoin(state.selectedMint);
    var btn = $("buy-button");
    if (!coin) {
      $("buy-symbol").textContent = "—";
      $("buy-score").textContent = "Score —";
      $("contract-address").textContent = state.pageMint || "—";
      if (state.pageMint) $("contract-address").setAttribute("data-mint", state.pageMint);
      $("buy-amount-usd").value = "";
      $("size-hint").textContent = state.pageMint ? "not in desk data" : "Select a coin on the Desk tab.";
      if (btn) {
        btn.textContent = "Buy";
        btn.setAttribute("aria-label", "Buy");
        btn.disabled = true;
      }
      renderChecks([]);
      clearQuote();
      return;
    }
    $("buy-symbol").textContent = coin.symbol;
    $("buy-score").textContent = "Score " + (coin.score != null ? coin.score : "—");
    $("contract-address").textContent = coin.mint;
    $("contract-address").setAttribute("data-mint", coin.mint);
    if (!state.busy) {
      $("buy-amount-usd").value = coin.sizeUsd != null ? String(coin.sizeUsd) : "";
    }
    var pct = Number(coin.pctOfCash);
    $("size-hint").textContent = "Size from Brain: " + money(coin.sizeUsd) +
      (isFinite(pct) ? " (" + pct.toFixed(1) + "% of cash)" : "");
    btn.textContent = "Buy (" + coin.symbol + ")";
    btn.setAttribute("aria-label", "Buy (" + coin.symbol + ")");
    btn.disabled = state.busy;
    var ev = evaluate(coin, Number($("buy-amount-usd").value || coin.sizeUsd), state.data.balances.free_cash);
    renderChecks(ev.checks);
    scheduleQuote();
  }

  function symId(sym) {
    return String(sym || "X").replace(/[^A-Za-z0-9_-]/g, "_");
  }

  function deskSettings() {
    var st = (state.data && state.data.settings) || {};
    return {
      firePct: Number(st.stop_fire_pct != null ? st.stop_fire_pct : 22),
      hardPct: Number(st.stop_pct != null ? st.stop_pct : 0.25) * 100,
      trailPct: Number(st.trail_pct != null ? st.trail_pct : 0.40) * 100,
      tpMult: Number(st.tp_multiple != null ? st.tp_multiple : 2.0)
    };
  }

  function stopLineFor(p) {
    if (p.stop_line != null && isFinite(Number(p.stop_line))) return Number(p.stop_line);
    var e = Number(p.entry);
    return isFinite(e) ? e * (1 - deskSettings().firePct / 100) : null;
  }

  function renderGuards() {
    var box = $("guard-cards");
    if (!box) return;
    var rows = visiblePositions();
    var cfg = deskSettings();
    if (!rows.length) { box.innerHTML = ""; return; }
    box.innerHTML = rows.map(function (p) {
      var sid = symId(p.symbol);
      var peak = Number(p.peak);
      var trail = isFinite(peak) ? peak * (1 - cfg.trailPct / 100) : null;
      var pending = p.queued_sell || (p.sell_pending ? { id: p.sell_pending, reason: "sell" } : null);
      var pnl = (p.pnl_pct != null && isFinite(Number(p.pnl_pct))) ? Number(p.pnl_pct) : null;
      return '<article class="guard-card' + (pending ? " is-exiting" : "") + '" data-testid="guard-card-' + sid +
        '" id="guard-card-' + sid + '" data-mint="' + p.mint + '">' +
        '<div class="guard-top"><span class="guard-title" data-testid="guard-title">' +
          (pending ? "Exiting" : "Guarding") + '</span>' +
          '<span class="guard-sym">' + p.symbol + '</span>' +
          (pnl != null ? '<span class="guard-pnl ' + (pnl < 0 ? "neg" : "pos") + '">' + (pnl >= 0 ? "+" : "") + pnl.toFixed(1) + '%</span>' : "") +
        '</div>' +
        '<div class="guard-pills">' +
          '<span class="pill pill-red" data-testid="pill-stop-' + sid + '">stop -' + Math.round(cfg.hardPct) + '%</span>' +
          '<span class="pill pill-red-soft" data-testid="pill-fire-' + sid + '">fires -' + Math.round(cfg.firePct) + '%</span>' +
          '<span class="pill pill-green" data-testid="pill-trail-' + sid + '">trail ' + Math.round(cfg.trailPct) + '%</span>' +
        '</div>' +
        '<div class="guard-lines"><span>Stop line ' + px(stopLineFor(p)) + '</span><span>Trail ' + px(trail) + '</span></div>' +
        (pending ? '<div class="guard-queued" data-testid="guard-queued-' + sid + '">Risk sell queued #' + pending.id +
          ' • ' + (pending.reason || "") + ' — click Sell 100%</div>' : "") +
        '</article>';
    }).join("");
  }

  function renderQueue() {
    var el = $("queue-strip");
    if (!el) return;
    var q = (state.data.queue || []);
    var risk = state.data.risk;
    var parts = [];
    if (state.data.bridge && risk) {
      if (risk.error) parts.push('<span class="q-bad">Risk guard: ' + risk.error + '</span>');
      else parts.push('<span class="' + ((risk.age_s > 60 || !risk.last_poll_ok) ? "q-bad" : "q-ok") +
        '" data-testid="risk-heartbeat">Risk guard ' + ((risk.age_s > 60) ? "STALE " : "") + Math.round(risk.age_s) + 's ago • ' +
        (risk.last_poll_ok ? "poll ok" : "poll error") + '</span>');
    }
    if (state.data.bridge && risk && risk.clicker) {
      var ck = risk.clicker;
      var ckBad = !ck.ok || ck.stale;
      parts.push('<span class="' + (ckBad ? "q-bad" : "q-ok") + '" data-testid="clicker-heartbeat">Risk clicker ' +
        (ck.stale ? "STALE " : "") + (ck.age_s != null ? Math.round(ck.age_s) + "s ago • " : "") + (ck.ok ? "ready" : (ck.error || "not ok")) + '</span>');
    }
    q.forEach(function (r) {
      parts.push('<span class="q-item" data-testid="queue-item" data-queue-id="' + r.id + '">#' + r.id + ' ' +
        r.kind + ' ' + (r.symbol || "") + ' ' + (r.pct || "") + '% • ' + (r.reason || "") + ' • ' + r.status + '</span>');
    });
    el.innerHTML = parts.join("");
  }

  function renderPositions() {
    var tbody = $("positions-body");
    var rows = visiblePositions();
    var cfg = deskSettings();
    renderGuards();
    renderQueue();
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="10" class="empty">No open positions.</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map(function (p) {
      var peak = Number(p.peak);
      var entry = Number(p.entry);
      var trail = isFinite(peak) ? peak * (1 - cfg.trailPct / 100) : null;
      var tp = isFinite(entry) ? entry * cfg.tpMult : null;
      var sid = symId(p.symbol);
      var locked = !!p.sell_pending;
      var busy = state.busy;
      return "<tr data-testid=\"position-row\" data-mint=\"" + p.mint + "\">" +
        "<td class=\"symbol\">" + p.symbol + "</td>" +
        "<td class=\"sell-cell\">" +
          "<button type=\"button\" class=\"sell-btn sell-50\" id=\"sell-50-" + sid + "\" data-testid=\"sell-50-" + sid +
            "\" data-mint=\"" + p.mint + "\" data-pct=\"50\" aria-label=\"Sell 50% " + p.symbol + "\"" +
            ((p.tp_done || locked || busy) ? " disabled" : "") + ">Sell 50%</button>" +
          "<button type=\"button\" class=\"sell-btn sell-100" + (locked ? " is-queued" : "") + "\" id=\"sell-100-" + sid +
            "\" data-testid=\"sell-100-" + sid + "\" data-mint=\"" + p.mint + "\" data-pct=\"100\"" +
            (locked ? " data-queue-id=\"" + p.sell_pending + "\"" : "") +
            " aria-label=\"Sell 100% " + p.symbol + "\"" + (busy ? " disabled" : "") + ">Sell 100%</button>" +
        "</td>" +
        "<td class=\"mint-cell\" title=\"" + p.mint + "\">" + shortMint(p.mint) + "</td>" +
        "<td>" + px(p.entry) + "</td>" +
        "<td>" + px(p.price) + "</td>" +
        "<td>" + px(p.high10) + "</td>" +
        "<td>" + px(p.peak) + "</td>" +
        "<td class=\"" + (p.tp_done ? "flag-yes" : "flag-no") + "\">" + (p.tp_done ? "yes" : "no") + "</td>" +
        "<td>" + px(trail) + " <span class=\"hint\">peak×" + (1 - cfg.trailPct / 100).toFixed(2) + "</span></td>" +
        "<td>" + px(tp) + " <span class=\"hint\">entry×" + cfg.tpMult.toFixed(1) + "</span></td>" +
        "</tr>";
    }).join("");
    Array.prototype.forEach.call(tbody.querySelectorAll(".sell-btn"), function (b) {
      b.addEventListener("click", function () {
        sellPosition(b.getAttribute("data-mint"), Number(b.getAttribute("data-pct")), b.getAttribute("data-queue-id"));
      });
    });
  }

  function findPosition(mint) {
    return (state.data.positions || []).find(function (p) { return p.mint === mint; }) || null;
  }

  function sellPosition(mint, pct, queueId) {
    if (state.busy) return;
    var p = findPosition(mint);
    if (!p) { setStatus("No open position", "skip"); return; }
    state.busy = true;
    renderPositions();
    setStatus("Clicking Sell " + pct + "% " + p.symbol + "...", "clicking");
    if (state.data.bridge) {
      var body = { mint: mint, pct: pct, actor: p.sell_pending ? "risk" : "manual" };
      if (queueId) body.queue_id = Number(queueId);
      FomoData.post("/api/sell", body).then(function (r) {
        state.busy = false;
        if (r && r.verified) setStatus("Sold • verified", "bought");
        else setStatus("Sell not verified: " + ((r && r.error) || "unknown"), "skip");
        return refresh();
      }).catch(function (e) {
        state.busy = false;
        setStatus("Sell not verified: " + e, "skip");
        renderPositions();
      });
      return;
    }
    /* Sample mode (Netlify): in-memory only, nothing is saved. */
    setTimeout(function () {
      var price = Number(p.price);
      var qty = Number(p.qty) * (pct / 100);
      var usd = isFinite(price) ? qty * price : 0;
      if (pct === 100) {
        state.data.positions = state.data.positions.filter(function (x) { return x.mint !== mint; });
      } else {
        p.qty = Number(p.qty) - qty;
        p.tp_done = true;
      }
      state.data.balances.free_cash = Number(state.data.balances.free_cash) + usd;
      addActivity({
        id: "x" + Date.now(), side: "sell", symbol: p.symbol, mint: mint,
        text: "Sold " + pct + "% " + p.symbol + " / Manual • " + nowCtLabel() + " / " + money(usd) + " (sample, not saved)",
        usd: usd, ts_ct: nowCtLabel(), actor: "Manual"
      });
      state.busy = false;
      setStatus("Sold • sample only (not saved)", "bought");
      renderBalances();
      renderPositions();
    }, 650);
  }

  function refresh() {
    return FomoData.load().then(function (data) {
      if (!data) return;
      state.data = data;
      if (!state.data.balances) state.data.balances = { free_cash: 0, equity_usd: 0 };
      renderBadge();
      renderBalances();
      renderCards();
      renderPositions();
      renderActivity();
      renderBrain();
      if (state.pageMint) {
        state.selectedMint = state.pageMint;
        if (!state.busy) renderCoinPage();
      } else {
        if (state.selectedMint && !findCoin(state.selectedMint)) state.selectedMint = null;
        if (!state.busy) renderBuy();
      }
    });
  }

  function renderBadge() {
    var b = $("paper-mode-badge");
    if (b) b.textContent = state.data.label || (state.data.bridge ? "Paper mode — desk.db" : "Paper mode — sample data");
  }

  function renderActivity() {
    var ol = $("activity-feed");
    if (!ol) return;
    var items = visibleActivity();
    if (!items.length) {
      ol.innerHTML = '<li class="empty">No activity yet.</li>';
      return;
    }
    ol.innerHTML = items.map(function (a) {
      var cls = a.side === "buy" ? "is-buy" : a.side === "sell" ? "is-sell" : "is-skip";
      return "<li class=\"" + cls + "\" data-testid=\"activity-item\" data-side=\"" + a.side + "\">" +
        "<span>" + a.text + "</span>" +
        "</li>";
    }).join("");
  }

  function renderBrain() {
    var root = $("brain");
    if (!root) return;
    var b = (state.data && state.data.brain) || null;
    if (!b) {
      root.innerHTML = '<p class="empty">No Brain export yet. Refresh the site data with <code>python3 /workspace/fomo-desk/brain_export.py</code>.</p>';
      return;
    }
    var cash = b.cash || {};
    var counts = b.counts || {};
    var flag = b.no_buys_tonight || {};
    var settings = b.settings || [];
    var decisions = b.decisions || [];
    var rules = b.rules || [];
    var skips = counts.top_skip_reasons || [];
    var gates = b.gates || {};
    var rq = gates.red_quiet || {};
    var les = gates.lessons || {};
    var gatesHtml = '<div class="brain-block" id="brain-gates"><h3>Market and lesson gates</h3>' +
      '<p class="brain-gate-note">These rules exist in settings but are <strong>inactive</strong> until a market regime source and a lessons source exist.</p>' +
      '<ul class="brain-gates">' +
        "<li><strong>Red / quiet market</strong> — " + esc(rq.reason || "inactive until a market regime source exists") +
          ". When on: red multiplies the ticket by " + esc(rq.red_size_mult || "0.5") +
          " and allows only " + esc(rq.red_max_positions || "1") +
          " open position or dip-wait; quiet allows only " + esc(rq.quiet_max_positions || "1") +
          ".</li>" +
        "<li><strong>Loss lessons</strong> — " + esc(les.reason || "inactive until a lessons source exists") +
          ". When on, a coin that an earlier loss lesson flags is skipped.</li>" +
      "</ul></div>";

    var flagHtml;
    if (flag.active) {
      flagHtml = '<div class="brain-stat is-stop"><span>New buys</span><strong>Blocked</strong><em>' +
        esc(flag.reason ? "no_buys_tonight • " + flag.reason : "no_buys_tonight") +
        (flag.set_at_ct ? " • " + flag.set_at_ct : "") + "</em></div>";
    } else if (flag.stale) {
      flagHtml = '<div class="brain-stat"><span>New buys</span><strong>Open</strong><em>Prior-night flag is stale, not blocking</em></div>';
    } else {
      flagHtml = '<div class="brain-stat"><span>New buys</span><strong>Open</strong><em>no_buys_tonight is off</em></div>';
    }

    var rulesHtml = rules.length
      ? "<ol class=\"brain-rules\">" + rules.map(function (r) { return "<li>" + esc(r) + "</li>"; }).join("") + "</ol>"
      : '<p class="empty">No rules exported.</p>';

    var skipHtml = skips.length
      ? '<ul class="brain-skip-reasons">' + skips.map(function (s) {
          return "<li>" + esc(s.reason) + " · " + esc(s.count) + "</li>";
        }).join("") + "</ul>"
      : '<p class="empty">No skips recorded.</p>';

    var settingsHtml = settings.length
      ? '<div class="table-wrap"><table class="brain-settings" data-testid="brain-settings"><thead><tr>' +
        "<th scope=\"col\">Key</th><th scope=\"col\">Value</th><th scope=\"col\">Description</th></tr></thead><tbody>" +
        settings.map(function (s) {
          return "<tr><td><code>" + esc(s.key) + "</code></td><td>" + esc(s.value) +
            "</td><td class=\"desc\">" + esc(s.description) + "</td></tr>";
        }).join("") + "</tbody></table></div>"
      : '<p class="empty">No Brain settings in desk.db.</p>';

    var rows = decisions.map(function (d) {
      var mintText = esc(d.mint_short || shortMint(d.mint));
      var mintCell = '<span title="' + esc(d.mint) + '">' + mintText + "</span>";
      var cap = d.capHit ? esc(d.capHit) : "—";
      var pct = (d.pctOfCash == null || d.skipped) ? "—" : Number(d.pctOfCash).toFixed(2) + "%";
      var size = money(d.sizeUsd);
      var cls = d.skipped ? "is-skip" : "is-sized";
      return '<tr class="' + cls + '" data-testid="brain-decision" data-mint="' + esc(d.mint) + '">' +
        "<td>" + esc(d.ts_ct || "—") + "</td>" +
        '<td class="symbol">' + esc(d.symbol || "—") + "</td>" +
        "<td>" + mintCell + "</td>" +
        "<td>" + (d.score == null ? "—" : esc(d.score)) + "</td>" +
        '<td class="size">' + size + "</td>" +
        "<td>" + pct + "</td>" +
        "<td>" + cap + "</td>" +
        '<td class="reason">' + esc(d.reason || "—") + "</td>" +
        "</tr>";
    }).join("");
    var table = decisions.length
      ? '<div class="table-wrap"><table class="brain-decisions" data-testid="brain-decisions"><thead><tr>' +
        "<th scope=\"col\">Time (CT)</th><th scope=\"col\">Symbol</th><th scope=\"col\">Mint</th>" +
        "<th scope=\"col\">Score</th><th scope=\"col\">Size</th><th scope=\"col\">% cash</th>" +
        "<th scope=\"col\">Cap hit</th><th scope=\"col\">Reason</th></tr></thead><tbody>" +
        rows + "</tbody></table></div>"
      : '<p class="empty">No Brain decisions yet.</p>';

    root.innerHTML =
      '<p class="brain-lede">Sizing only — Brain never picks a coin and never changes a size after Executor takes it. ' +
        "Figures below are a paper snapshot from desk.db, exported " + esc(b.generated_at_ct || "") +
        ". Mode " + esc(b.mode || "PAPER") + ". The Desk and Buy tabs still use sample data unless the local bridge is running.</p>" +
      '<div class="brain-stats" data-testid="brain-stats">' +
        '<div class="brain-stat"><span>Paper cash</span><strong>' + esc(cash.paper_cash_display || money(cash.paper_cash)) + "</strong></div>" +
        '<div class="brain-stat"><span>Dip-wait reserved</span><strong>' + esc(cash.reserved_dip_display || money(cash.reserved_dip_usd)) + "</strong></div>" +
        '<div class="brain-stat"><span>Free cash</span><strong>' + esc(cash.free_cash_display || money(cash.free_cash)) + "</strong></div>" +
        '<div class="brain-stat"><span>Sized / skipped</span><strong>' +
          esc((counts.sized || 0) + " / " + (counts.skipped || 0)) + "</strong><em>all logged</em></div>" +
        '<div class="brain-stat"><span>Tonight</span><strong>' +
          esc((counts.tonight_sized || 0) + " / " + (counts.tonight_skipped || 0)) + "</strong><em>sized / skipped</em></div>" +
        flagHtml +
      "</div>" +
      '<div class="brain-block" id="brain-rules"><h3>Sizing rules</h3>' + rulesHtml + "</div>" +
      gatesHtml +
      '<div class="brain-block" id="brain-skips"><h3>Top skip reasons</h3>' + skipHtml + "</div>" +
      '<div class="brain-block" id="brain-settings"><h3>Current settings</h3>' + settingsHtml + "</div>" +
      '<div class="brain-block" id="brain-decisions"><h3>Recent decisions</h3>' +
        '<p class="hint">Last ' + decisions.length + " of " + esc(counts.total || decisions.length) + " logged decisions.</p>" +
        table + "</div>";
  }

  function setTab(name) {

    var tabs = ["desk", "buy", "brain"];
    if (tabs.indexOf(name) < 0) name = "desk";
    tabs.forEach(function (tab) {
      var selected = tab === name;
      var btn = $("tab-" + tab);
      var panel = $("panel-" + tab);
      if (btn) btn.setAttribute("aria-selected", selected ? "true" : "false");
      if (panel) {
        panel.hidden = !selected;
        panel.classList.toggle("is-hidden", !selected);
      }
    });
    var heading = $("desk-heading");
    if (heading) {
      heading.textContent = name === "brain" ? "Brain" : name === "buy" ? "Buy" : "Candidates";
    }
    var shell = document.getElementById("main");
    if (shell) shell.classList.toggle("is-brain", name === "brain");
    var navDesk = $("nav-desk");
    var navBrain = $("nav-brain");
    if (navDesk) {
      if (name === "brain") navDesk.removeAttribute("aria-current");
      else navDesk.setAttribute("aria-current", "page");
    }
    if (navBrain) {
      if (name === "brain") navBrain.setAttribute("aria-current", "page");
      else navBrain.removeAttribute("aria-current");
    }
    try {
      var want = name === "brain" ? "#brain" : "";
      var cur = location.hash || "";
      if (want && cur !== "#brain") history.replaceState(null, "", "#brain");
      else if (!want && cur === "#brain") history.replaceState(null, "", location.pathname + location.search);
    } catch (e) {}
  }

  function selectCoin(mint, opts) {
    state.selectedMint = mint;
    renderCards();
    renderBuy();
    if (opts && opts.openBuy) setTab("buy");
  }

  function addActivity(entry) {
    state.data.activity = [entry].concat(state.data.activity || []);
    renderActivity();
  }

  function simulateBuy() {
    if (state.busy) return;
    var coin = findCoin(state.selectedMint);
    if (!coin) {
      setStatus("Select a coin on the Desk tab", "skip");
      return;
    }
    var size = Number($("buy-amount-usd").value);
    var ev = evaluate(coin, size, state.data.balances.free_cash);
    renderChecks(ev.checks);

    if (ev.skip) {
      setStatus(ev.skip, "skip");
      addActivity({
        id: "s" + Date.now(),
        side: "skip",
        symbol: coin.symbol,
        mint: coin.mint,
        text: "Skipped " + coin.symbol + " / Executor • " + nowCtLabel() + " / " + ev.skip,
        reason: ev.skip,
        ts_ct: nowCtLabel(),
        actor: "Executor"
      });
      return;
    }

    var q = computeQuote(coin, size);
    if (!q) {
      setStatus("quote timeout", "skip");
      return;
    }
    if (q.tooHigh) {
      setStatus("price impact too high", "skip");
      addActivity({
        id: "s" + Date.now(),
        side: "skip",
        symbol: coin.symbol,
        mint: coin.mint,
        text: "Skipped " + coin.symbol + " / Executor • " + nowCtLabel() + " / price impact too high",
        reason: "price impact too high",
        ts_ct: nowCtLabel(),
        actor: "Executor"
      });
      return;
    }

    state.busy = true;
    $("buy-button").disabled = true;
    setStatus("Clicking Buy...", "clicking");

    if (state.data.bridge) {
      FomoData.post("/api/buy", { mint: coin.mint, usd: size, symbol: coin.symbol }).then(function (r) {
        state.busy = false;
        if (r && r.verified) setStatus("Bought • verified", "bought");
        else setStatus("Buy not verified: " + ((r && r.error) || "unknown"), "skip");
        return refresh();
      }).catch(function (e) {
        state.busy = false;
        setStatus("Buy not verified: " + e, "skip");
      });
      return;
    }

    setTimeout(function () {
      var qty = q.amountOut;
      var free = Number(state.data.balances.free_cash);
      var pct = free > 0 ? (size / free) * 100 : 0;
      state.data.balances.free_cash = Math.max(0, free - size);
      state.data.balances.cash = state.data.balances.free_cash;
      state.data.balances.cash_usd = state.data.balances.free_cash;
      /* Equity is unchanged on a fill at market (cash -> token). */
      state.data.positions = [{
        symbol: coin.symbol,
        mint: coin.mint,
        pool: coin.pool,
        qty: qty,
        entry: Number(coin.price_usd),
        price: Number(coin.price_usd),
        high10: Number(coin.high10),
        peak: Number(coin.price_usd),
        tp_done: false,
        opened_at: new Date().toISOString(),
        sizeUsd: size,
        pctOfCash: pct
      }].concat(state.data.positions || []);

      var text = "Bought " + qtyFmt(qty) + " " + coin.symbol +
        " / Executor • " + nowCtLabel() + " / " + money(size) +
        " (" + pct.toFixed(1) + "% of cash)";
      addActivity({
        id: "b" + Date.now(),
        side: "buy",
        symbol: coin.symbol,
        mint: coin.mint,
        text: text,
        qty: qty,
        usd: size,
        pctOfCash: pct,
        ts_ct: nowCtLabel(),
        actor: "Executor"
      });

      state.busy = false;
      setStatus("Bought • sample only (not saved)", "bought");
      renderBalances();
      renderPositions();
      renderCards();
      renderBuy();
    }, 650);
  }

  function bind() {
    if ($("tab-desk")) $("tab-desk").addEventListener("click", function () { setTab("desk"); });
    if ($("tab-buy")) $("tab-buy").addEventListener("click", function () { setTab("buy"); });
    if ($("tab-brain")) $("tab-brain").addEventListener("click", function () { setTab("brain"); });
    window.addEventListener("hashchange", function () {
      if (location.hash === "#brain") setTab("brain");
    });
    if ($("buy-amount-usd")) $("buy-amount-usd").addEventListener("input", function () {
      var coin = findCoin(state.selectedMint);
      if (!coin) return;
      var ev = evaluate(coin, Number($("buy-amount-usd").value), state.data.balances.free_cash);
      renderChecks(ev.checks);
      scheduleQuote();
    });
    $("buy-button").addEventListener("click", simulateBuy);
    $("buy-form").addEventListener("submit", function (e) {
      e.preventDefault();
      simulateBuy();
    });
  }

  FomoData.load().then(function (data) {
    state.data = data || {};
    if (!state.data.balances) state.data.balances = { free_cash: 0, equity_usd: 0 };
    renderBadge();
    renderBalances();
    renderCards();
    renderPositions();
    renderActivity();
    renderBrain();
    bind();
    var mint = pathMint();
    if (mint) {
      state.pageMint = mint;
      state.selectedMint = mint;
      renderCoinPage();
    } else if (state.data.coins && state.data.coins.length) {
      state.selectedMint = state.data.coins[0].mint;
      renderCards();
      renderBuy();
    }
    if (!mint && location.hash === "#brain") setTab("brain");
    if (!mint) {
      setStatus(state.data.bridge ? "Ready • paper mode — desk.db" : "Ready • paper mode — sample data", null);
    }
    if (state.data.bridge) {
      setInterval(function () { if (!state.busy) refresh(); }, 5000);
    }
  });
})();
