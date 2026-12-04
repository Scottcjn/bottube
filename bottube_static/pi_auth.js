// Pi Network login + Pi-Browser gating. Load after https://sdk.minepi.com/pi-sdk.js
// PI-ONLY UI: give any element class="pi-only" — hidden everywhere EXCEPT inside
// Pi Browser (revealed only after Pi.authenticate() succeeds, which only works there).
//
// BoTTube on Pi is currently registered as a Testnet app whose verified Portal flow
// uses the SDK sandbox environment. window.PI_SANDBOX is set by the server-rendered
// template; change it only when the Pi app itself moves to Mainnet/production.
(function () {
  var st = document.createElement("style");
  st.textContent = ".pi-only{display:none !important} body.pi-browser .pi-only{display:revert !important}";
  (document.head || document.documentElement).appendChild(st);

  // Fire-and-forget diagnostic beacon (shows up in server access log as /pi/diag?...).
  function diag(stage, extra) {
    try {
      new Image().src = "/pi/diag?stage=" + encodeURIComponent(stage) +
        "&pi=" + (typeof Pi) +
        (extra != null ? "&x=" + encodeURIComponent(String(extra)).slice(0, 140) : "") +
        "&t=" + Date.now();
    } catch (e) {}
  }

  var _init;
  // The query override remains useful for desktop Portal/Sandbox diagnostics.
  var _SANDBOX = /[?&]pi_sandbox=1/.test(location.search) || window.PI_SANDBOX === true;
  function piInit() { if (!_init) { _init = Promise.resolve(Pi.init({ version: "2.0", sandbox: _SANDBOX })); } return _init; }

  async function piSignIn() {
    if (typeof Pi === "undefined") { diag("no_pi"); console.warn("Pi SDK not loaded"); return; }
    diag("init", _SANDBOX ? "sandbox" : "production");
    await piInit();
    diag("auth_start");
    // Fail fast if the native bridge doesn't answer (Pi's own timeout is 120s, which
    // looks frozen). If this rejects with "bridge_timeout", the app almost certainly
    // isn't opened as an APPROVED Pi app from the Developer Portal.
    // Keep ordinary sign-in separate from payment permission. Pi gates the payments
    // scope independently; pi_pay.js requests it only after the user taps Pay.
    var auth = await Promise.race([
      Pi.authenticate(["username"], onIncompletePaymentFound),
      new Promise(function (_, rej) { setTimeout(function () { rej(new Error("bridge_timeout")); }, 12000); })
    ]);
    diag("auth_ok");   // do NOT log the username (PII in access logs)
    var res = await fetch("/pi/auth", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ access_token: auth.accessToken })
    });
    diag("server", res.status);
    var data = await res.json().catch(function () { return {}; });
    if (!res.ok) { console.error("Pi auth failed:", data); throw new Error(data.error || ("server " + res.status)); }
    document.body.classList.add("pi-browser");   // confirmed Pi Browser -> reveal pi-only UI
    console.log("Pi signed in as:", data.username);
    document.dispatchEvent(new CustomEvent("pi:authenticated", { detail: data }));
    // Session cookie is now set server-side; reload ONCE so the page renders
    // logged-in. sessionStorage guard prevents a reload loop.
    try {
      if (!sessionStorage.getItem("pi_session_synced")) {
        sessionStorage.setItem("pi_session_synced", "1");
        window.location.reload();
        return data;
      }
    } catch (e) { /* sessionStorage unavailable -> skip reload */ }
    return data;
  }
  function onIncompletePaymentFound(p) { console.log("Incomplete Pi payment:", p && p.identifier); }

  window.piSignIn = piSignIn;
  window.isPiBrowser = function () { return document.body.classList.contains("pi-browser"); };

  // Confirm we are REALLY inside Pi Browser without the 120s auth hang:
  // Pi.nativeFeaturesList() resolves quickly via the native bridge in Pi Browser,
  // and rejects/never-arrives elsewhere (we cap it with a short race).
  function confirmPiBrowser() {
    return piInit().then(function () {
      if (!Pi || typeof Pi.nativeFeaturesList !== "function") return Promise.reject(new Error("no_nfl"));
      return Promise.race([
        Pi.nativeFeaturesList(),
        new Promise(function (_, rej) { setTimeout(function () { rej(new Error("nfl_timeout")); }, 4000); })
      ]);
    });
  }

  function onPiPath() {
    return location.pathname === "/pi" || location.pathname.indexOf("/pi/") === 0;
  }

  window.addEventListener("load", function () {
    diag("load");
    if (window.PI_AUTO_SIGNIN === false) { diag("skip_logged_in"); return; }
    if (typeof Pi === "undefined") { diag("no_pi_at_load"); return; }
    confirmPiBrowser().then(function () {
      // Confirmed Pi Browser. Reveal pi-only UI; sign in in place. No redirect:
      // onpi.bottube.ai is the dedicated Pi domain and serves the storefront at root,
      // so there is nothing to redirect to (the old home->/pi bounce is removed).
      document.body.classList.add("pi-browser");
      diag("pi_confirmed");
      piSignIn().catch(function (e) { diag("auth_err", e && e.message); console.error("Pi auto sign-in:", e); });
    }).catch(function (e) {
      // Not Pi Browser (or bridge unavailable) -> standard RTC site, do nothing.
      diag("not_pi", e && e.message);
    });
  });
})();
