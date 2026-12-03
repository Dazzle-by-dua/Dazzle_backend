/**
 * Frontend Checkout & Razorpay UPI Redirect Regression Tests
 * Validates JS syntax of checkout.html, script.js, and dazzle_api_client.js
 * and exercises redirect callback, missing order_id, refresh, duplicate callback,
 * invalid signature, cancel/fail, network interruption, paid-order recovery, COD, and Card/Netbanking.
 */

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const frontendDir = path.resolve(__dirname, "../../Dazzle_frontend");
const checkoutHtml = fs.readFileSync(path.join(frontendDir, "checkout.html"), "utf-8");
const scriptJs = fs.readFileSync(path.join(frontendDir, "script.js"), "utf-8");
const apiClientJs = fs.readFileSync(path.join(frontendDir, "dazzle_api_client.js"), "utf-8");
const analyticsJs = fs.readFileSync(path.join(frontendDir, "analytics.js"), "utf-8");

// Extract inline <script> blocks from checkout.html
const scriptTagRegex = /<script(\s[^>]*)?>([\s\S]*?)<\/script>/gi;
const inlineScripts = [];
let m;
while ((m = scriptTagRegex.exec(checkoutHtml)) !== null) {
  const attrs = m[1] || "";
  const body = m[2] || "";
  if (body.trim().length > 0 && !/\bsrc\s*=/i.test(attrs)) {
    inlineScripts.push(body);
  }
}
assert(inlineScripts.length >= 2, "Expected GA4 + checkout inline scripts in checkout.html");
const checkoutScript = inlineScripts[inlineScripts.length - 1];

// 1. Syntax checks via vm.Script compilation
new vm.Script(apiClientJs, { filename: "dazzle_api_client.js" });
new vm.Script(scriptJs, { filename: "script.js" });
new vm.Script(analyticsJs, { filename: "analytics.js" });
new vm.Script(checkoutScript, { filename: "checkout-inline.js" });
console.log("PASS: Syntax check for dazzle_api_client.js, script.js, analytics.js, checkout.html inline script");

// Minimal DOM Element mock
class MockElement {
  constructor(id) {
    this.id = id;
    this.style = { display: "" };
    this.classList = {
      _set: new Set(),
      add: (c) => this.classList._set.add(c),
      remove: (c) => this.classList._set.delete(c),
      toggle: (c, f) => (f ? this.classList._set.add(c) : this.classList._set.delete(c)),
      contains: (c) => this.classList._set.has(c)
    };
    this.children = [];
    this.textContent = "";
    this._innerHTML = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.listeners = {};
    this.dataset = {};
  }
  set innerHTML(v) {
    this._innerHTML = String(v);
    this.textContent = this._innerHTML.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
  }
  get innerHTML() {
    return this._innerHTML;
  }
  appendChild(ch) {
    this.children.push(ch);
    if (ch && ch.textContent) {
      this.textContent = (this.textContent + " " + ch.textContent).trim();
    }
    return ch;
  }
  addEventListener(evt, fn) {
    this.listeners[evt] = this.listeners[evt] || [];
    this.listeners[evt].push(fn);
  }
  querySelectorAll() { return []; }
  querySelector() { return null; }
  focus() {}
  scrollIntoView() {}
}

class MockStorage {
  constructor() { this.map = {}; }
  getItem(k) { return Object.prototype.hasOwnProperty.call(this.map, k) ? this.map[k] : null; }
  setItem(k, v) { this.map[k] = String(v); }
  removeItem(k) { delete this.map[k]; }
  clear() { this.map = {}; }
}

