/**
 * End-to-End Frontend Maintenance Mode Tests
 * 1. Verifies JS syntax of maintenance.js, script.js, dazzle_api_client.js, admin/admin.js, checkout.html
 * 2. Verifies every storefront HTML file includes maintenance.js in <head> (before body renders)
 *    and admin HTML pages never include maintenance.js.
 * 3. Exercises Admin Panel UI (status ON/OFF, confirmation modal + cancel + save, error handling, mobile 320px-768px).
 * 4. Exercises Storefront maintenance overlay across customer pages (Home, Shop, Product Details,
 *    Offers, Cart, Wishlist, Checkout, Orders, Auth, About, Contact), zero content flash, automatic recovery
 *    when turned OFF (without clearing cache/localStorage), fail-open on unreachable backend, and
 *    preservation of Razorpay payment verification callbacks on checkout.html while ON.
 */

const assert = require("assert");
const fs = require("fs");
const http = require("http");
const path = require("path");
const vm = require("vm");
const { spawn } = require("child_process");

const FRONTEND_DIR = path.resolve(__dirname, "../../Dazzle_frontend");

const STOREFRONT_PAGES = [
  "index.html",
  "shop.html",
  "product-details.html",
  "offers.html",
  "cart.html",
  "wishlist.html",
  "checkout.html",
  "orders.html",
  "auth.html",
  "reset-password.html",
  "about.html",
  "contact.html",
  "faqs.html",
  "privacy-policy.html",
  "returns.html",
  "shipping.html",
  "terms.html",
];

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".png": "image/png",
  ".svg": "image/svg+xml",
  ".webp": "image/webp",
  ".ico": "image/x-icon",
};

