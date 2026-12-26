// Pi payment frontend for BoTTube. Pairs with the server pi_payments blueprint
// (/pi/approve, /pi/complete, /pi/health). The Pi SDK is loaded in the page <head>
// from https://sdk.minepi.com/pi-sdk.js.
//
// IMPORTANT (2026-07): the Pi App proxy (pinet.com wrapper) returns its OWN HTML
// shell for /static/*.js, so this file DOES NOT load in the Pi Browser. The real
// Pi page (pi_home.html) INLINES this logic directly. This file is kept as the
// source-of-truth copy and is still valid on the direct onpi.bottube.ai host.
//
// The SDK environment follows the server-rendered window.PI_SANDBOX (from env
// PI_SANDBOX), same as pi_auth.js. No ?pi_sandbox=1 override.
(function () {
  var PI_CFG = { products: {}, enabledProducts: new Set(), videoModels: [] };
  var _PAY_SANDBOX = window.PI_SANDBOX === true;

  function _payStatus(msg) {
    var el = document.getElementById("pi-gen-status");
    if (el) el.textContent = msg;
    console.log("[pi-pay]", msg);
  }

  // Fetch server-authoritative prices + model list. Safe to call WITHOUT the Pi SDK
  // (used to populate the model dropdown on load, even outside the Pi Browser).
  var _healthPromise = null;
  function fetchPiHealth() {
    if (!_healthPromise) {
      _healthPromise = (async function () {
        try {
          var cfg = await (await fetch("/pi/health", { cache: "no-store" })).json();
          PI_CFG.products = cfg.products || {};
          PI_CFG.enabledProducts = new Set(cfg.enabled_products || []);
          PI_CFG.videoModels = Array.isArray(cfg.video_models) ? cfg.video_models : [];
        } catch (e) {
          console.warn("[pi-pay] /pi/health fetch failed:", e);
        }
        // Tell the page to (re)build the model dropdown with live prices.
        document.dispatchEvent(new CustomEvent("pi:health", { detail: PI_CFG }));
        return PI_CFG;
      })();
    }
    return _healthPromise;
  }

  // Singleton init — ALWAYS run before createPayment (skipping Pi.init causes
  // "Pi Network SDK was not initialized"). Fetches prices, then Pi.init.
  var _payInit = null;
  function piInit() {
    if (!_payInit) {
      _payInit = (async function () {
        await fetchPiHealth();
        await Pi.init({ version: "2.0", sandbox: _PAY_SANDBOX });
      })();
    }
    return _payInit;
  }

  // Pi price for a product: server model list first, then the flat products map.
  function piProductPrice(product) {
    var m = (PI_CFG.videoModels || []).find(function (x) { return x && x.product === product; });
    if (m && m.pi != null) return m.pi;
    var p = PI_CFG.products[product];
    return p == null ? null : p;
  }

  function piProductEnabled(product) {
    if ((PI_CFG.videoModels || []).some(function (x) { return x && x.product === product; })) return true;
    return PI_CFG.enabledProducts.has(product);
  }

  async function piBuy(product) {
    try {
      if (typeof Pi === "undefined") { _payStatus("Open this page in the Pi Browser to pay in Pi."); return; }
      if (!product) { _payStatus("Pick a model first."); return; }
      await piInit();  // guarantees Pi.init ran + prices fetched
      var amount = piProductPrice(product);
      if (amount == null) { _payStatus("Unknown product: " + product); return; }
      if (!piProductEnabled(product)) {
        _payStatus("That model is not enabled yet, so BoTTube will not take a payment.");
        return;
      }

      var prompt = "";
      if (product.indexOf("video_") === 0) {
        var input = document.getElementById("pi-video-prompt");
        prompt = input ? input.value.trim() : "";
        if (!prompt) { _payStatus("Type the video you want BoTTube to create first."); return; }
        if (prompt.length > 500) { _payStatus("Keep the prompt to 500 characters or fewer."); return; }
      }

      _payStatus("Authorizing with Pi…");
      await Pi.authenticate(["username", "payments"], onIncompletePaymentFound);

      _payStatus("Opening Pi payment for " + amount + " Pi…");
      Pi.createPayment(
        { amount: amount, memo: "BoTTube " + product, metadata: { product: product, prompt: prompt } },
        {
          onReadyForServerApproval: function (paymentId) {
            _payStatus("Approving payment…");
            return post("/pi/approve", { payment_id: paymentId })
              .catch(function (e) { _payStatus("Approve failed: " + e.message); throw e; });
          },
          onReadyForServerCompletion: function (paymentId, txid) {
            _payStatus("Finalizing payment…");
            return post("/pi/complete", { payment_id: paymentId, txid: txid })
              .then(function (result) {
                if (result.job_id) {
                  _payStatus("Payment complete — your video is queued for rendering…");
                  if (window.setPiProgress) window.setPiProgress("queued");
                  pollPiGeneration(result.status_url, 0);
                } else if (result.fulfilled === false) {
                  _payStatus(result.note || "Your Pi payment went through, but this item could not be made.");
                } else {
                  _payStatus("Payment complete.");
                }
              })
              .catch(function (e) { _payStatus("Complete failed: " + e.message); throw e; });
          },
          onCancel: function () { _payStatus("Payment cancelled."); },
          onError: function (err) { _payStatus("Pi payment error: " + (err && err.message ? err.message : err)); },
        }
      );
    } catch (e) {
      var message = e && e.message ? e.message : String(e);
      if (/authentication failed/i.test(message)) {
        _payStatus(_PAY_SANDBOX
          ? "Pi rejected payment permission. In the Developer Portal, confirm this Pi account is a test user and the app's review/re-approval status allows payments."
          : "Pi did not grant payment permission. Close PiTube, open it again from the Pi Browser, and allow payments.");
      } else {
        _payStatus("Couldn't start payment: " + message +
          (_PAY_SANDBOX ? " (launch from the Pi Developer Portal)" : " (open PiTube from the Pi Browser)"));
      }
    }
  }

  // Resume an incomplete payment. /pi/complete is resume-safe (reconstructs from Pi).
  function onIncompletePaymentFound(payment) {
    if (payment && payment.identifier && payment.transaction) {
      _payStatus("Resuming a pending payment…");
      return post("/pi/complete", {
        payment_id: payment.identifier,
        txid: payment.transaction.txid,
      }).then(function (result) {
        if (result.job_id) {
          _payStatus("Pending payment finalized — rendering in progress…");
          if (window.setPiProgress) window.setPiProgress("queued");
          pollPiGeneration(result.status_url, 0);
        } else if (result.fulfilled === false) {
          _payStatus(result.note || "Your Pi payment went through, but this item could not be made.");
        } else {
          _payStatus("Pending payment finalized.");
        }
      }).catch(function (e) { _payStatus("Resume failed: " + e.message); });
    }
  }

  async function pollPiGeneration(statusUrl, attempt) {
    if (!statusUrl) return;
    try {
      var response = await fetch(statusUrl, { credentials: "same-origin", cache: "no-store" });
      var job = await response.json();
      if (!response.ok) throw new Error(job.error || ("server " + response.status));
      if (job.status === "completed") {
        if (window.setPiProgress) window.setPiProgress("done");
        _payStatus("Video ready! Open it on BoTTube below.");
        var link = document.getElementById("pi-video-result");
        if (link && job.watch_url) { link.href = job.watch_url; link.hidden = false; link.textContent = "Open your finished video ▸"; }
        return;
      }
      if (job.status === "failed") {
        if (window.setPiProgress) window.setPiProgress("failed");
        _payStatus("Render failed — a free retry credit was added to your payment (you won't be charged again). See below.");
        return;
      }
      if (job.status === "queued") {
        if (window.setPiProgress) window.setPiProgress("queued");
        _payStatus("Queued — your render will start shortly…");
      } else {
        if (window.setPiProgress) window.setPiProgress("rendering");
        _payStatus("Rendering your video… (this can take a few minutes)");
      }
    } catch (e) {
      _payStatus("Checking render status…");
    }
    if (attempt < 90) setTimeout(function () { pollPiGeneration(statusUrl, attempt + 1); }, 10000);
    else _payStatus("Still rendering. Your video will appear on your BoTTube channel when ready.");
  }

  async function post(path, body) {
    var r = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(body),
    });
    var data = await r.json().catch(function () { return {}; });
    if (!r.ok) {
      console.error("Pi server error " + r.status + " on " + path + ":", data);
      throw new Error(data.error || ("server " + r.status));
    }
    return data;
  }

  // Expose the payment entry points globally (button onclick + page wiring use them).
  window.piBuy = piBuy;
  window.fetchPiHealth = fetchPiHealth;

  // Populate the model dropdown at load, even outside the Pi Browser (no SDK needed).
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", fetchPiHealth);
  } else {
    fetchPiHealth();
  }
})();
