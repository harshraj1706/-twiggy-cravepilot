// Twiggy Genie main ES module coordinator

import { apiFetch, el, formatINR, streamSSE } from "./api.js";
import { appendUserMessage, createGenieTurnBlock, renderEmptyState, renderLimitsBar } from "./chat.js";
import { renderReceiptViews } from "./cart.js";
import { openAccountModal, openOrdersModal } from "./account.js";
import {
  bindMicButton,
  getVoiceLang,
  isReadAloudEnabled,
  setReadAloudEnabled,
  setVoiceLang,
  speakReply,
  stopListening,
  stopSpeaking,
  ttsSupported,
} from "./voice.js";

// Keep the ordering thread across reloads in this tab. Only store its opaque ID.
function browserThread(fresh = false) {
  const id = crypto.randomUUID();
  try {
    const key = "twiggy.thread";
    const saved = sessionStorage.getItem(key);
    if (!fresh && saved) return saved;
    sessionStorage.setItem(key, id);
  } catch { /* Storage may be disabled. Keep this page's in-memory ID. */ }
  return id;
}

const state = {
  user: null,
  profile: null,
  cart: null,
  preview: null,
  activeOrder: null,
  threadId: browserThread(),
  city: "Bengaluru",
  busy: false,
  errorMsg: "",
  lastFocused: null,
  deliveredOrder: null,
};

function announce(text) {
  const region = document.getElementById("live-region");
  if (!region) return;
  region.textContent = "";
  requestAnimationFrame(() => {
    region.textContent = text;
  });
}

function setBusy(val) {
  state.busy = val;
  document.querySelectorAll("#profile-btn, #area-btn, #banner-login-btn, #banner-signup-btn, #preferences, #start-form button, [data-ask]").forEach(button => button.disabled = val);
  document.getElementById("send-btn").disabled = val;
  document.getElementById("chat-input").disabled = val;
  renderAllReceipt();
}

function renderHeader() {
  const areaLabel = document.getElementById("area-label");
  const avatar = document.getElementById("avatar-initials");
  const ordersBtn = document.getElementById("orders-btn");
  const authBanner = document.getElementById("auth-banner");
  const usualBar = document.getElementById("usual-bar");

  if (state.user && state.profile) {
    state.city = state.profile.city;
    areaLabel.textContent = state.city;
    document.getElementById("profile-btn").hidden = false;
    document.getElementById("demo-info").textContent = [state.user.kind === "guest" ? "Guest" : "Demo", state.profile.diet, "₹" + state.profile.budget + " budget", "No real charges"].join(" · ");
    const email = state.user.email || "Guest";
    avatar.textContent = state.user.kind === "guest" ? "Guest" : email.slice(0, 2).toUpperCase();
    ordersBtn.hidden = false;
    authBanner.hidden = true;
    if (state.deliveredOrder) {
      usualBar.hidden = false;
      const items = (state.deliveredOrder.items || []).map((i) => `${i.quantity}× ${i.name}`).join(", ");
      document.getElementById("usual-label").textContent = `Last delivered: ${items}`;
    } else {
      usualBar.hidden = true;
    }
  } else {
    areaLabel.textContent = state.city;
    document.getElementById("profile-btn").hidden = true;
    document.getElementById("demo-info").textContent = "Guest demo · Vegetarian by default · No real charges";
    avatar.textContent = "?";
    ordersBtn.hidden = true;
    authBanner.hidden = false;
    usualBar.hidden = true;
  }

  renderLimitsBar(document.getElementById("limits-bar"), state.profile, state.cart);
}

let watching;
function followOrder(order) {
  const strip = document.getElementById("status-live");
  if (watching?.id !== order?.order_id || order?.terminal) {
    watching?.controller.abort();
    watching = null;
  }
  strip.hidden = !order;
  if (!order) return;
  strip.textContent = `Delivery · ${order.status.replaceAll("_", " ").toLowerCase()} · ₹${order.total}`;
  if (order.terminal || watching) return;
  const id = order.order_id;
  const controller = new AbortController();
  watching = { id, controller };
  function apply(next) {
    if (controller.signal.aborted || state.activeOrder?.order_id !== id) return;
    state.activeOrder = next;
    if (next.status === "DELIVERED") state.deliveredOrder = next;
    renderHeader();
    renderAllReceipt();
  }
  const path = "/api/orders/" + encodeURIComponent(id);
  streamSSE(path + "/events", {
    method: "GET", signal: controller.signal,
    onEvent: (name, data) => { if (name === "order") apply(data); },
  }).catch(() => {}).finally(async () => {
    while (!controller.signal.aborted) {
      await new Promise(resolve => setTimeout(resolve, 4000));
      if (controller.signal.aborted) return;
      try { apply(await apiFetch(path)); }
      catch (err) { if ([401, 404].includes(err.status)) return; }
    }
  });
}