function verifyStaticInclusionAndSyntax() {
  for (const jsRel of ["maintenance.js", "dazzle_api_client.js", "script.js", "analytics.js", path.join("admin", "admin.js"), path.join("admin", "auth.js")]) {
    const src = fs.readFileSync(path.join(FRONTEND_DIR, jsRel), "utf-8");
    new vm.Script(src, { filename: jsRel });
  }

  for (const page of STOREFRONT_PAGES) {
    const html = fs.readFileSync(path.join(FRONTEND_DIR, page), "utf-8");
    const headClose = html.toLowerCase().indexOf("</head>");
    assert(headClose !== -1, `Missing </head> in ${page}`);
    const headSection = html.slice(0, headClose);
    assert(/<script\s+src=["']maintenance\.js["']\s*><\/script>/i.test(headSection), `${page} missing <script src="maintenance.js"></script> in <head>`);

    const regex = /<script(\s[^>]*)?>([\s\S]*?)<\/script>/gi;
    let m;
    let i = 0;
    while ((m = regex.exec(html)) !== null) {
      const attrs = m[1] || "";
      if (m[2].trim() && !/\bsrc\s*=/i.test(attrs) && !/application\/ld\+json/i.test(attrs)) {
        new vm.Script(m[2], { filename: `${page}-inline-${++i}.js` });
      }
    }
  }

  const adminDir = path.join(FRONTEND_DIR, "admin");
  for (const fname of fs.readdirSync(adminDir)) {
    if (fname.endsWith(".html")) {
      const html = fs.readFileSync(path.join(adminDir, fname), "utf-8");
      assert(!/maintenance\.js/i.test(html), `Admin file admin/${fname} must NOT include customer maintenance.js`);
    }
  }
  console.log("PASS: JS syntax verified and <script src='maintenance.js'> confirmed in all 17 storefront pages");
}

function findChrome() {
  const candidates = [
    "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    "C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
    "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
    "C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe",
  ];
  return candidates.find((p) => fs.existsSync(p));
}

async function getFreePort() {
  return new Promise((resolve) => {
    const s = http.createServer();
    s.listen(0, "127.0.0.1", () => {
      const port = s.address().port;
      s.close(() => resolve(port));
    });
  });
}

class CDP {
  constructor(wsUrl) {
    this.ws = new WebSocket(wsUrl);
    this.id = 0;
    this.pending = new Map();
    this.ready = new Promise((resolve, reject) => {
      this.ws.onopen = resolve;
      this.ws.onerror = reject;
    });
    this.ws.onmessage = (evt) => {
      const msg = JSON.parse(evt.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(msg.error.message));
        else resolve(msg.result);
      }
    };
  }
  async send(method, params = {}) {
    await this.ready;
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  async eval(expr) {
    const res = await this.send("Runtime.evaluate", { expression: expr, awaitPromise: true, returnByValue: true });
    if (res.exceptionDetails) throw new Error(res.exceptionDetails.text + ": " + JSON.stringify(res.exceptionDetails));
    return res.result ? res.result.value : undefined;
  }
  close() {
    try { this.ws.close(); } catch (_) {}
  }
}

async function waitForWsEndpoint(port) {
  for (let i = 0; i < 40; i++) {
    try {
      const r = await fetch(`http://127.0.0.1:${port}/json/list`);
      if (r.ok) {
        const list = await r.json();
        const page = list.find((t) => t.type === "page");
        if (page && page.webSocketDebuggerUrl) return page.webSocketDebuggerUrl;
      }
    } catch (_) {}
    await new Promise((r) => setTimeout(r, 150));
  }
  throw new Error("Timed out waiting for headless browser DevTools endpoint");
}

async function waitUntil(cdp, jsCondition, label = "condition") {
  for (let i = 0; i < 40; i++) {
    const ok = await cdp.eval(`Boolean(${jsCondition})`).catch(() => false);
    if (ok) return;
    await new Promise((r) => setTimeout(r, 150));
  }
  throw new Error(`Timed out waiting for ${label}`);
}

const DEFAULT_MAINTENANCE_MESSAGE = {
  heading: "We\u2019re polishing things up!",
  description: "We\u2019re currently making a few improvements to bring you a better shopping experience.",
  additionalMessage: "Our website will be back shortly. Thank you for your patience and understanding.",
  closingText: "With love, Team Dazzle by Dua.",
};

function createServerState() {
  return {
    maintenanceMode: false,
    maintenanceTemplate: "default",
    maintenanceCustomMessage: null,
    failNextMaintenanceCheck: false,
    failNextMaintenanceUpdate: false,
    delayNextMaintenanceMs: 0,
    delayNextSettingsMs: 0,
    patchCalls: 0,
    unauthPatchBlocked: 0,
    settings: {
      siteName: "Dazzle by Dua",
      tagline: "Fine Jewellery",
      email: "contact@dazzlebydua.com",
      phone: "+91 63091 39498",
      address: "Luxury Arcade, Bandra West",
      currency: "₹",
      freeShippingThreshold: 2500,
      social: { instagram: "https://instagram.com/dazzle.by.dua", whatsapp: "https://wa.me/916309139498" },
    },
  };
}

function getMaintenanceResponse(state) {
  const useCustom = state.maintenanceTemplate === "custom" && state.maintenanceCustomMessage;
  return {
    maintenanceMode: state.maintenanceMode,
    maintenanceTemplate: useCustom ? "custom" : "default",
    maintenanceMessage: useCustom ? { ...state.maintenanceCustomMessage } : { ...DEFAULT_MAINTENANCE_MESSAGE },
    maintenanceCustomMessage: state.maintenanceCustomMessage ? { ...state.maintenanceCustomMessage } : null,
  };
}

function startServer(state) {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const cleanPath = (req.url || "/").split("?")[0];

      if (cleanPath === "/api/auth/csrf") {
        res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" });
        return res.end(JSON.stringify({ csrf_token: "test_csrf_tok" }));
      }
      if (cleanPath === "/api/auth/me") {
        res.writeHead(200, { "Content-Type": "application/json" });
        return res.end(JSON.stringify({ username: "admin", name: "Dua", role: "Master Administrator" }));
      }
      if (cleanPath === "/api/settings/maintenance") {
        if (req.method === "GET") {
          const sendMaintenance = () => {
            if (state.failNextMaintenanceCheck) {
              state.failNextMaintenanceCheck = false;
              res.writeHead(500, { "Content-Type": "application/json", "Cache-Control": "no-store" });
              return res.end(JSON.stringify({ detail: "Simulated backend outage" }));
            }
            res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0" });
            return res.end(JSON.stringify(getMaintenanceResponse(state)));
          };
          if (state.delayNextMaintenanceMs > 0) {
            const ms = state.delayNextMaintenanceMs;
            state.delayNextMaintenanceMs = 0;
            setTimeout(sendMaintenance, ms);
            return;
          }
          return sendMaintenance();
        }
        if (req.method === "PATCH" || req.method === "PUT") {
          let raw = "";
          req.on("data", (ch) => { raw += ch; });
          req.on("end", () => {
            if (state.failNextMaintenanceUpdate) {
              state.failNextMaintenanceUpdate = false;
              res.writeHead(500, { "Content-Type": "application/json" });
              return res.end(JSON.stringify({ detail: "Simulated database write error" }));
            }
            const parsed = JSON.parse(raw || "{}");
            state.patchCalls++;
            if (typeof parsed.maintenanceMode === "boolean") {
              state.maintenanceMode = parsed.maintenanceMode;
            }
            if (parsed.maintenanceCustomMessage && typeof parsed.maintenanceCustomMessage === "object") {
              state.maintenanceCustomMessage = {
                heading: String(parsed.maintenanceCustomMessage.heading || "").trim(),
                description: String(parsed.maintenanceCustomMessage.description || "").trim(),
                additionalMessage: String(parsed.maintenanceCustomMessage.additionalMessage || "").trim(),
                closingText: String(parsed.maintenanceCustomMessage.closingText || "").trim(),
              };
            }
            if (parsed.maintenanceTemplate === "custom") {
              if (!state.maintenanceCustomMessage || (!state.maintenanceCustomMessage.heading && !state.maintenanceCustomMessage.description)) {
                res.writeHead(400, { "Content-Type": "application/json" });
                return res.end(JSON.stringify({ detail: "No saved custom message yet." }));
              }
              state.maintenanceTemplate = "custom";
            } else if (parsed.maintenanceTemplate === "default") {
              state.maintenanceTemplate = "default";
            }
            res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" });
            return res.end(JSON.stringify(getMaintenanceResponse(state)));
          });
          return;
        }
      }
      if (cleanPath === "/api/settings") {
        const sendSettings = () => {
          res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0" });
          const m = getMaintenanceResponse(state);
          return res.end(JSON.stringify({
            ...state.settings,
            maintenanceMode: m.maintenanceMode,
            maintenanceTemplate: m.maintenanceTemplate,
            maintenanceCustomMessage: m.maintenanceCustomMessage,
          }));
        };
        if (state.delayNextSettingsMs > 0) {
          const ms = state.delayNextSettingsMs;
          state.delayNextSettingsMs = 0;
          setTimeout(sendSettings, ms);
          return;
        }
        return sendSettings();
      }
      if (cleanPath.startsWith("/api/")) {
        res.writeHead(200, { "Content-Type": "application/json" });
        if (cleanPath === "/api/products") {
          return res.end(JSON.stringify([
            { id: 1, name: "Flower Pendant Necklace", price: 4990, oldPrice: 6990, category: "necklaces", inStock: true, rating: 4.9, reviews: 12, img: "product_flower_necklace.jpg", badges: ["new"] },
          ]));
        }
        if (cleanPath === "/api/categories") return res.end(JSON.stringify([{ id: "necklaces", name: "Necklaces" }]));
        if (cleanPath === "/api/offers") return res.end(JSON.stringify({ coupons: [], combos: [] }));
        if (cleanPath === "/api/homepage") return res.end(JSON.stringify({}));
        if (cleanPath === "/api/navigation") return res.end(JSON.stringify({}));
        if (cleanPath === "/api/pages") return res.end(JSON.stringify({}));
        if (cleanPath === "/api/orders/razorpay/verify" || cleanPath === "/api/orders/razorpay/verify-payment") {
          return res.end(JSON.stringify({
            success: true,
            order: { id: "DBD-2026-TEST", customer: "Amina", total: 4990, paymentStatus: "Paid", paymentMethod: "UPI", items: [{ id: 1, name: "Flower Pendant Necklace", price: 4990, qty: 1 }] },
          }));
        }
        return res.end(JSON.stringify([]));
      }

      let rel = cleanPath === "/" ? "/index.html" : cleanPath;
      if (rel.endsWith("/")) rel += "index.html";
      const filePath = path.join(FRONTEND_DIR, rel.replace(/\//g, path.sep));
      if (!filePath.startsWith(FRONTEND_DIR) || !fs.existsSync(filePath) || fs.statSync(filePath).isDirectory()) {
        res.writeHead(404);
        return res.end("Not found");
      }
      const ext = path.extname(filePath).toLowerCase();
      res.writeHead(200, { "Content-Type": MIME[ext] || "application/octet-stream" });
      fs.createReadStream(filePath).pipe(res);
    });
    server.listen(0, "127.0.0.1", () => resolve(server));
  });
}

