/**
 * FOMO Desk data layer.
 *
 * Paper/sample mode loads `/data.json` (same origin, static file).
 * To point this UI at a real bus API later, set FOMO_DATA_CONFIG.dataUrl
 * to that endpoint (it should return the same JSON shape as data.json:
 * mode, balances, coins, positions, activity, plus an optional `brain` snapshot
 * from brain_export.py). This file never talks to a
 * wallet, exchange, or payment method.
 */
(function (global) {
  "use strict";

  var FALLBACK = {
    mode: "paper",
    source: "sample-fallback",
    label: "Paper mode — sample data",
    generated_at: "2026-11-26T11:20:00Z",
    balances: {
      cash: 872.5,
      cash_usd: 872.5,
      free_cash: 872.5,
      equity_usd: 1024.3,
      reserved_dip_usd: 0
    },
    coins: [],
    positions: [],
    activity: [],
    brain: null
  };

  global.FOMO_DATA_CONFIG = {
    mode: "paper",
    dataUrl: "/data.json"
  };

  function loadSample() {
    var url = (global.FOMO_DATA_CONFIG && global.FOMO_DATA_CONFIG.dataUrl) || "/data.json";
    return fetch(url, { cache: "no-store" })
      .then(function (res) {
        if (!res.ok) throw new Error("data " + res.status);
        return res.json();
      })
      .catch(function (err) {
        console.warn("FOMO data fetch failed, using fallback sample:", err);
        return FALLBACK;
      });
  }

  /* Local bridge (desk_bridge.py on 127.0.0.1:8787) serves /api/state from desk.db.
     On Netlify there is no /api, so we fall back to the static sample. */
  global.FomoData = {
    bridgeUrl: "/api/state",
    load: function () {
      return fetch("/api/state", { cache: "no-store" })
        .then(function (res) {
          if (!res.ok) throw new Error("no bridge " + res.status);
          return res.json();
        })
        .then(function (d) {
          if (!d || !d.bridge) throw new Error("not a bridge payload");
          return d;
        })
        .catch(function () { return loadSample(); });
    },
    post: function (path, body) {
      return fetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body)
      }).then(function (res) {
        return res.json().then(function (j) { j._http = res.status; return j; });
      });
    },
    legacyLoad: function () {
      var url = (global.FOMO_DATA_CONFIG && global.FOMO_DATA_CONFIG.dataUrl) || "/data.json";
      return fetch(url, { cache: "no-store" })
        .then(function (res) {
          if (!res.ok) throw new Error("data " + res.status);
          return res.json();
        })
        .catch(function (err) {
          console.warn("FOMO data fetch failed, using fallback sample:", err);
          return FALLBACK;
        });
    }
  };
})(window);