function renderAllReceipt() {
  followOrder(state.activeOrder);
  document.querySelectorAll(".pick").forEach(btn => {
    const inCart = state.cart?.items?.some(i => i.dish_id === btn.dataset.dishId);
    const other = state.cart?.restaurant_id && state.cart.restaurant_id !== btn.dataset.restaurant;
    const blocked = other && state.cart.items.length > 1;
    btn.disabled = inCart || blocked || state.busy;
    btn.textContent = inCart ? "✓ In cart" : blocked ? "Different restaurant" : other ? "Swap instead" : "Add to cart";
  });
  document.getElementById("resume").hidden = !document.getElementById("app-shell").hidden ||
    !(state.cart?.items?.length || state.activeOrder || document.querySelector(".msg-genie"));
  renderReceiptViews(
    {
      cart: state.cart,
      preview: state.preview,
      activeOrder: state.activeOrder,
      busy: state.busy,
      errorMsg: state.errorMsg,
      profile: state.profile,
    },
    {
      onSetQty: (dishId, qty, expectedVersion) =>
        runChatTurn("", { type: "set_qty", dish_id: dishId, quantity: qty, expected_version: expectedVersion, preview: true }),
      onRemoveDish: (dishId, expectedVersion) =>
        runChatTurn("", { type: "remove_dish", dish_id: dishId, expected_version: expectedVersion, preview: true }),
      onPreviewCart: () => runChatTurn("", { type: "preview_cart" }),
      onConfirmReview: () => runChatTurn("", { type: "confirm_review" }),
      onCancelOrder: (orderId) => runChatTurn("", { type: "cancel_order", order_id: orderId }),
      onOpenOrders: () => handleOpenOrders(),
    }
  );
}

async function refreshSessionAndData() {
  try {
    const me = await apiFetch("/api/profile");
    state.user = me.user;
    state.profile = me.profile;
    try {
      state.cart = await apiFetch("/api/cart");
    } catch {
      state.cart = null;
    }
    try {
      const ordersRes = await apiFetch("/api/orders");
      const list = ordersRes.orders || [];
      state.activeOrder = list.find((o) => !o.terminal) || null;
      state.deliveredOrder = list.find((o) => o.status === "DELIVERED") || null;
    } catch {
      state.activeOrder = null;
      state.deliveredOrder = null;
    }
  } catch {
    state.user = null;
    state.profile = null;
    state.cart = null;
    state.preview = null;
    state.activeOrder = null;
    state.deliveredOrder = null;
  }

  renderHeader();
  renderAllReceipt();

  const messagesEl = document.getElementById("messages");
  if (!messagesEl.querySelector(".msg-user") && !messagesEl.querySelector(".msg-genie")) {
    renderEmptyState(messagesEl, state.profile, (prompt) => {
      if (!state.user) {
        openAccount("signup");
        return;
      }
      runChatTurn(prompt, null);
    });
  }
}

async function refreshCartFromServer() {
  if (!state.user) return;
  try {
    state.cart = await apiFetch("/api/cart");
    if (state.preview && state.preview.cart?.version !== state.cart.version) state.preview = null;
    renderHeader();
    renderAllReceipt();
  } catch {
    // keep existing state
  }
}