function createCheckoutHarness({ search = "", hash = "", initialCart = null, initialSession = null, initialLocal = null, fetchImpl }) {
  const elements = {};
  const ids = [
    "checkout-verifying-overlay", "checkout-verifying-subtext",
    "checkout-uncertain-view", "uncertain-payment-msg", "uncertain-payment-ref",
    "btn-retry-verification", "btn-check-order-status",
    "checkout-success-view", "page-placed-order-id", "page-placed-order-badge",
    "page-placed-order-status", "page-placed-order-method", "page-placed-order-amount",
    "page-placed-customer-name", "page-placed-order-date", "page-placed-address-wrap",
    "page-placed-delivery-address", "page-placed-items-wrap", "page-placed-order-items",
    "page-placed-order-gateway",
    "checkout-empty", "checkout-content", "checkout-items-list",
    "ch-subtotal", "ch-total", "ch-delivery", "delivery-rate-badge",
    "summary-discount-row", "ch-discount", "summary-coupon-name",
    "pay-card-razorpay", "pay-choice-razorpay",
    "delivery-note-banner",
    "place-order-btn", "place-order-btn-text", "place-order-icon",
    "payment-alert", "order-success-modal", "available-coupons-modal",
    "coupon-code-input", "apply-coupon-btn", "coupon-input-group", "coupon-applied-box",
    "applied-coupon-code-badge", "applied-coupon-desc", "coupon-alert",
    "btn-view-available-coupons", "coupon-hint-text",
    "ch-name", "ch-mobile", "ch-email", "ch-house", "ch-street", "ch-landmark", "ch-city", "ch-state", "ch-pin", "ch-notes"
  ];
  for (const id of ids) elements[id] = new MockElement(id);
  elements["ch-name"].value = "Amina Khan";
  elements["ch-mobile"].value = "+91 9876543210";
  elements["ch-email"].value = "amina@example.com";
  elements["ch-house"].value = "Flat 4";
  elements["ch-street"].value = "Road 10";
  elements["ch-landmark"].value = "Near Metro";
  elements["ch-city"].value = "Hyderabad";
  elements["ch-state"].value = "Telangana";
  elements["ch-pin"].value = "500033";

  const sessionStorage = new MockStorage();
  const localStorage = new MockStorage();
  if (initialSession) {
    for (const [k, v] of Object.entries(initialSession)) sessionStorage.setItem(k, v);
  }
  if (initialLocal) {
    for (const [k, v] of Object.entries(initialLocal)) localStorage.setItem(k, v);
  }
  const cart = initialCart !== null ? initialCart : [{ id: 1, name: "Flower Pendant Necklace", price: 4990, qty: 1, variant: "Gold" }];
  localStorage.setItem("dazzle_cart", JSON.stringify(cart));

  const docListeners = {};
  const gtagEvents = [];
  let rzpOpenedOptions = null;
  let rzpInstances = [];

  const locationObj = {
    pathname: "/checkout.html",
    search: search,
    hash: hash,
    href: "https://dazzlebydua.com/checkout.html" + search + hash
  };

  const sandbox = {
    console,
    Date,
    Math,
    JSON,
    Number,
    String,
    Boolean,
    Array,
    Object,
    Error,
    Promise,
    URLSearchParams,
    URL,
    setTimeout,
    clearTimeout,
    encodeURIComponent,
    decodeURIComponent,
    HTMLSelectElement: { prototype: { value: "", selectedIndex: 0 } },
    sessionStorage,
    localStorage,
    fetch: fetchImpl,
    gtag: (cmd, evt, payload) => {
      if (cmd === "event") gtagEvents.push({ evt, payload });
    },
    history: {
      replaceState: (_s, _t, url) => {
        const idx = String(url).indexOf("?");
        locationObj.search = idx !== -1 ? String(url).slice(idx) : "";
        locationObj.href = "https://dazzlebydua.com" + url;
      }
    },
    document: {
      title: "Checkout",
      body: { style: { overflow: "" }, appendChild: () => {} },
      getElementById: (id) => elements[id] || null,
      querySelectorAll: () => [],
      querySelector: () => null,
      createElement: (tag) => new MockElement(tag),
      createTextNode: (txt) => ({ textContent: String(txt) }),
      addEventListener: (evt, fn) => {
        docListeners[evt] = docListeners[evt] || [];
        docListeners[evt].push(fn);
      }
    },
    Razorpay: function (opts) {
      rzpOpenedOptions = opts;
      const evts = {};
      const inst = {
        on: (name, fn) => { evts[name] = fn; },
        open: () => {},
        _trigger: (name, data) => { if (evts[name]) evts[name](data); }
      };
      rzpInstances.push(inst);
      return inst;
    }
  };
  sandbox.window = sandbox;
  sandbox.self = sandbox;
  sandbox.window.location = locationObj;
  sandbox.location = locationObj;
  sandbox.window.scrollTo = () => {};
  sandbox.window.addEventListener = () => {};

  vm.createContext(sandbox);
  vm.runInContext(analyticsJs, sandbox);
  vm.runInContext(scriptJs, sandbox);
  // Prevent background syncFromBackend from making unexpected fetches in unit harness
  sandbox.DazzleStore.syncFromBackend = async () => false;
  vm.runInContext(checkoutScript, sandbox);

  async function fireDOMContentLoaded() {
    for (const fn of (docListeners["DOMContentLoaded"] || [])) {
      await fn();
    }
  }

  return {
    sandbox,
    elements,
    sessionStorage,
    localStorage,
    locationObj,
    gtagEvents,
    getRzpOptions: () => rzpOpenedOptions,
    getRzpInstance: () => rzpInstances[rzpInstances.length - 1],
    fireDOMContentLoaded
  };
}

