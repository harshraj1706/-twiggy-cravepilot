// Receipt sidebar (desktop >= 960px) and mobile sticky bar + accessible cart sheet.

import { el, formatINR } from "./api.js";

function buildReceiptDOM({ cart, preview, activeOrder, busy, errorMsg, profile, handlers }) {
  const frag = document.createDocumentFragment();
  frag.appendChild(el("h2", { class: "receipt-title" }, activeOrder && !cart?.items?.length ? "Your order" : "Review order"));

  if (activeOrder && (!cart || !cart.items || cart.items.length === 0)) {
    const statusText = activeOrder.status === "CANCELLED"
      ? `Order cancelled (${activeOrder.order_id})`
      : activeOrder.status === "DELIVERED"
        ? `Delivered (${activeOrder.order_id})`
        : `Order ${activeOrder.status} (${activeOrder.order_id})`;
    const badge = el("div", { class: activeOrder.status === "CANCELLED" ? "receipt-status warn" : "receipt-status" }, statusText);
    frag.appendChild(badge);
    frag.appendChild(el("p", { class: "receipt-empty" },
      `Total ${formatINR(activeOrder.total)} • Food ETA est. ${activeOrder.eta_minutes} min (accelerated demo tracking).`
    ));
    const actions = el("div", { class: "receipt-actions" });
    const trackBtn = el("button", { class: "btn btn-secondary", type: "button" }, "Track live status");
    trackBtn.addEventListener("click", () => handlers.onOpenOrders(activeOrder.order_id));
    actions.appendChild(trackBtn);
    if (activeOrder.cancellable) {
      const cancelBtn = el("button", { class: "btn btn-danger", type: "button", disabled: busy }, "Cancel order");
      cancelBtn.addEventListener("click", () => handlers.onCancelOrder(activeOrder.order_id));
      actions.appendChild(cancelBtn);
    }
    frag.appendChild(actions);
    frag.appendChild(el("div", { class: "receipt-footnote" }, "Simulated order / No charge"));
    return frag;
  }

  const items = (cart && cart.items) || [];
  if (items.length === 0) {
    frag.appendChild(el("p", { class: "receipt-empty" }, "Your cart is empty. Ask Genie for a meal or tap a sample prompt."));
    frag.appendChild(el("div", { class: "receipt-footnote" }, "Simulated order / No charge"));
    return frag;
  }

  for (const item of items) {
    const row = el("div", { class: "receipt-item" });
    row.appendChild(el("div", { class: "receipt-item-name" }, `${item.quantity} × ${item.name}`));
    row.appendChild(el("div", { class: "receipt-item-sub" }, `${item.dish_id} / ${cart.restaurant_name || cart.restaurant_id}`));

    const remove = el("button", { class: "link-btn", type: "button", disabled: busy }, "Remove");
    remove.onclick = () => handlers.onRemoveDish(item.dish_id, cart.version);
    const qRow = el("div", { class: "receipt-qty-row" });
    const ctrls = el("div", { class: "qty-controls" });
    const minus = el("button", {
      class: "qty-btn",
      type: "button",
      disabled: busy,
      "aria-label": item.quantity <= 1 ? `Remove ${item.name}` : `Decrease quantity of ${item.name}`,
    }, "−");
    minus.addEventListener("click", () => {
      if (item.quantity <= 1) handlers.onRemoveDish(item.dish_id, cart.version);
      else handlers.onSetQty(item.dish_id, item.quantity - 1, cart.version);
    });

    const val = el("span", { class: "qty-val" }, String(item.quantity));

    const plus = el("button", {
      class: "qty-btn",
      type: "button",
      disabled: busy,
      "aria-label": `Increase quantity of ${item.name}`,
    }, "+");
    plus.addEventListener("click", () => handlers.onSetQty(item.dish_id, item.quantity + 1, cart.version));

    ctrls.appendChild(minus);
    ctrls.appendChild(val);
    ctrls.appendChild(plus);
    qRow.append(ctrls, remove);
    qRow.appendChild(el("span", { class: "receipt-line-price" }, formatINR(item.subtotal)));
    row.appendChild(qRow);
    frag.appendChild(row);
  }

  const totalRow = el("div", { class: "receipt-total-row" });
  totalRow.appendChild(el("span", {}, "Total"));
  totalRow.appendChild(el("span", {}, formatINR(cart.total)));
  frag.appendChild(totalRow);

  // Budget progress indicator (real profile/effective cap, zero invented fees)
  const cap = Number((cart.effective_limits && cart.effective_limits.budget) || (profile && profile.budget) || 0);
  if (cap > 0) {
    const pct = Math.min(100, Math.round((Number(cart.total) / cap) * 100));
    const over = cart.effective_limits?.budget_strict_lt ? cart.total >= cap : cart.total > cap;
    const meterWrap = el("div", { class: "budget-meter-wrap" });
    const meter = el("div", { class: "budget-meter", role: "progressbar", "aria-valuenow": String(pct), "aria-valuemin": "0", "aria-valuemax": "100", "aria-label": "Budget usage" });
    const fill = el("div", { class: over ? "budget-meter-fill over" : "budget-meter-fill" });
    fill.style.width = `${pct}%`;
    meter.appendChild(fill);
    const rem = cap - Number(cart.total);
    const noteText = over
      ? `Over ${formatINR(cap)} budget by ${formatINR(Math.abs(rem) + (cart.effective_limits?.budget_strict_lt ? 1 : 0))}`
      : `${formatINR(rem)} left in ${formatINR(cap)} budget`;
    meterWrap.append(meter, el("div", { class: over ? "budget-meter-label over" : "budget-meter-label" }, noteText));
    frag.appendChild(meterWrap);
  }

  const cityLabel = (profile && profile.city) || cart.restaurant_city || "Home";
  frag.appendChild(el("div", { class: "receipt-eta" }, `Home (${cityLabel}) • ${cart.eta_minutes} min estimated`));

  const isExpired = preview && preview.expires_at && new Date(preview.expires_at).getTime() <= Date.now();
  const statusEl = el("div", { class: isExpired ? "receipt-status warn" : "receipt-status" });
  if (isExpired) {
    statusEl.textContent = "Preview expired — refresh to approve";
  } else if (preview && preview.stage === 2) {
    statusEl.className = "receipt-status warn";
    statusEl.textContent = "Second confirmation required (>₹2,000)";
  } else if (preview) {
    statusEl.textContent = "Waiting for your approval";
  } else {
    statusEl.textContent = "Ready to review";
  }
  frag.appendChild(statusEl);
  if (preview?.address_summary) frag.appendChild(el("div", { class: "dish-meta" }, preview.address_summary));

  if (errorMsg) {
    frag.appendChild(el("div", { class: "receipt-error" }, errorMsg));
  }

  const actions = el("div", { class: "receipt-actions" });
  if (preview && !isExpired) {
    const label = preview.stage === 2
      ? `Confirm again: place ${formatINR(preview.total)}`
      : `Yes, place ${formatINR(preview.total)}`;
    const approveBtn = el("button", { class: "btn btn-approve", type: "button", disabled: busy }, label);
    approveBtn.addEventListener("click", () => handlers.onConfirmReview());
    actions.appendChild(approveBtn);
  } else {
    const reviewBtn = el("button", { class: "btn btn-approve", type: "button", disabled: busy },
      isExpired ? "Refresh expired preview" : `Review ${formatINR(cart.total)}`
    );
    reviewBtn.addEventListener("click", () => handlers.onPreviewCart());
    actions.appendChild(reviewBtn);
  }

  frag.appendChild(actions);
  frag.appendChild(el("div", { class: "receipt-footnote" }, "Simulated order / No charge"));
  return frag;
}

export function renderReceiptViews(state, handlers) {
  const desktop = document.getElementById("receipt-desktop-content");
  const mobile = document.getElementById("receipt-mobile-content");
  const bar = document.getElementById("mobile-cart-bar");
  const summary = document.getElementById("mobile-cart-summary");
  const cta = document.getElementById("mobile-cart-cta");

  desktop.replaceChildren(buildReceiptDOM({ ...state, handlers }));
  mobile.replaceChildren(buildReceiptDOM({ ...state, handlers }));

  const items = (state.cart && state.cart.items) || [];
  if (items.length > 0) {
    bar.hidden = false;
    summary.textContent = `${state.cart.item_count} in cart • ${formatINR(state.cart.total)}`;
    cta.textContent = state.preview ? (state.preview.stage === 2 ? "Review again" : "Review order") : "Review";
  } else if (state.activeOrder) {
    bar.hidden = false;
    summary.textContent = `Order ${state.activeOrder.status}`;
    cta.textContent = "Track";
  } else {
    bar.hidden = true;
  }
}
