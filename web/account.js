// Account modal (signup/login/logout/editable profile) and Orders modal with SSE timeline + polling fallback.

import { apiFetch, el, formatINR, streamSSE } from "./api.js";

const CITIES = ["Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune"];
const DIETS = ["veg", "jain", "eggetarian", "nonveg"];
const ALLERGENS = ["dairy", "egg", "gluten", "peanut", "shellfish", "soy", "tree_nut"];

export function openAccountModal({ user, profile, initialTab = "login", city = "Bengaluru", onAuthChange, onClose }) {
  const backdrop = document.getElementById("account-backdrop");
  const modal = document.getElementById("account-modal");
  const title = document.getElementById("account-modal-title");
  const body = document.getElementById("account-body");

  backdrop.hidden = false;
  modal.hidden = false;

  const close = () => {
    backdrop.hidden = true;
    modal.hidden = true;
    if (onClose) onClose();
  };

  if (user && profile) {
    title.textContent = "Your profile & limits";
    body.replaceChildren();

    const form = el("form", { class: "form-stack" });
    const errBox = el("div", { class: "receipt-error", hidden: true });
    form.appendChild(errBox);

    form.appendChild(el("div", { class: "dish-meta" }, user.kind === "guest" ? "Guest demo · Log out to sign in with an account." : `Signed in as ${user.email}`));

    // City
    const fCity = el("div", { class: "field" });
    fCity.appendChild(el("label", { for: "prof-city" }, "Delivery city"));
    const sCity = el("select", { id: "prof-city" });
    CITIES.forEach((c) => {
      const opt = el("option", { value: c }, c);
      if (profile.city === c) opt.selected = true;
      sCity.appendChild(opt);
    });
    fCity.appendChild(sCity);
    form.appendChild(fCity);

    // Address
    const fAddr = el("div", { class: "field" });
    fAddr.appendChild(el("label", { for: "prof-addr" }, "Address label (simulated)"));
    const iAddr = el("input", { id: "prof-addr", type: "text", value: profile.address || "" });
    sCity.onchange = () => { iAddr.value = ""; };
    fAddr.appendChild(iAddr);
    form.appendChild(fAddr);

    // Diet
    const fDiet = el("div", { class: "field" });
    fDiet.appendChild(el("label", { for: "prof-diet" }, "Dietary rule"));
    const sDiet = el("select", { id: "prof-diet" });
    DIETS.forEach((d) => {
      const opt = el("option", { value: d }, d);
      if (profile.diet === d) opt.selected = true;
      sDiet.appendChild(opt);
    });
    fDiet.appendChild(sDiet);
    form.appendChild(fDiet);

    // Budget
    const fBud = el("div", { class: "field" });
    fBud.appendChild(el("label", { for: "prof-budget" }, "Max order budget (INR)"));
    const iBud = el("input", { id: "prof-budget", type: "number", min: "50", max: "50000", step: "1", value: String(profile.budget || 1000) });
    fBud.appendChild(iBud);
    form.appendChild(fBud);

    // Allergens
    const fAlg = el("div", { class: "field" });
    fAlg.appendChild(el("label", {}, "Allergens to exclude"));
    const grid = el("div", { class: "checkbox-grid" });
    const algChecks = [];
    ALLERGENS.forEach((alg) => {
      const lab = el("label", { class: "checkbox-item" });
      const cb = el("input", { type: "checkbox", value: alg });
      if ((profile.allergens || []).includes(alg)) cb.checked = true;
      algChecks.push(cb);
      lab.appendChild(cb);
      lab.appendChild(el("span", {}, alg.replace("_", " ")));
      grid.appendChild(lab);
    });
    fAlg.appendChild(grid);
    form.appendChild(fAlg);

    const saveBtn = el("button", { class: "btn btn-primary", type: "submit" }, "Save profile");
    const logoutBtn = el("button", { class: "btn btn-danger", type: "button" }, "Log out");
    form.appendChild(saveBtn);
    form.appendChild(logoutBtn);

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      errBox.hidden = true;
      saveBtn.disabled = true;
      try {
        const res = await apiFetch("/api/profile", {
          method: "PATCH",
          body: {
            city: sCity.value,
            address: iAddr.value.trim(),
            diet: sDiet.value,
            budget: Number(iBud.value),
            allergens: algChecks.filter((c) => c.checked).map((c) => c.value),
          },
        });
        await onAuthChange(res);
        close();
      } catch (err) {
        errBox.hidden = false;
        errBox.textContent = err.message;
      } finally {
        saveBtn.disabled = false;
      }
    });

    logoutBtn.addEventListener("click", async () => {
      logoutBtn.disabled = true;
      try {
        await apiFetch("/api/auth/logout", { method: "POST" });
      } finally {
        await onAuthChange(null);
        close();
      }
    });

    body.appendChild(form);
    sCity.focus();
    return;
  }

  // Logged-out Login / Signup tabs
  let mode = initialTab;
  const renderForm = () => {
    title.textContent = mode === "signup" ? "Create account" : "Log in";
    body.replaceChildren();

    const tabs = el("div", { class: "tabs" });
    const tLogin = el("button", { class: mode === "login" ? "tab-btn active" : "tab-btn", type: "button" }, "Log in");
    const tSignup = el("button", { class: mode === "signup" ? "tab-btn active" : "tab-btn", type: "button" }, "Sign up");
    tLogin.addEventListener("click", () => { mode = "login"; renderForm(); });
    tSignup.addEventListener("click", () => { mode = "signup"; renderForm(); });
    tabs.appendChild(tLogin);
    tabs.appendChild(tSignup);
    body.appendChild(tabs);

    const form = el("form", { class: "form-stack" });
    const errBox = el("div", { class: "receipt-error", hidden: true });
    form.appendChild(errBox);

    const fEmail = el("div", { class: "field" });
    fEmail.appendChild(el("label", { for: "auth-email" }, "Email"));
    const iEmail = el("input", { id: "auth-email", type: "email", required: true, placeholder: "you@example.com" });
    fEmail.appendChild(iEmail);
    form.appendChild(fEmail);

    const fPass = el("div", { class: "field" });
    fPass.appendChild(el("label", { for: "auth-pass" }, mode === "signup" ? "Password (min 8 chars)" : "Password"));
    const iPass = el("input", { id: "auth-pass", type: "password", required: true, minlength: mode === "signup" ? "8" : "1" });
    iPass.autocomplete = mode === "signup" ? "new-password" : "current-password";
    fPass.appendChild(iPass);
    form.appendChild(fPass);

    let sCity, sDiet, iBud;
    if (mode === "signup") {
      const fCity = el("div", { class: "field" });
      fCity.appendChild(el("label", { for: "auth-city" }, "City"));
      sCity = el("select", { id: "auth-city" });
      CITIES.forEach((c) => sCity.appendChild(el("option", { value: c }, c)));
      sCity.value = city;
      fCity.appendChild(sCity);
      form.appendChild(fCity);

      const fDiet = el("div", { class: "field" });
      fDiet.appendChild(el("label", { for: "auth-diet" }, "Diet"));
      sDiet = el("select", { id: "auth-diet" });
      DIETS.forEach((d) => sDiet.appendChild(el("option", { value: d }, d)));
      fDiet.appendChild(sDiet);
      form.appendChild(fDiet);

      const fBud = el("div", { class: "field" });
      fBud.appendChild(el("label", { for: "auth-budget" }, "Budget (INR)"));
      iBud = el("input", { id: "auth-budget", type: "number", min: "50", max: "50000", value: "500" });
      fBud.appendChild(iBud);
      form.appendChild(fBud);
    }

    const submitBtn = el("button", { class: "btn btn-primary", type: "submit" }, mode === "signup" ? "Create account" : "Log in");
    form.appendChild(submitBtn);

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      errBox.hidden = true;
      submitBtn.disabled = true;
      try {
        const payload = mode === "signup"
          ? {
              email: iEmail.value.trim(),
              password: iPass.value,
              city: sCity.value,
              diet: sDiet.value,
              budget: Number(iBud.value),
              allergens: [],
            }
          : { email: iEmail.value.trim(), password: iPass.value };
        const res = await apiFetch(mode === "signup" ? "/api/auth/signup" : "/api/auth/login", {
          method: "POST",
          body: payload,
        });
        await onAuthChange(res);
        close();
      } catch (err) {
        errBox.hidden = false;
        errBox.textContent = err.message;
      } finally {
        submitBtn.disabled = false;
      }
    });

    body.appendChild(form);
    iEmail.focus();
  };
  renderForm();
}