async function run() {
  // Test 1: UPI redirect with query params & missing internal order_id verifies and shows Order Placed Successfully!
  {
    const verifyCalls = [];
    const harness = createCheckoutHarness({
      search: "?razorpay_payment_id=pay_upi_111&razorpay_order_id=order_upi_111&razorpay_signature=sig_111",
      fetchImpl: async (url, opts) => {
        if (url.includes("/api/orders/razorpay/verify-payment")) {
          verifyCalls.push(JSON.parse(opts.body));
          return {
            ok: true,
            status: 200,
            json: async () => ({
              success: true,
              order: {
                id: "DBD-2026-UPI1",
                customer: "Amina Khan",
                address: "Hyderabad, Telangana",
                date: "03 Dec 2026",
                total: 5040,
                paymentStatus: "Paid",
                paymentMethod: "Razorpay (UPI)",
                razorpay_payment_id: "pay_upi_111",
                razorpay_order_id: "order_upi_111",
                items: [{ id: 1, name: "Flower Pendant Necklace", price: 4990, qty: 1 }]
              }
            })
          };
        }
        return { ok: true, status: 200, json: async () => ([]) };
      }
    });

    await harness.fireDOMContentLoaded();

    assert.strictEqual(verifyCalls.length, 1);
    assert.strictEqual(verifyCalls[0].order_id, null);
    assert.strictEqual(verifyCalls[0].razorpay_order_id, "order_upi_111");
    assert.strictEqual(harness.elements["checkout-success-view"].style.display, "block");
    assert.strictEqual(harness.elements["checkout-content"].style.display, "none");
    assert.strictEqual(harness.elements["checkout-empty"].style.display, "none");
    assert.strictEqual(harness.elements["page-placed-order-id"].textContent, "#DBD-2026-UPI1");
    assert.strictEqual(harness.elements["page-placed-order-status"].textContent, "Paid");
    assert.strictEqual(harness.elements["page-placed-order-method"].textContent, "UPI");
    assert.strictEqual(harness.elements["page-placed-order-amount"].textContent, "₹5,040");
    assert.strictEqual(JSON.parse(harness.localStorage.getItem("dazzle_cart")).length, 0);
    assert.strictEqual(harness.locationObj.search, "?order_success=DBD-2026-UPI1");
    assert.strictEqual(harness.gtagEvents.filter(e => e.evt === "purchase").length, 1);

    // Simulate browser refresh on success screen
    const refreshHarness = createCheckoutHarness({
      search: harness.locationObj.search,
      initialCart: [],
      initialSession: { ...harness.sessionStorage.map },
      initialLocal: { ...harness.localStorage.map },
      fetchImpl: async () => { throw new Error("Should not hit payment endpoints on refresh"); }
    });
    await refreshHarness.fireDOMContentLoaded();
    assert.strictEqual(refreshHarness.elements["checkout-success-view"].style.display, "block");
    assert.strictEqual(refreshHarness.elements["page-placed-order-id"].textContent, "#DBD-2026-UPI1");
    assert.strictEqual(refreshHarness.gtagEvents.filter(e => e.evt === "purchase").length, 0);
    console.log("PASS: Test 1 - UPI redirect without order_id, success view, cart clear, GA4 single fire, and browser refresh");
  }

  // Test 2: Invalid Razorpay signature does NOT show success and preserves cart
  {
    const harness = createCheckoutHarness({
      search: "?razorpay_payment_id=pay_bad&razorpay_order_id=order_bad&razorpay_signature=bad_sig",
      fetchImpl: async (url) => {
        if (url.includes("/verify-payment")) {
          return { ok: false, status: 400, json: async () => ({ detail: "Invalid payment signature. Verification failed." }) };
        }
        return { ok: true, status: 200, json: async () => ([]) };
      }
    });
    await harness.fireDOMContentLoaded();
    assert.strictEqual(harness.elements["checkout-success-view"].style.display, "none");
    assert.strictEqual(harness.elements["checkout-content"].style.display, "");
    assert.strictEqual(JSON.parse(harness.localStorage.getItem("dazzle_cart")).length, 1);
    assert(harness.elements["payment-alert"].textContent.includes("Invalid payment signature"));
    console.log("PASS: Test 2 - Invalid signature rejects cleanly and preserves cart");
  }

  // Test 3: Cancelled UPI payment redirect records failure and preserves cart
  {
    let failReported = null;
    const harness = createCheckoutHarness({
      search: "?error_code=BAD_REQUEST_ERROR&error_reason=payment_cancelled&error_description=Cancelled&razorpay_order_id=order_can_1",
      fetchImpl: async (url, opts) => {
        if (url.includes("/api/auth/csrf")) return { ok: true, status: 200, json: async () => ({ csrf_token: "c" }) };
        if (url.includes("/payment-failed")) {
          failReported = JSON.parse(opts.body);
          return { ok: true, status: 200, json: async () => ({ success: true, order_id: "DBD-CAN-1" }) };
        }
        return { ok: true, status: 200, json: async () => ([]) };
      }
    });
    await harness.fireDOMContentLoaded();
    assert(failReported !== null);
    assert.strictEqual(harness.elements["checkout-success-view"].style.display, "none");
    assert.strictEqual(harness.elements["checkout-content"].style.display, "");
    assert.strictEqual(JSON.parse(harness.localStorage.getItem("dazzle_cart")).length, 1);
    console.log("PASS: Test 3 - Cancelled UPI payment preserves cart and shows retry");
  }

  // Test 4: Network interruption during verification shows uncertain view, preserves context & cart, recovers on retry
  {
    let attempt = 0;
    const harness = createCheckoutHarness({
      search: "?razorpay_payment_id=pay_net_1&razorpay_order_id=order_net_1&razorpay_signature=sig_net_1",
      fetchImpl: async (url) => {
        if (url.includes("/verify-payment")) {
          attempt++;
          if (attempt === 1) throw new TypeError("Failed to fetch");
          return {
            ok: true,
            status: 200,
            json: async () => ({
              success: true,
              order: {
                id: "DBD-NET-1",
                customer: "Amina Khan",
                total: 5040,
                paymentStatus: "Paid",
                paymentMethod: "Razorpay (UPI)",
                razorpay_payment_id: "pay_net_1",
                razorpay_order_id: "order_net_1",
                items: [{ id: 1, name: "Flower Pendant Necklace", price: 4990, qty: 1 }]
              }
            })
          };
        }
        return { ok: true, status: 200, json: async () => ([]) };
      }
    });

    await harness.fireDOMContentLoaded();
    assert.strictEqual(harness.elements["checkout-success-view"].style.display, "none");
    assert.strictEqual(harness.elements["checkout-uncertain-view"].style.display, "block");
    assert.strictEqual(JSON.parse(harness.localStorage.getItem("dazzle_cart")).length, 1);
    assert(harness.sessionStorage.getItem("dazzle_pending_rzp_order") !== null);

    // Retry verification succeeds without creating a new order
    await harness.sandbox.retryPendingVerification();
    assert.strictEqual(harness.elements["checkout-uncertain-view"].style.display, "none");
    assert.strictEqual(harness.elements["checkout-success-view"].style.display, "block");
    assert.strictEqual(JSON.parse(harness.localStorage.getItem("dazzle_cart")).length, 0);
    console.log("PASS: Test 4 - Network interruption preserves context & recovers on retry");
  }

  // Test 5: Mobile browser reload WITHOUT query params recovers existing paid order via payment-status
  {
    const pending = {
      order_id: "DBD-REC-1",
      razorpay_order_id: "order_rec_1",
      amount: 504000,
      total: 5040,
      customer: "Amina Khan",
      address: "Hyderabad, Telangana",
      delivery: 50,
      cart: [{ id: 1, name: "Flower Pendant Necklace", price: 4990, qty: 1 }],
      created_at: Date.now()
    };
    let polledUrl = "";
    const harness = createCheckoutHarness({
      search: "",
      initialSession: { dazzle_pending_rzp_order: JSON.stringify(pending) },
      fetchImpl: async (url) => {
        if (url.includes("/payment-status")) {
          polledUrl = url;
          return {
            ok: true,
            status: 200,
            json: async () => ({
              id: "DBD-REC-1",
              order_id: "DBD-REC-1",
              razorpay_order_id: "order_rec_1",
              razorpay_payment_id: "pay_rec_1",
              paymentStatus: "Paid",
              paymentMethod: "Razorpay (UPI)",
              total: 5040,
              order: {
                id: "DBD-REC-1",
                customer: "Amina Khan",
                address: "Hyderabad, Telangana",
                total: 5040,
                paymentStatus: "Paid",
                paymentMethod: "Razorpay (UPI)",
                razorpay_payment_id: "pay_rec_1",
                razorpay_order_id: "order_rec_1",
                items: [{ id: 1, name: "Flower Pendant Necklace", price: 4990, qty: 1 }]
              }
            })
          };
        }
        return { ok: true, status: 200, json: async () => ([]) };
      }
    });
    await harness.fireDOMContentLoaded();
    assert(polledUrl.includes("rzp_order_id=order_rec_1"));
    assert.strictEqual(harness.elements["checkout-success-view"].style.display, "block");
    assert.strictEqual(harness.elements["page-placed-order-id"].textContent, "#DBD-REC-1");
    assert.strictEqual(JSON.parse(harness.localStorage.getItem("dazzle_cart")).length, 0);
    console.log("PASS: Test 5 - Reload without query params recovers paid order via payment-status");
  }

  // Test 6: COD removal, Delivery Note Banner, and Card popup handler regressions
  {
    // Verify COD UI is completely removed and delivery note banner is present with exact text
    assert(!/id=["']pay-card-cod["']/i.test(checkoutHtml), "COD card must be removed from checkout.html");
    assert(!/id=["']pay-choice-cod["']/i.test(checkoutHtml), "COD radio input must be removed from checkout.html");
    assert(!/<span[^>]*class=["']payment-badge["'][^>]*>\s*COD\s*<\/span>/i.test(checkoutHtml), "COD footer badge must be removed from checkout.html");
    assert(checkoutHtml.includes('id="delivery-note-banner"'), "Delivery note banner must exist");
    assert(checkoutHtml.includes("A Note About Delivery"), "Delivery note heading missing");
    assert(checkoutHtml.includes("We deliver your orders through trusted third-party courier and postal services. To ensure secure order processing, Cash on Delivery (COD) is currently unavailable."), "Delivery note copy missing");
    assert(checkoutHtml.includes('href="contact.html"'), "Contact link missing inside delivery note banner");
    assert(checkoutHtml.includes("Our team will be happy to assist you!"), "Delivery note contact sentence missing");
    assert(checkoutHtml.includes("Thank you for shopping with Dazzle by Dua"), "Delivery note signoff missing");

    // Verify programmatic COD attempt stays locked onto Razorpay and never posts to /api/orders
    let calledCodEndpoint = false;
    let calledRazorpayCreate = false;
    const onlineOnlyHarness = createCheckoutHarness({
      fetchImpl: async (url) => {
        if (url.includes("/api/auth/csrf")) return { ok: true, status: 200, json: async () => ({ csrf_token: "c" }) };
        if (url.endsWith("/api/orders")) {
          calledCodEndpoint = true;
          return { ok: false, status: 400, json: async () => ({ detail: "COD unavailable" }) };
        }
        if (url.includes("/razorpay/create-order")) {
          calledRazorpayCreate = true;
          return {
            ok: true,
            status: 200,
            json: async () => ({
              success: true,
              order_id: "DBD-RZP-LOCK-1",
              razorpay_order_id: "order_lock_1",
              amount: 504000,
              currency: "INR",
              key_id: "rzp_test_1",
              total: 5040
            })
          };
        }
        return { ok: true, status: 200, json: async () => ([]) };
      }
    });
    await onlineOnlyHarness.fireDOMContentLoaded();
    onlineOnlyHarness.sandbox.handlePaymentMethodChange("cod");
    assert.strictEqual(onlineOnlyHarness.elements["pay-choice-razorpay"].checked, true);
    assert(onlineOnlyHarness.elements["place-order-btn-text"].innerHTML.includes("Pay Now"));
    await onlineOnlyHarness.sandbox.handlePlaceOrder({ preventDefault: () => {} });
    assert.strictEqual(calledCodEndpoint, false, "Checkout must never POST directly to /api/orders for COD");
    assert.strictEqual(calledRazorpayCreate, true, "Checkout must route through /razorpay/create-order");

    // Card popup handler
    const cardHarness = createCheckoutHarness({
      fetchImpl: async (url) => {
        if (url.includes("/api/auth/csrf")) return { ok: true, status: 200, json: async () => ({ csrf_token: "c" }) };
        if (url.includes("/razorpay/create-order")) {
          return {
            ok: true,
            status: 200,
            json: async () => ({
              success: true,
              order_id: "DBD-CARD-1",
              razorpay_order_id: "order_card_1",
              amount: 504000,
              currency: "INR",
              key_id: "rzp_test_1",
              total: 5040
            })
          };
        }
        if (url.includes("/verify-payment")) {
          return {
            ok: true,
            status: 200,
            json: async () => ({
              success: true,
              order: {
                id: "DBD-CARD-1",
                customer: "Amina Khan",
                total: 5040,
                paymentStatus: "Paid",
                paymentMethod: "Razorpay (CARD)",
                razorpay_payment_id: "pay_card_1",
                razorpay_order_id: "order_card_1",
                items: [{ id: 1, name: "Flower Pendant Necklace", price: 4990, qty: 1 }]
              }
            })
          };
        }
        return { ok: true, status: 200, json: async () => ([]) };
      }
    });
    await cardHarness.fireDOMContentLoaded();
    await cardHarness.sandbox.handlePlaceOrder({ preventDefault: () => {} });
    const opts = cardHarness.getRzpOptions();
    assert(opts && opts.order_id === "order_card_1");
    assert(cardHarness.sessionStorage.getItem("dazzle_pending_rzp_order") !== null);
    await opts.handler({
      razorpay_order_id: "order_card_1",
      razorpay_payment_id: "pay_card_1",
      razorpay_signature: "sig_card_1"
    });
    assert.strictEqual(cardHarness.elements["checkout-success-view"].style.display, "block");
    assert.strictEqual(cardHarness.elements["page-placed-order-method"].textContent, "Credit / Debit Card");
    assert.strictEqual(cardHarness.sessionStorage.getItem("dazzle_pending_rzp_order"), null);
    console.log("PASS: Test 6 - COD removed, Delivery Note banner verified, and Card popup handler passed");
  }
}

run().catch((err) => {
  console.error("FAIL:", err);
  process.exit(1);
});