async function run() {
  verifyStaticInclusionAndSyntax();
  const chromePath = findChrome();
  assert(chromePath, "Chrome/Edge executable not found");

  const state = createServerState();
  const server = await startServer(state);
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  const debugPort = await getFreePort();
  const userDataDir = path.join(require("os").tmpdir(), "dazzle_maint_e2e_" + Date.now());

  const proc = spawn(chromePath, [
    "--headless=new",
    "--disable-gpu",
    `--remote-debugging-port=${debugPort}`,
    `--user-data-dir=${userDataDir}`,
    "--no-first-run",
    "--no-default-browser-check",
    "about:blank",
  ], { stdio: "ignore" });

  let cdp;
  try {
    const wsUrl = await waitForWsEndpoint(debugPort);
    cdp = new CDP(wsUrl);
    await cdp.send("Page.enable");
    await cdp.send("DOM.enable");
    await cdp.send("Runtime.enable");
    await cdp.send("Page.addScriptToEvaluateOnNewDocument", {
      source: `window.API_BASE_URL = ${JSON.stringify(baseUrl)};`,
    });

    // Seed admin session in origin storage first cleanly
    await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false });
    await cdp.send("Page.navigate", { url: `${baseUrl}/admin/login.html` });
    await waitUntil(cdp, "document.readyState === 'complete'", "admin login ready");
    await cdp.eval(`
      sessionStorage.setItem('dazzle_admin_session', JSON.stringify({ user: 'Dua', email: 'dua@dazzlebydua.com', role: 'Master Administrator', loginTime: new Date().toISOString() }));
      sessionStorage.setItem('dazzle_csrf_token', 'test_csrf_tok');
    `);

    // 1. Admin Panel UI test (Dashboard + Settings + Confirmation Modal + Error handling + Mobile)
    await cdp.send("Page.navigate", { url: `${baseUrl}/admin/index.html` });
    await waitUntil(cdp, "Boolean(document.getElementById('dash-maintenance-badge')) && typeof AdminApp !== 'undefined'", "admin dashboard");

    const initAdmin = await cdp.eval(`(() => ({
      dashBadge: document.getElementById('dash-maintenance-badge').textContent.trim(),
      settingsBadge: document.getElementById('settings-maintenance-badge').textContent.trim(),
      maintScreen: document.getElementById('dazzle-maintenance-screen'),
      dashChecked: document.getElementById('dash-maintenance-switch').checked,
    }))()`);
    assert.strictEqual(initAdmin.dashBadge, "OFF");
    assert.strictEqual(initAdmin.settingsBadge, "OFF");
    assert.strictEqual(initAdmin.maintScreen, null, "Admin Panel must NEVER be blocked by maintenance screen");
    assert.strictEqual(initAdmin.dashChecked, false);

    // Clicking Enable opens confirmation modal WITHOUT toggling server yet
    await cdp.eval(`document.getElementById('dash-maintenance-btn').click();`);
    const modalOpen = await cdp.eval(`document.getElementById('modal-maintenance-confirm').classList.contains('open')`);
    assert.strictEqual(modalOpen, true, "Confirmation modal must open before enabling Maintenance Mode");
    assert.strictEqual(state.maintenanceMode, false, "Backend must NOT change before confirmation");

    // Canceling closes modal cleanly without calling API
    await cdp.eval(`document.querySelector('#modal-maintenance-confirm .btn-outline').click();`);
    assert.strictEqual(state.patchCalls, 0);

    // Failed backend update shows error feedback & keeps OFF
    state.failNextMaintenanceUpdate = true;
    await cdp.eval(`document.getElementById('dash-maintenance-btn').click(); document.getElementById('maint-confirm-submit').click();`);
    await waitUntil(cdp, "!document.getElementById('modal-maintenance-confirm').classList.contains('open')", "modal close after error");
    const errRes = await cdp.eval(`(() => ({
      badge: document.getElementById('dash-maintenance-badge').textContent.trim(),
      fbClass: document.getElementById('dash-maintenance-feedback').className,
      fbText: document.getElementById('dash-maintenance-feedback').textContent.trim(),
    }))()`);
    assert.strictEqual(errRes.badge, "OFF");
    assert(errRes.fbClass.includes("is-error"), `Expected error feedback class, got ${errRes.fbClass}`);
    assert(errRes.fbText.length > 0);

    // Real confirm enables Maintenance Mode -> ON on Dashboard & Settings
    await cdp.eval(`AdminApp.navigateTo('settings'); document.getElementById('settings-maintenance-btn').click(); document.getElementById('maint-confirm-submit').click();`);
    await waitUntil(cdp, "document.getElementById('settings-maintenance-badge').textContent.trim() === 'ON'", "maintenance badge ON");
    const onAdmin = await cdp.eval(`(() => ({
      dashBadge: document.getElementById('dash-maintenance-badge').textContent.trim(),
      settingsBadge: document.getElementById('settings-maintenance-badge').textContent.trim(),
      dashTpl: document.getElementById('dash-maintenance-tpl-badge').textContent.trim(),
      settingsTpl: document.getElementById('settings-maintenance-tpl-badge').textContent.trim(),
      settingsChecked: document.getElementById('settings-maintenance-switch').checked,
      fbClass: document.getElementById('settings-maintenance-feedback').className,
      fbText: document.getElementById('settings-maintenance-feedback').textContent.trim(),
    }))()`);
    assert.strictEqual(state.maintenanceMode, true);
    assert.strictEqual(onAdmin.dashBadge, "ON");
    assert.strictEqual(onAdmin.settingsBadge, "ON");
    assert(onAdmin.dashTpl.includes("Default Template"));
    assert(onAdmin.settingsTpl.includes("Default Template"));
    assert.strictEqual(onAdmin.settingsChecked, true);
    assert(onAdmin.fbClass.includes("is-success"));
    assert(onAdmin.fbText.toLowerCase().includes("enabled"));

    // Check Preview modal for Default Template
    await cdp.eval(`document.getElementById('maint-preview-btn').click();`);
    await waitUntil(cdp, "document.getElementById('modal-maintenance-preview').classList.contains('open')", "default preview open");
    const defPrev = await cdp.eval(`(() => ({
      pill: document.getElementById('maint-preview-source-pill').textContent.trim(),
      cardText: document.getElementById('maint-preview-card').innerText,
    }))()`);
    assert(defPrev.pill.includes("Default Template"));
    assert(defPrev.cardText.includes("polishing things up"));
    await cdp.eval(`AdminApp.closeModal('modal-maintenance-preview');`);

    // Save Custom Message (including potential XSS string to confirm safe escaping via textContent)
    await cdp.eval(`
      window.__xssFired = false;
      document.getElementById('maint-custom-heading').value = 'Diwali Collection Refresh <img src=x onerror="window.__xssFired=true">';
      document.getElementById('maint-custom-desc').value = 'Preparing curated festive designs for our patrons.';
      document.getElementById('maint-custom-extra').value = 'Storefront reopens at 7 PM IST.';
      document.getElementById('maint-custom-closing').value = 'With elegance, Dua & Team.';
      document.getElementById('maint-preview-custom-btn').click();
    `);
    await waitUntil(cdp, "document.getElementById('modal-maintenance-preview').classList.contains('open')", "custom draft preview open");
    const draftPrev = await cdp.eval(`({
      xss: window.__xssFired,
      text: document.getElementById('maint-preview-card').innerText,
      imgCount: document.getElementById('maint-preview-card').querySelectorAll('img').length,
    })`);
    assert.strictEqual(draftPrev.xss, false, "Custom draft preview executed injected HTML/JS!");
    assert.strictEqual(draftPrev.imgCount, 0, "Custom text must not be parsed as HTML tags");
    assert(draftPrev.text.includes("Diwali Collection Refresh") && draftPrev.text.includes("Dua & Team."));
    await cdp.eval(`AdminApp.closeModal('modal-maintenance-preview'); document.getElementById('maint-save-custom-btn').click();`);
    await waitUntil(cdp, "document.getElementById('settings-maintenance-tpl-badge').textContent.includes('Custom Message')", "custom template selected after save");
    assert.strictEqual(state.maintenanceTemplate, "custom");
    assert(state.maintenanceCustomMessage && state.maintenanceCustomMessage.heading.includes("Diwali Collection Refresh"));

    // Restore Default Template -> built-in becomes active while custom message remains saved
    await cdp.eval(`document.getElementById('maint-restore-default-btn').click();`);
    await waitUntil(cdp, "document.getElementById('settings-maintenance-tpl-badge').textContent.includes('Default Template')", "restored default template");
    assert.strictEqual(state.maintenanceTemplate, "default");
    assert(state.maintenanceCustomMessage && state.maintenanceCustomMessage.heading.includes("Diwali Collection Refresh"), "Saved custom message must NOT be wiped when restoring Default Template");

    // Disable OFF, re-enable ON, switch back to saved Custom Message -> reuses saved custom message without re-entering
    await cdp.eval(`document.getElementById('settings-maintenance-btn').click(); document.getElementById('maint-confirm-submit').click();`);
    await waitUntil(cdp, "document.getElementById('settings-maintenance-badge').textContent.trim() === 'OFF'", "off before reuse test");
    await cdp.eval(`document.getElementById('settings-maintenance-btn').click(); document.getElementById('maint-confirm-submit').click();`);
    await waitUntil(cdp, "document.getElementById('settings-maintenance-badge').textContent.trim() === 'ON'", "on for reuse test");
    await cdp.eval(`document.getElementById('maint-tpl-custom-btn').click();`);
    await waitUntil(cdp, "document.getElementById('settings-maintenance-tpl-badge').textContent.includes('Custom Message')", "reused saved custom message");
    assert.strictEqual(state.maintenanceTemplate, "custom");

    // Storefront displays custom message & escapes raw HTML safely on shop.html
    await cdp.send("Page.navigate", { url: `${baseUrl}/shop.html` });
    await waitUntil(cdp, "Boolean(document.getElementById('dazzle-maintenance-screen')) && Boolean(document.querySelector('#dazzle-maintenance-screen .dm-logo')?.complete)", "custom maintenance screen and logo on shop");
    const customFront = await cdp.eval(`(() => {
      const scr = document.getElementById('dazzle-maintenance-screen');
      const card = scr.querySelector('.dm-card');
      const logo = scr.querySelector('img.dm-logo');
      const contact = scr.querySelector('.dm-contact');
      const contactLbl = scr.querySelector('.dm-contact-label');
      const igLink = scr.querySelector('a.dm-ig-link');
      const igIcon = scr.querySelector('a.dm-ig-link svg.dm-ig-icon');
      const title = scr.querySelector('.dm-title');
      const logoR = logo ? logo.getBoundingClientRect() : null;
      const contactR = contact ? contact.getBoundingClientRect() : null;
      const igR = igLink ? igLink.getBoundingClientRect() : null;
      const cardR = card ? card.getBoundingClientRect() : null;
      const titleR = title ? title.getBoundingClientRect() : null;
      return {
        xss: window.__xssFired || false,
        imgCount: scr.querySelectorAll('img').length,
        logoSrcAttr: logo ? logo.getAttribute('src') : null,
        logoComplete: logo ? Boolean(logo.complete && logo.naturalWidth > 0) : false,
        logoNaturalRatio: logo && logo.naturalHeight ? (logo.naturalWidth / logo.naturalHeight) : 0,
        logoRenderedRatio: logoR && logoR.height ? (logoR.width / logoR.height) : 0,
        logoObjectFit: logo ? getComputedStyle(logo).objectFit : '',
        logoCentered: (logoR && cardR) ? Math.abs((logoR.left + logoR.width / 2) - (cardR.left + cardR.width / 2)) <= 2 : false,
        logoAboveTitle: (logoR && titleR) ? (logoR.bottom <= titleR.top + 1) : false,
        contactLabelText: contactLbl ? contactLbl.textContent.trim() : '',
        igHref: igLink ? igLink.getAttribute('href') : '',
        igTarget: igLink ? igLink.getAttribute('target') : '',
        igRel: igLink ? igLink.getAttribute('rel') : '',
        igText: igLink ? igLink.textContent.trim() : '',
        hasIgIcon: Boolean(igIcon),
        contactBelowLogo: (contactR && logoR) ? (contactR.top >= logoR.bottom - 1) : false,
        contactAboveTitle: (contactR && titleR) ? (contactR.bottom <= titleR.top + 1) : false,
        igCentered: (igR && cardR) ? Math.abs((igR.left + igR.width / 2) - (cardR.left + cardR.width / 2)) <= 2 : false,
        ornamentCount: scr.querySelectorAll('.dm-ornament').length,
        brandCount: scr.querySelectorAll('.dm-brand').length,
        text: scr.innerText,
      };
    })()`);
    assert.strictEqual(customFront.xss, false, "Storefront executed injected HTML in custom maintenance message!");
    assert.strictEqual(customFront.imgCount, 1, "Expected single reused logo.png on Custom template");
    assert.strictEqual(customFront.logoSrcAttr, "logo.png");
    assert.strictEqual(customFront.logoComplete, true, "Logo failed to load cleanly on Custom template");
    assert.strictEqual(customFront.logoObjectFit, "contain");
    assert.strictEqual(customFront.logoCentered, true, "Logo must be horizontally centered");
    assert.strictEqual(customFront.logoAboveTitle, true, "Logo must appear at top above heading");
    assert.strictEqual(customFront.contactLabelText, "For any queries, reach out to us");
    assert.strictEqual(customFront.igHref, "https://www.instagram.com/dazzle.by.dua/");
    assert.strictEqual(customFront.igTarget, "_blank");
    assert(customFront.igRel.includes("noopener") && customFront.igRel.includes("noreferrer"));
    assert.strictEqual(customFront.igText, "@dazzle.by.dua");
    assert.strictEqual(customFront.hasIgIcon, true, "Instagram icon missing on Custom template");
    assert.strictEqual(customFront.contactBelowLogo, true, "Contact section must appear below logo");
    assert.strictEqual(customFront.contactAboveTitle, true, "Contact section must appear above heading");
    assert.strictEqual(customFront.igCentered, true, "Instagram link must be centered on Custom template");
    assert(Math.abs(customFront.logoRenderedRatio - customFront.logoNaturalRatio) <= 0.1, "Logo aspect ratio distorted");
    assert.strictEqual(customFront.ornamentCount, 0);
    assert.strictEqual(customFront.brandCount, 0);
    assert(customFront.text.includes("Diwali Collection Refresh") && customFront.text.includes("7 PM IST") && customFront.text.includes("With elegance, Dua & Team."));

    // Restore built-in Default Template from Admin and re-test all 17 pages cleanly
    await cdp.send("Page.navigate", { url: `${baseUrl}/admin/index.html` });
    await waitUntil(cdp, "Boolean(document.getElementById('maint-restore-default-btn'))", "admin ready to restore default");
    await cdp.eval(`AdminApp.navigateTo('settings'); document.getElementById('maint-restore-default-btn').click();`);
    await waitUntil(cdp, "document.getElementById('settings-maintenance-tpl-badge').textContent.includes('Default Template')", "default template restored for page sweep");
    console.log("PASS: Template management (Save Custom, Preview, XSS safety, Switch, Reuse across OFF/ON, Restore Default preserving custom text)");

    // Check Admin Panel mobile responsiveness with Maintenance ON
    for (const w of [320, 375, 425, 768]) {
      await cdp.send("Emulation.setDeviceMetricsOverride", { width: w, height: 800, deviceScaleFactor: 2, mobile: w < 768 });
      const admMob = await cdp.eval(`document.documentElement.scrollWidth <= window.innerWidth + 1`);
      assert.strictEqual(admMob, true, `Admin Settings overflowed at ${w}px`);
    }
    console.log("PASS: Admin Panel UI (OFF/ON badges, confirm+cancel modal, error feedback, responsive 320-768px)");

    // 2. Customer Storefront Pages Coverage while Maintenance Mode is ON
    await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false });
    const pagesToVisit = [
      "index.html",
      "shop.html",
      "product-details.html?id=1",
      "offers.html",
      "cart.html",
      "wishlist.html",
      "checkout.html",
      "orders.html",
      "auth.html",
      "reset-password.html",
      "about.html",
      "contact.html",
      "faqs.html",
      "privacy-policy.html",
      "returns.html",
      "shipping.html",
      "terms.html",
    ];
    for (const rel of pagesToVisit) {
      await cdp.send("Page.navigate", { url: `${baseUrl}/${rel}` });
      await waitUntil(cdp, "Boolean(document.getElementById('dazzle-maintenance-screen')) && Boolean(document.querySelector('#dazzle-maintenance-screen img.dm-logo')?.complete)", `maintenance screen and logo on ${rel}`);
      const pageState = await cdp.eval(`(() => {
        const scr = document.getElementById('dazzle-maintenance-screen');
        const nav = document.querySelector('nav.navbar');
        const canon = document.querySelector('link[rel="canonical"]');
        const logo = scr ? scr.querySelector('img.dm-logo') : null;
        const contact = scr ? scr.querySelector('.dm-contact') : null;
        const contactLbl = scr ? scr.querySelector('.dm-contact-label') : null;
        const igLink = scr ? scr.querySelector('a.dm-ig-link') : null;
        const igIcon = scr ? scr.querySelector('a.dm-ig-link svg.dm-ig-icon') : null;
        const card = scr ? scr.querySelector('.dm-card') : null;
        const titleEl = scr ? scr.querySelector('.dm-title') : null;
        const logoR = logo ? logo.getBoundingClientRect() : null;
        const contactR = contact ? contact.getBoundingClientRect() : null;
        const igR = igLink ? igLink.getBoundingClientRect() : null;
        const cardR = card ? card.getBoundingClientRect() : null;
        const titleR = titleEl ? titleEl.getBoundingClientRect() : null;
        return {
          hasActiveClass: document.documentElement.classList.contains('dazzle-maint-active'),
          screenVisible: scr && getComputedStyle(scr).display !== 'none',
          navDisplay: nav ? getComputedStyle(nav).display : 'none',
          imgCount: scr ? scr.querySelectorAll('img').length : 0,
          logoSrcAttr: logo ? logo.getAttribute('src') : null,
          logoLoaded: logo ? Boolean(logo.complete && logo.naturalWidth > 0) : false,
          logoObjectFit: logo ? getComputedStyle(logo).objectFit : '',
          logoWidth: logoR ? Math.round(logoR.width) : 0,
          logoCentered: (logoR && cardR) ? Math.abs((logoR.left + logoR.width / 2) - (cardR.left + cardR.width / 2)) <= 2 : false,
          logoAboveTitle: (logoR && titleR) ? (logoR.bottom <= titleR.top + 1) : false,
          contactLabelText: contactLbl ? contactLbl.textContent.trim() : '',
          igHref: igLink ? igLink.getAttribute('href') : '',
          igTarget: igLink ? igLink.getAttribute('target') : '',
          igRel: igLink ? igLink.getAttribute('rel') : '',
          igText: igLink ? igLink.textContent.trim() : '',
          hasIgIcon: Boolean(igIcon),
          contactBelowLogo: (contactR && logoR) ? (contactR.top >= logoR.bottom - 1) : false,
          contactAboveTitle: (contactR && titleR) ? (contactR.bottom <= titleR.top + 1) : false,
          igCentered: (igR && cardR) ? Math.abs((igR.left + igR.width / 2) - (cardR.left + cardR.width / 2)) <= 2 : false,
          ornamentCount: scr ? scr.querySelectorAll('.dm-ornament').length : 0,
          brandCount: scr ? scr.querySelectorAll('.dm-brand').length : 0,
          text: scr ? scr.innerText : '',
          title: document.title,
          canonical: canon ? canon.getAttribute('href') : null,
          bg: getComputedStyle(document.body).backgroundColor,
        };
      })()`);
      assert.strictEqual(pageState.hasActiveClass, true, `Missing dazzle-maint-active on ${rel}`);
      assert.strictEqual(pageState.screenVisible, true, `Maintenance screen hidden on ${rel}`);
      assert.strictEqual(pageState.navDisplay, "none", `Normal navbar still visible during maintenance on ${rel}`);
      assert.strictEqual(pageState.imgCount, 1, `Expected reused logo.png on ${rel}`);
      assert.strictEqual(pageState.logoSrcAttr, "logo.png");
      assert.strictEqual(pageState.logoLoaded, true, `logo.png failed to load on ${rel}`);
      assert.strictEqual(pageState.logoObjectFit, "contain", `logo.png object-fit must be contain on ${rel}`);
      assert.strictEqual(pageState.logoCentered, true, `logo.png must be centered on ${rel}`);
      assert.strictEqual(pageState.logoAboveTitle, true, `logo.png must be at top above heading on ${rel}`);
      assert.strictEqual(pageState.contactLabelText, "For any queries, reach out to us", `Missing contact text on ${rel}`);
      assert.strictEqual(pageState.igHref, "https://www.instagram.com/dazzle.by.dua/");
      assert.strictEqual(pageState.igTarget, "_blank");
      assert(pageState.igRel.includes("noopener") && pageState.igRel.includes("noreferrer"));
      assert.strictEqual(pageState.igText, "@dazzle.by.dua");
      assert.strictEqual(pageState.hasIgIcon, true, `Missing Instagram icon on ${rel}`);
      assert.strictEqual(pageState.contactBelowLogo, true, `Contact block must be below logo on ${rel}`);
      assert.strictEqual(pageState.contactAboveTitle, true, `Contact block must be above heading on ${rel}`);
      assert.strictEqual(pageState.igCentered, true, `Instagram handle must be centered on ${rel}`);
      assert(pageState.logoWidth >= 44 && pageState.logoWidth <= 110, `Unexpected desktop logo size ${pageState.logoWidth}px on ${rel}`);
      assert.strictEqual(pageState.ornamentCount, 0, `Star emblem (.dm-ornament) must remain removed on ${rel}`);
      assert.strictEqual(pageState.brandCount, 0, `Top brand header (.dm-brand) must remain removed on ${rel}`);
      assert(!pageState.title.startsWith("Maintenance"), `Original document.title must be preserved on ${rel}, got: ${pageState.title}`);
      assert(pageState.title.includes("Dazzle by Dua"), `Expected original brand title on ${rel}, got: ${pageState.title}`);
      if (["index.html", "shop.html", "offers.html", "about.html"].includes(rel)) {
        assert(pageState.canonical && pageState.canonical.startsWith("https://dazzlebydua.com/"), `Canonical tag missing on ${rel}`);
      }
      assert(pageState.text.includes("polishing things up") && pageState.text.includes("With love, Team Dazzle by Dua"));
    }

    // Viewport fit, overflow:hidden scroll-lock, vertical/horizontal centering on Desktop (1280x900) and small Mobile viewports (320x568, 360x640, 375x667, 768x1024)
    const viewportMatrix = [
      { w: 1280, h: 900, mobile: false, label: "desktop 1280x900" },
      { w: 320, h: 568, mobile: true, label: "iPhone SE 320x568" },
      { w: 360, h: 640, mobile: true, label: "small Android 360x640" },
      { w: 375, h: 667, mobile: true, label: "mobile 375x667" },
      { w: 768, h: 1024, mobile: false, label: "tablet 768x1024" },
    ];
    for (const vp of viewportMatrix) {
      await cdp.send("Emulation.setDeviceMetricsOverride", { width: vp.w, height: vp.h, deviceScaleFactor: vp.mobile ? 2 : 1, mobile: vp.mobile });
      const fit = await cdp.eval(`(() => {
        window.scrollTo(0, 300);
        const scrollAfterAttempt = window.scrollY;
        const htmlStyle = getComputedStyle(document.documentElement);
        const bodyStyle = getComputedStyle(document.body);
        const scr = document.getElementById('dazzle-maintenance-screen');
        const card = scr ? scr.querySelector('.dm-card') : null;
        const logo = scr ? scr.querySelector('img.dm-logo') : null;
        const ig = scr ? scr.querySelector('a.dm-ig-link') : null;
        const signoff = scr ? scr.querySelector('.dm-signoff') : null;
        const scrStyle = scr ? getComputedStyle(scr) : null;
        const scrR = scr ? scr.getBoundingClientRect() : null;
        const cardR = card ? card.getBoundingClientRect() : null;
        const r = logo ? logo.getBoundingClientRect() : null;
        const igR = ig ? ig.getBoundingClientRect() : null;
        const signR = signoff ? signoff.getBoundingClientRect() : null;
        return {
          sw: document.documentElement.scrollWidth,
          sh: document.documentElement.scrollHeight,
          iw: window.innerWidth,
          ih: window.innerHeight,
          scrollAfterAttempt,
          htmlOverflowY: htmlStyle.overflowY,
          bodyOverflowY: bodyStyle.overflowY,
          scrOverflow: scrStyle ? scrStyle.overflow : '',
          scrHeight: scrR ? Math.round(scrR.height) : 0,
          cardScrollOverflow: card ? (card.scrollHeight > card.clientHeight + 2) : true,
          cardFitsY: cardR ? (cardR.top >= -1 && cardR.bottom <= window.innerHeight + 1) : false,
          cardCenteredY: cardR ? Math.abs((cardR.top + cardR.height / 2) - (window.innerHeight / 2)) <= 3 : false,
          cardCenteredX: cardR ? Math.abs((cardR.left + cardR.width / 2) - (window.innerWidth / 2)) <= 3 : false,
          signoffVisible: signR ? (signR.bottom <= window.innerHeight + 1 && signR.height > 0) : false,
          logoLoaded: logo ? Boolean(logo.complete && logo.naturalWidth > 0) : false,
          logoWidth: r ? Math.round(r.width) : 0,
          logoCentered: (r && cardR) ? Math.abs((r.left + r.width / 2) - (cardR.left + cardR.width / 2)) <= 2 : false,
          igCentered: (igR && cardR) ? Math.abs((igR.left + igR.width / 2) - (cardR.left + cardR.width / 2)) <= 2 : false,
        };
      })()`);
      assert(fit.sw <= fit.iw + 1, `Horizontal scroll overflow on ${vp.label} (${fit.sw}/${fit.iw})`);
      assert(fit.sh <= fit.ih + 1, `Vertical scroll overflow on ${vp.label} (${fit.sh}/${fit.ih})`);
      assert.strictEqual(fit.scrollAfterAttempt, 0, `Page must not scroll on ${vp.label}`);
      assert.strictEqual(fit.htmlOverflowY, "hidden", `html overflowY must be hidden on ${vp.label}`);
      assert.strictEqual(fit.bodyOverflowY, "hidden", `body overflowY must be hidden on ${vp.label}`);
      assert.strictEqual(fit.cardScrollOverflow, false, `Maintenance card content clipped vertically on ${vp.label}`);
      assert.strictEqual(fit.cardFitsY, true, `Card exceeds viewport bounds on ${vp.label}`);
      assert.strictEqual(fit.cardCenteredY, true, `Card not vertically centered on ${vp.label}`);
      assert.strictEqual(fit.cardCenteredX, true, `Card not horizontally centered on ${vp.label}`);
      assert.strictEqual(fit.signoffVisible, true, `Closing signature clipped on ${vp.label}`);
      assert.strictEqual(fit.logoLoaded, true, `logo.png not loaded on ${vp.label}`);
      assert.strictEqual(fit.logoCentered, true, `logo.png not centered on ${vp.label}`);
      assert.strictEqual(fit.igCentered, true, `Instagram handle not centered on ${vp.label}`);
      assert(fit.logoWidth >= 44 && fit.logoWidth <= 110, `Unexpected logo width ${fit.logoWidth}px on ${vp.label}`);
    }
    await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false });
    console.log(`PASS: All ${pagesToVisit.length} customer storefront pages display branded maintenance screen on desktop & mobile (100dvh, zero scroll)`);

    // 3. Razorpay verification callback bypasses maintenance screen on checkout.html
    await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false });
    await cdp.send("Page.navigate", {
      url: `${baseUrl}/checkout.html?razorpay_payment_id=pay_test_1&razorpay_order_id=order_test_1&razorpay_signature=sig_test_1`,
    });
    await waitUntil(cdp, "document.readyState === 'complete' && document.getElementById('checkout-success-view').style.display === 'block'", "Razorpay verification success view");
    const cbScreen = await cdp.eval(`document.getElementById('dazzle-maintenance-screen')`);
    assert.strictEqual(cbScreen, null, "Razorpay payment callback verification must NOT be blocked by maintenance screen");
    console.log("PASS: Razorpay verification callback on checkout.html succeeds unimpeded while Maintenance Mode is ON");

    // 4. Disable Maintenance Mode via Admin Panel -> Storefront returns automatically without cache clear
    await cdp.send("Page.navigate", { url: `${baseUrl}/admin/index.html` });
    await waitUntil(cdp, "Boolean(document.getElementById('dash-maintenance-badge')) && document.getElementById('dash-maintenance-badge').textContent.trim() === 'ON'", "admin loaded with ON");
    await cdp.eval(`document.getElementById('dash-maintenance-btn').click(); document.getElementById('maint-confirm-submit').click();`);
    await waitUntil(cdp, "document.getElementById('dash-maintenance-badge').textContent.trim() === 'OFF'", "maintenance turned OFF");

    for (const rel of ["index.html", "shop.html", "checkout.html"]) {
      await cdp.send("Page.navigate", { url: `${baseUrl}/${rel}` });
      await waitUntil(cdp, "document.readyState === 'complete' && !document.documentElement.classList.contains('dazzle-maint-checking')", `normal storefront load on ${rel}`);
      const liveState = await cdp.eval(`(() => {
        window.scrollTo({ top: 120, behavior: 'instant' });
        const scY = window.scrollY || document.documentElement.scrollTop || document.body.scrollTop || 0;
        window.scrollTo({ top: 0, behavior: 'instant' });
        return {
          screen: document.getElementById('dazzle-maintenance-screen'),
          styleEl: document.getElementById('dazzle-maint-style'),
          checking: document.documentElement.classList.contains('dazzle-maint-checking'),
          active: document.documentElement.classList.contains('dazzle-maint-active'),
          htmlOverflowY: getComputedStyle(document.documentElement).overflowY,
          bodyOverflowY: getComputedStyle(document.body).overflowY,
          canScroll: scY > 0 || (document.documentElement.scrollHeight <= window.innerHeight && document.body.scrollHeight <= window.innerHeight),
          navDisplay: document.querySelector('nav.navbar') ? getComputedStyle(document.querySelector('nav.navbar')).display : 'none',
        };
      })()`);
      assert.strictEqual(liveState.screen, null);
      assert.strictEqual(liveState.styleEl, null, `Maintenance style should be removed when OFF on ${rel}`);
      assert.strictEqual(liveState.checking, false);
      assert.strictEqual(liveState.active, false);
      assert.notStrictEqual(liveState.htmlOverflowY, "hidden", `html scrolling must be restored on ${rel}`);
      assert.notStrictEqual(liveState.bodyOverflowY, "hidden", `body scrolling must be restored on ${rel}`);
      assert.strictEqual(liveState.canScroll, true, `Page must scroll normally again on ${rel}`);
      assert(liveState.navDisplay !== "none", `Navbar should be visible on ${rel} when Maintenance is OFF`);
    }

    // Live in-tab toggle on index.html: enable maintenance -> scroll locked; disable -> original scroll restored immediately
    await cdp.send("Page.navigate", { url: `${baseUrl}/index.html` });
    await waitUntil(cdp, "document.readyState === 'complete' && !document.documentElement.classList.contains('dazzle-maint-checking')", "index ready for live scroll restore check");
    const liveToggleScroll = await cdp.eval(`(() => {
      window.DazzleMaintenance.applyStatus(true);
      window.scrollTo({ top: 200, behavior: 'instant' });
      const lockedY = window.scrollY;
      const lockedHtmlOv = getComputedStyle(document.documentElement).overflowY;
      const lockedBodyOv = getComputedStyle(document.body).overflowY;

      window.DazzleMaintenance.applyStatus(false);
      window.scrollTo({ top: 200, behavior: 'instant' });
      const unlockedY = window.scrollY || document.documentElement.scrollTop || document.body.scrollTop || 0;
      const unlockedHtmlOv = getComputedStyle(document.documentElement).overflowY;
      const unlockedBodyOv = getComputedStyle(document.body).overflowY;
      window.scrollTo({ top: 0, behavior: 'instant' });
      return { lockedY, lockedHtmlOv, lockedBodyOv, unlockedY, unlockedHtmlOv, unlockedBodyOv };
    })()`);
    assert.strictEqual(liveToggleScroll.lockedY, 0);
    assert.strictEqual(liveToggleScroll.lockedHtmlOv, "hidden");
    assert.strictEqual(liveToggleScroll.lockedBodyOv, "hidden");
    assert(liveToggleScroll.unlockedY > 0, `Expected scrolling > 0 after live disable, got ${liveToggleScroll.unlockedY}`);
    assert.notStrictEqual(liveToggleScroll.unlockedHtmlOv, "hidden");
    assert.notStrictEqual(liveToggleScroll.unlockedBodyOv, "hidden");
    console.log("PASS: Storefront pages return live automatically when Maintenance Mode is disabled");

    // 5. Backend outage safeguard -> fail open cleanly (never enable maintenance screen on error)
    state.failNextMaintenanceCheck = true;
    await cdp.send("Page.navigate", { url: `${baseUrl}/shop.html` });
    await waitUntil(cdp, "document.readyState === 'complete' && !document.documentElement.classList.contains('dazzle-maint-checking')", "fail-open reveal on backend error");
    const failOpenState = await cdp.eval(`({
      screen: document.getElementById('dazzle-maintenance-screen'),
      active: document.documentElement.classList.contains('dazzle-maint-active'),
      shopGrid: Boolean(document.getElementById('shop-grid')),
    })`);
    assert.strictEqual(failOpenState.screen, null);
    assert.strictEqual(failOpenState.active, false);
    assert.strictEqual(failOpenState.shopGrid, true);
    // 6. Slow backend timeout (1200ms) fails open cleanly, then delayed syncFromBackend / applyStatus activates maintenance
    state.maintenanceMode = true;
    state.delayNextMaintenanceMs = 3000;
    state.delayNextSettingsMs = 2400;
    await cdp.send("Page.navigate", { url: "about:blank" });
    const navStartedAt = Date.now();
    await cdp.send("Page.navigate", { url: `${baseUrl}/index.html` });
    await waitUntil(cdp, "location.pathname.endsWith('/index.html') && document.documentElement.classList.contains('dazzle-maint-checking')", "initial pre-hide active on index.html");
    await waitUntil(cdp, "!document.documentElement.classList.contains('dazzle-maint-checking')", "1200ms timeout fail-open reveal");
    const elapsedFailOpen = Date.now() - navStartedAt;
    const midState = await cdp.eval(`({
      checking: document.documentElement.classList.contains('dazzle-maint-checking'),
      active: document.documentElement.classList.contains('dazzle-maint-active'),
      screen: document.getElementById('dazzle-maintenance-screen'),
      title: document.title,
    })`);
    assert(elapsedFailOpen < 2100, `Expected 1200ms pre-hide timeout to release well before 2100ms, took ${elapsedFailOpen}ms`);
    assert.strictEqual(midState.checking, false);
    assert.strictEqual(midState.active, false);
    assert.strictEqual(midState.screen, null);

    // Wait for delayed /api/settings syncFromBackend() -> DazzleMaintenance.applyStatus(true) activates maintenance screen
    await waitUntil(cdp, "Boolean(document.getElementById('dazzle-maintenance-screen')) && document.documentElement.classList.contains('dazzle-maint-active')", "delayed applyStatus maintenance activation");
    const delayedTitle = await cdp.eval(`document.title`);
    assert(!delayedTitle.startsWith("Maintenance") && delayedTitle.includes("Dazzle by Dua"));
    state.maintenanceMode = false;
    console.log(`PASS: 1200ms pre-hide fail-open (${elapsedFailOpen}ms) + delayed applyStatus() activation + title preservation verified`);
  } finally {
    if (cdp) cdp.close();
    try { proc.kill(); } catch (_) {}
    server.close();
    try { fs.rmSync(userDataDir, { recursive: true, force: true }); } catch (_) {}
  }
}

run().catch((err) => {
  console.error("FAIL:", err);
  process.exit(1);
});