export async function openOrdersModal({ onCancelOrder, onOrderUpdated }) {
  const backdrop = document.getElementById("orders-backdrop");
  const modal = document.getElementById("orders-modal");
  const body = document.getElementById("orders-body");

  backdrop.hidden = false;
  modal.hidden = false;
  body.replaceChildren(el("p", { class: "receipt-empty" }, "Loading orders…"));

  let activeAbort = null;
  let pollTimer = null;

  const stopStreams = () => {
    if (activeAbort) { activeAbort.abort(); activeAbort = null; }
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  };

  modal._stopOrderStreams = stopStreams;

  const renderList = (orders) => {
    body.replaceChildren();
    if (!orders || orders.length === 0) {
      body.appendChild(el("p", { class: "receipt-empty" }, "No orders yet. Once you place an order, live tracking appears here."));
      return;
    }
    body.appendChild(el("p", { class: "dish-meta" }, "Status progression uses accelerated demo time (0/15/35/60/90 s)."));

    for (const o of orders) {
      const card = el("div", { class: "order-card" });
      const head = el("div", { class: "order-head" });
      head.appendChild(el("strong", {}, o.order_id));
      head.appendChild(el("span", { class: o.status === "CANCELLED" ? "status-badge cancelled" : "status-badge" }, o.status));
      card.appendChild(head);

      const itemsSummary = (o.items || []).map((it) => `${it.quantity}× ${it.name}`).join(", ");
      card.appendChild(el("div", { class: "dish-meta" }, `${o.restaurant_name || o.restaurant_id} • ${itemsSummary}`));
      card.appendChild(el("div", { class: "dish-meta" }, `${formatINR(o.total)} • Food ETA est. ${o.eta_minutes} min`));

      if (o.timeline) {
        const steps = el("div", { class: "timeline-steps" });
        o.timeline.forEach((st) => {
          steps.appendChild(el("span", { class: st.reached ? "timeline-step reached" : "timeline-step" }, st.status.replace(/_/g, " ")));
        });
        card.appendChild(steps);
      }

      if (o.cancellable) {
        const actions = el("div", { class: "dish-card-actions" });
        const cBtn = el("button", { class: "btn btn-danger", type: "button" }, "Cancel order");
        cBtn.addEventListener("click", async () => {
          cBtn.disabled = true;
          await onCancelOrder(o.order_id);
          const refreshed = await apiFetch("/api/orders");
          renderList(refreshed.orders || []);
        });
        actions.appendChild(cBtn);
        card.appendChild(actions);
      }
      body.appendChild(card);
    }
  };

  try {
    const data = await apiFetch("/api/orders");
    const orders = data.orders || [];
    renderList(orders);

    // Subscribe via SSE to the newest active (non-terminal) order; fallback to polling on disconnect
    const active = orders.find((o) => !o.terminal);
    if (active) {
      activeAbort = new AbortController();
      const startPolling = () => {
        if (pollTimer || modal.hidden) return;
        pollTimer = setInterval(async () => {
          if (modal.hidden) { stopStreams(); return; }
          try {
            const fresh = await apiFetch(`/api/orders/${encodeURIComponent(active.order_id)}`);
            if (onOrderUpdated) onOrderUpdated(fresh);
            const all = await apiFetch("/api/orders");
            renderList(all.orders || []);
            if (fresh.terminal) stopStreams();
          } catch {
            // keep polling quietly
          }
        }, 4000);
      };

      streamSSE(`/api/orders/${encodeURIComponent(active.order_id)}/events`, {
        method: "GET",
        signal: activeAbort.signal,
        onEvent: async (evName, payload) => {
          if (evName === "order" && payload) {
            if (onOrderUpdated) onOrderUpdated(payload);
            const all = await apiFetch("/api/orders");
            renderList(all.orders || []);
            if (payload.terminal) stopStreams();
          }
        },
      }).catch(() => {
        if (!modal.hidden) startPolling();
      });
    }
  } catch (err) {
    body.replaceChildren(el("div", { class: "receipt-error" }, err.message));
  }
}
