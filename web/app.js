// Twiggy Genie main ES module coordinator

import { apiFetch, streamSSE } from "./api.js";
import { appendUserMessage, createGenieTurnBlock, renderEmptyState, renderLimitsBar } from "./chat.js";
import { renderReceiptViews } from "./cart.js";
import { openAccountModal, openOrdersModal } from "./account.js";

const state = {
  user: null,
  profile: null,
  cart: null,
  preview: null,
  activeOrder: null,
  threadId: "web-default",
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
    areaLabel.textContent = `${state.profile.city} / Home`;
    const email = state.user.email || "TG";
    avatar.textContent = email.slice(0, 2).toUpperCase();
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
    areaLabel.textContent = "Sign in";
    avatar.textContent = "?";
    ordersBtn.hidden = true;
    authBanner.hidden = false;
    usualBar.hidden = true;
  }

  renderLimitsBar(document.getElementById("limits-bar"), state.profile, state.cart);
}

function renderAllReceipt() {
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

  const messagesEl = document.getElementById("messages");
  if (text) appendUserMessage(messagesEl, text);
  const turnBlock = createGenieTurnBlock(messagesEl);
  state.errorMsg = "";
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
              runChatTurn("", { type: "add_dish", dish_id: item.dish_id, quantity: item.quantity || 1, preview: true });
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
          announce(state.errorMsg);
          renderAllReceipt();
        }
      },
    });
  } catch (err) {
    state.errorMsg = err.message;
    turnBlock.setError(`Could not reach Genie: ${err.message}. Please retry.`);
    announce(`Error: ${err.message}`);
  } finally {
    setBusy(false);
    // Refresh cart after writes and reconnect
    await refreshCartFromServer();
    document.getElementById("chat-input").focus();
  }
}

function openAccount(initialTab = "login") {
  state.lastFocused = document.activeElement;
  openAccountModal({
    user: state.user,
    profile: state.profile,
    initialTab,
    onAuthChange: async (res) => {
      if (res && res.profile) {
        // Profile revision changes invalidate active previews server-side
        state.preview = null;
        state.threadId = `web-${Date.now()}`;
      }
      await refreshSessionAndData();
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

function wireEvents() {
  document.getElementById("chat-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const input = document.getElementById("chat-input");
    const msg = input.value.trim();
    if (!msg) return;
    input.value = "";
    runChatTurn(msg, null);
  });

  document.getElementById("profile-btn").addEventListener("click", () => openAccount("login"));
  document.getElementById("area-btn").addEventListener("click", () => openAccount("login"));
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
    if (e.key === "Escape") {
      if (!document.getElementById("cart-sheet").hidden) closeCartSheet();
      else if (!document.getElementById("orders-modal").hidden) closeOrdersModal();
      else if (!document.getElementById("account-modal").hidden) closeAccountModal();
    }
  });
}

wireEvents();
refreshSessionAndData();