async function runChatTurn(text, uiAction) {
  if (state.busy) return;
  if (!state.user) {
    openAccount("login");
    return;
  }

  showDiscover(false);
  const messagesEl = document.getElementById("messages");
  if (text) appendUserMessage(messagesEl, text);
  const turnBlock = createGenieTurnBlock(messagesEl);
  state.errorMsg = "";
  state.preview = null;
  stopListening();
  stopSpeaking();
  setBusy(true);

  const clientTurnId = `turn-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;

  try {
    await streamSSE("/api/chat", {
      method: "POST",
      body: {
        message: text || "",
        thread_id: state.threadId,
        client_turn_id: clientTurnId,
        ui_action: uiAction || undefined,
      },
      onEvent: (eventName, payload) => {
        if (eventName === "tool_start") {
          turnBlock.toolStart(payload.tool, payload.summary);
        } else if (eventName === "tool_end") {
          turnBlock.toolEnd(payload.tool, payload.ok, payload.duration_ms, payload.summary, payload.error_code);
        } else if (eventName === "text_delta") {
          turnBlock.appendText(payload.delta || "");
        } else if (eventName === "options") {
          turnBlock.renderOptions(payload.items || [], Boolean(payload.labelled_alternatives), {
            busyFn: () => state.busy,
            onSelectDish: (item) => {
              const swap = state.cart?.items?.length === 1 && state.cart.restaurant_id !== item.restaurant_id;
              runChatTurn("", {
                type: swap ? "swap_dish" : "add_dish",
                replace_dish_id: swap ? state.cart.items[0].dish_id : undefined,
                expected_version: state.cart?.version,
                dish_id: item.dish_id,
                quantity: swap ? state.cart.items[0].quantity : item.quantity || 1,
                preview: true
              });
            },
            onShowAlternatives: () => {
              runChatTurn("show me other eligible options", null);
            },
          });
        } else if (eventName === "cart") {
          state.cart = payload;
          if (!payload.items || payload.items.length === 0) state.preview = null;
          renderHeader();
          renderAllReceipt();
        } else if (eventName === "preview") {
          state.preview = payload;
          announce(payload.stage === 2
            ? `Second confirmation required for ${payload.total} rupees.`
            : `Order preview ready for ${payload.total} rupees. Waiting for your approval.`);
          renderAllReceipt();
        } else if (eventName === "order") {
          state.activeOrder = payload;
          state.preview = null;
          if (payload.status === "DELIVERED") state.deliveredOrder = payload;
          announce(`Order ${payload.order_id} status is ${payload.status}.`);
          renderHeader();
          renderAllReceipt();
        } else if (eventName === "error") {
          state.errorMsg = payload.message || "Something went wrong.";
          turnBlock.setError(state.errorMsg);
          if (payload.code === "DIFFERENT_RESTAURANT" && payload.details && payload.details.dish_id) {
            turnBlock.renderReplacePrompt(payload.details, {
              onReplace: (details) => {
                runChatTurn("", {
                  type: "replace_cart",
                  dish_id: details.dish_id,
                  quantity: details.quantity || 1,
                });
              },
              onKeep: () => announce("Kept your existing cart."),
            });
          }
          announce(state.errorMsg);
          renderAllReceipt();
        } else if (eventName === "constraints") {
          if (!document.getElementById("discover").hidden) loadTimeRecommendations();
        }
      },
    });
  } catch (err) {
    state.errorMsg = err.message;
    turnBlock.setError(`Could not reach Genie: ${err.message}. Please retry.`);
    announce(`Error: ${err.message}`);
  } finally {
    turnBlock.finish();
    speakReply(turnBlock.getText());
    setBusy(false);
    if (!document.getElementById("discover").hidden) loadTimeRecommendations();
    // Refresh cart after writes and reconnect
    await refreshCartFromServer();
    if (document.getElementById("cart-sheet").hidden && innerWidth >= 960) document.getElementById("chat-input").focus({preventScroll:true});
  }
}

function openAccount(initialTab = "login") {
  state.lastFocused = document.activeElement;
  openAccountModal({
    user: state.user,
    profile: state.profile,
    initialTab,
    city: state.city,
    onAuthChange: async (res) => {
      if (!res || res.user?.id !== state.user?.id) {
        document.getElementById("messages").replaceChildren();
        state.preview = null;
        state.threadId = browserThread(true);
        showDiscover(true);
      }
      if (res && res.profile) {
        // Profile revision changes invalidate active previews server-side
        state.preview = null;
        // Same-user profile edits retain chat-only allergy exclusions.
      }
      await refreshSessionAndData();
      loadTimeRecommendations();
      if (res && res.profile) {
        announce(`Profile updated for ${res.profile.city}.`);
      }
    },
    onClose: () => {
      if (state.lastFocused && typeof state.lastFocused.focus === "function") {
        state.lastFocused.focus();
      }
    },
  });
}

function closeAccountModal() {
  document.getElementById("account-backdrop").hidden = true;
  document.getElementById("account-modal").hidden = true;
  if (state.lastFocused && typeof state.lastFocused.focus === "function") state.lastFocused.focus();
}

function handleOpenOrders() {
  if (!document.getElementById("cart-sheet").hidden) closeCartSheet();
  state.lastFocused = document.activeElement;
  openOrdersModal({
    onCancelOrder: async (orderId) => {
      await runChatTurn("", { type: "cancel_order", order_id: orderId });
    },
    onOrderUpdated: (updated) => {
      if (state.activeOrder && state.activeOrder.order_id === updated.order_id) {
        state.activeOrder = updated;
        if (updated.status === "DELIVERED") state.deliveredOrder = updated;
        renderHeader();
        renderAllReceipt();
      }
    },
  });
}

function closeOrdersModal() {
  const modal = document.getElementById("orders-modal");
  if (typeof modal._stopOrderStreams === "function") modal._stopOrderStreams();
  document.getElementById("orders-backdrop").hidden = true;
  modal.hidden = true;
  if (state.lastFocused && typeof state.lastFocused.focus === "function") state.lastFocused.focus();
}

function openCartSheet() {
  state.lastFocused = document.activeElement;
  document.getElementById("cart-sheet-backdrop").hidden = false;
  document.getElementById("cart-sheet").hidden = false;
  document.getElementById("mobile-cart-toggle").setAttribute("aria-expanded", "true");
  document.getElementById("cart-sheet-close").focus();
}

function closeCartSheet() {
  document.getElementById("cart-sheet-backdrop").hidden = true;
  document.getElementById("cart-sheet").hidden = true;
  document.getElementById("mobile-cart-toggle").setAttribute("aria-expanded", "false");
  if (state.lastFocused && typeof state.lastFocused.focus === "function") state.lastFocused.focus();
}

function showDiscover(visible) {
  document.getElementById("discover").hidden = !visible;
  document.getElementById("app-shell").hidden = visible;
  document.body.classList.toggle("chatting", !visible);
  renderAllReceipt();
  if (visible) loadTimeRecommendations();
  window.scrollTo(0, 0);
}

async function begin(text) {
  if (state.busy) return;
  const error = document.getElementById("start-error");
  error.hidden = true;
  if (!state.user) {
    setBusy(true);
    try {
      const guest = await apiFetch("/api/auth/guest", {
        method: "POST", headers: {"X-Twiggy-Demo": "1"},
        body: {city: state.city, diet: "veg", budget: 500},
      });
      state.user = guest.user;
      state.profile = guest.profile;
      renderHeader();
    } catch (err) {
      error.hidden = false;
      error.textContent = err.message;
      return;
    } finally {
      setBusy(false);
    }
  }
  if (!text) return openAccount();
  document.getElementById("start-input").value = "";
  await runChatTurn(text, null);
}

function renderTimePickSkeletons(container) {
  container.replaceChildren();
  for (let i = 0; i < 4; i++) {
    const sk = el("div", { class: "rec-card skeleton", "aria-hidden": "true" });
    sk.append(el("div", { class: "sk-line sk-lg" }), el("div", { class: "sk-line sk-md" }), el("div", { class: "sk-line sk-sm" }));
    container.appendChild(sk);
  }
}

let recommendationRequest = 0;
async function loadTimeRecommendations() {
  const request = ++recommendationRequest;
  const head = document.getElementById("time-picks-head");
  const container = document.getElementById("time-picks");
  if (!head || !container) return;

  renderTimePickSkeletons(container);
  head.hidden = false;

  try {
    const cityParam = encodeURIComponent(state.profile?.city || state.city || "Bengaluru");
    const threadParam = encodeURIComponent(state.threadId || "");
    const data = await apiFetch(`/api/recommendations?city=${cityParam}&thread_id=${threadParam}&limit=4`);
    if (request !== recommendationRequest) return;
    const greetingEl = document.getElementById("hero-greeting");
    const headlineEl = document.getElementById("hero-headline");
    if (greetingEl && data.greeting) greetingEl.textContent = data.greeting;
    if (headlineEl && data.subtitle) headlineEl.textContent = data.subtitle;

    const limParts = [data.city, data.effective_diet];
    if (data.excluded_allergens?.length) limParts.push(`no ${data.excluded_allergens.join(", ")}`);
    const budOp = data.budget_strict_lt ? "< " : "≤ ";
    limParts.push(`${budOp}${formatINR(data.effective_budget)}`);
    if (data.max_eta_minutes) limParts.push(`≤ ${data.max_eta_minutes}m`);
    if (data.min_spice != null) limParts.push(`spice ≥ ${data.min_spice}`);
    if (data.max_spice != null) limParts.push(`spice ≤ ${data.max_spice}`);

    document.getElementById("time-picks-title").textContent = data.heading || "Picked for now";
    document.getElementById("time-picks-sub").textContent = limParts.join(" · ");
    document.getElementById("time-picks-clock").textContent = data.ist_time || "";
    const resetBtn = document.getElementById("reset-filters-btn");
    if (resetBtn) resetBtn.hidden = !data.has_temporary_filters;

    container.replaceChildren();
    const items = data.items || [];
    if (!items.length) {
      container.appendChild(el("p", { class: "receipt-empty" }, "No open menu matches right now. Try adjusting your city or preferences."));
      return;
    }

    for (const item of items) {
      const card = el("article", { class: "rec-card" });
      const top = el("div", { class: "rec-top" });
      const vegDot = el("span", {
        class: `diet-dot ${item.veg_type}`,
        title: item.veg_type === "veg" ? (item.jain_friendly ? "Jain-friendly veg" : "Vegetarian") : item.veg_type,
      });
      top.append(vegDot, el("span", { class: "rec-price" }, formatINR(item.price)));
      card.appendChild(top);
      card.appendChild(el("h3", { class: "rec-title" }, item.name));
      card.appendChild(el("div", { class: "rec-meta" }, `${item.restaurant_name} · ★ ${item.rating}`));
      card.appendChild(el("div", { class: "rec-meta" }, `${item.eta_minutes} min est. · Spice ${item.spice_level}/5`));

      const algText = item.allergens?.length ? `Contains: ${item.allergens.join(", ")}` : "No tracked allergens listed";
      card.appendChild(el("div", { class: "rec-alg" }, algText));

      const btn = el("button", { class: "btn btn-secondary rec-cta", type: "button" }, "Order this");
      btn.addEventListener("click", () => {
        if (!state.busy) begin(`Order ${item.dish_id}`);
      });
      card.appendChild(btn);
      container.appendChild(card);
    }
  } catch {
    if (request !== recommendationRequest) return;
    // Keep homepage completely usable if recommendations fail to load
    head.hidden = true;
    container.replaceChildren();
  }
}

function wireEvents() {
  // Voice ordering & read-aloud controls
  bindMicButton({
    button: document.getElementById("start-mic-btn"),
    input: document.getElementById("start-input"),
    statusEl: document.getElementById("start-voice-status"),
    onAnnounce: announce,
  });
  bindMicButton({
    button: document.getElementById("chat-mic-btn"),
    input: document.getElementById("chat-input"),
    statusEl: document.getElementById("chat-voice-status"),
    onAnnounce: announce,
  });
  const langBtn = document.getElementById("voice-lang-btn");
  if (langBtn) {
    langBtn.textContent = getVoiceLang();
    langBtn.addEventListener("click", () => {
      const next = setVoiceLang(getVoiceLang() === "en-IN" ? "hi-IN" : "en-IN");
      langBtn.textContent = next;
      announce(`Voice language set to ${next === "hi-IN" ? "Hindi India" : "English India"}.`);
    });
  }
  const ttsBtn = document.getElementById("tts-toggle");
  if (ttsBtn) {
    if (!ttsSupported) {
      ttsBtn.disabled = true;
      ttsBtn.title = "Read-aloud not supported in this browser";
    } else {
      ttsBtn.addEventListener("click", () => {
        const next = setReadAloudEnabled(!isReadAloudEnabled());
        ttsBtn.setAttribute("aria-pressed", String(next));
        ttsBtn.classList.toggle("active", next);
        announce(next ? "Read-aloud enabled." : "Read-aloud muted.");
      });
    }
  }
  const resetBtn = document.getElementById("reset-filters-btn");
  if (resetBtn) {
    resetBtn.addEventListener("click", async () => {
      resetBtn.disabled = true;
      try {
        await apiFetch("/api/constraints/reset", { method: "POST", body: { thread_id: state.threadId } });
        state.preview = null;
        await refreshCartFromServer();
        announce("Reset temporary meal filters. Your dietary and allergy rules remain active.");
        await loadTimeRecommendations();
      } catch {
        const error = document.getElementById("start-error");
        error.hidden = false;
        error.textContent = "Could not reset filters. Please retry.";
      } finally {
        resetBtn.disabled = false;
      }
    });
  }

  document.getElementById("home-btn").onclick = document.getElementById("explore").onclick = () => showDiscover(true);
  document.getElementById("resume").onclick = () => showDiscover(false);
  document.getElementById("preferences").onclick = () => begin("");
  document.getElementById("start-form").onsubmit = e => {
    e.preventDefault();
    const msg = document.getElementById("start-input").value.trim();
    if (msg) begin(msg);
  };
  document.querySelectorAll("[data-ask]").forEach(btn => btn.onclick = () => begin(btn.dataset.ask));
  const cities = document.getElementById("cities");
  for (const name of ["Bengaluru", "Mumbai", "Pune", "Chennai", "Delhi", "Hyderabad"]) {
    const btn = document.createElement("button");
    btn.value = btn.textContent = name;
    btn.className = "btn btn-secondary";
    document.getElementById("city-options").append(btn);
  }
  cities.onclose = () => {
    if (cities.returnValue && cities.returnValue !== "close") {
      state.city = cities.returnValue;
      renderHeader();
      loadTimeRecommendations();
    }
  };

  document.getElementById("chat-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const input = document.getElementById("chat-input");
    const msg = input.value.trim();
    if (!msg) return;
    input.value = "";
    runChatTurn(msg, null);
  });

  document.getElementById("profile-btn").addEventListener("click", () => openAccount("login"));
  document.getElementById("area-btn").onclick = () => state.user ? openAccount() : cities.showModal();
  document.getElementById("banner-login-btn").addEventListener("click", () => openAccount("login"));
  document.getElementById("banner-signup-btn").addEventListener("click", () => openAccount("signup"));
  document.getElementById("orders-btn").addEventListener("click", handleOpenOrders);
  document.getElementById("usual-btn").addEventListener("click", () => runChatTurn("order my usual", null));

  document.getElementById("account-close").addEventListener("click", closeAccountModal);
  document.getElementById("account-backdrop").addEventListener("click", closeAccountModal);
  document.getElementById("orders-close").addEventListener("click", closeOrdersModal);
  document.getElementById("orders-backdrop").addEventListener("click", closeOrdersModal);
  document.getElementById("mobile-cart-toggle").addEventListener("click", openCartSheet);
  document.getElementById("cart-sheet-close").addEventListener("click", closeCartSheet);
  document.getElementById("cart-sheet-backdrop").addEventListener("click", closeCartSheet);

  window.addEventListener("keydown", (e) => {
    if (e.key === "Tab") {
      const dialog = document.querySelector('.modal:not([hidden]),.sheet:not([hidden])');
      if (dialog) {
        const nodes = [...dialog.querySelectorAll('button:not(:disabled),input,select')].filter(x => x.getClientRects().length);
        if (nodes.length && (!dialog.contains(document.activeElement) ||
          document.activeElement === (e.shiftKey ? nodes[0] : nodes.at(-1)))) {
          e.preventDefault();
          (e.shiftKey ? nodes.at(-1) : nodes[0]).focus();
        }
      }
    }
    if (e.key === "Escape") {
      if (!document.getElementById("cart-sheet").hidden) closeCartSheet();
      else if (!document.getElementById("orders-modal").hidden) closeOrdersModal();
      else if (!document.getElementById("account-modal").hidden) closeAccountModal();
    }
  });
}

wireEvents();
setBusy(true);
refreshSessionAndData().finally(() => {
  setBusy(false);
  loadTimeRecommendations();
  if (state.cart?.items?.length || state.activeOrder) showDiscover(false);
});
apiFetch("/health").then(data => {
  if (data.storage === "temporary-demo") {
    const banner = document.createElement("div");
    banner.className = "temporary";
    banner.textContent = "Temporary demo · Sessions can reset. Use sample details only.";
    document.querySelector(".topbar").after(banner);
  }
}).catch(() => {});
