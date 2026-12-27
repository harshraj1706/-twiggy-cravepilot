// Chat column rendering: messages, evidence cards, tool pills, empty state & sample prompts.
// SECURITY: All untrusted text (dish/restaurant names, messages) is rendered via textContent only.

import { el, formatINR } from "./api.js";

const TOOL_LABELS = {
  search_restaurants: "Searched menus",
  get_menu: "Loaded menu",
  add_to_cart: "Updated cart",
  view_cart: "Refreshed cart",
  preview_order: "Built preview",
  place_order: "Checked approval & order",
  track_order: "Tracked order",
  cancel_order: "Cancelled order",
};

export function renderEmptyState(container, profile, onPromptClick) {
  container.replaceChildren();
  const box = el("div", { class: "empty-state" });
  const cityText = profile && profile.city ? `${profile.city} (${profile.diet}, ${formatINR(profile.budget)} budget)` : "Bengaluru (sign in to customize)";
  box.appendChild(el("h2", {}, "Does this meal fit my limits?"));
  box.appendChild(el("p", {}, `Active delivery area: ${cityText}. Try a request below or type in English or Hinglish.`));

  const prompts = el("div", { class: "sample-prompts" });
  const p1 = el("button", { class: "prompt-btn", type: "button" }, "Order something spicy under ₹300, here in 30 min. No peanuts.");
  p1.addEventListener("click", () => onPromptClick("order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian"));

  const p2 = el("button", { class: "prompt-btn", type: "button" }, "Teekha, bina moongfali — show me options");
  p2.addEventListener("click", () => onPromptClick("teekha, bina moongfali, show me options"));

  prompts.appendChild(p1);
  prompts.appendChild(p2);
  box.appendChild(prompts);
  container.appendChild(box);
}

export function appendUserMessage(container, text) {
  const empty = container.querySelector(".empty-state");
  if (empty) empty.remove();
  const bubble = el("div", { class: "msg-user" }, text);
  container.appendChild(bubble);
  container.scrollTop = container.scrollHeight;
  return bubble;
}

export function createGenieTurnBlock(container) {
  const empty = container.querySelector(".empty-state");
  if (empty) empty.remove();

  const wrap = el("article", { class: "msg-genie" });
  const row = el("div", { class: "msg-genie-row" });
  row.appendChild(el("span", { class: "genie-label" }, "Genie"));
  const textEl = el("p", { class: "msg-genie-text" }, "");
  const typing = el("span", { class: "typing-dots", "aria-label": "Genie is thinking" });
  typing.append(el("i"), el("i"), el("i"));
  row.appendChild(typing);
  row.appendChild(textEl);
  wrap.appendChild(row);

  const optionsEl = el("div", { class: "options-list", hidden: true });
  wrap.appendChild(optionsEl);

  const toolDetails = el("details", { class: "tool-details", hidden: true });
  const toolSummary = el("summary", { class: "tool-details-summary" }, "Steps taken");
  const toolsEl = el("div", { class: "tool-trail" });
  toolDetails.append(toolSummary, toolsEl);
  wrap.appendChild(toolDetails);

  const pillMap = new Map();
  let streamText = "";
  let toolCount = 0;

  container.appendChild(wrap);
  container.scrollTop = container.scrollHeight;

  return {
    appendText(delta, isError = false) {
      typing.hidden = true;
      streamText += delta;
      textEl.textContent = streamText.startsWith("Top ") && optionsEl.childElementCount && streamText.includes("eligible match(es)")
        ? "Here’s what fits your request. Choose a dish to review it in your cart."
        : streamText;
      if (isError) textEl.classList.add("error-text");
      container.scrollTop = Math.min(container.scrollHeight, wrap.offsetTop - container.offsetTop - 16);
    },
    getText() {
      return streamText;
    },
    finish() {
      typing.hidden = true;
    },
    setError(message) {
      typing.hidden = true;
      if (!streamText) {
        textEl.textContent = message;
        textEl.classList.add("error-text");
      }
      container.scrollTop = Math.min(container.scrollHeight, wrap.offsetTop - container.offsetTop - 16);
    },
    renderReplacePrompt(details, { onReplace, onKeep }) {
      const box = el("div", { class: "dish-card-actions" });
      const repBtn = el("button", { class: "btn btn-primary", type: "button" }, "Replace current cart");
      const keepBtn = el("button", { class: "btn btn-secondary", type: "button" }, "Keep existing cart");
      repBtn.addEventListener("click", () => {
        repBtn.disabled = true;
        keepBtn.disabled = true;
        onReplace(details);
      });
      keepBtn.addEventListener("click", () => {
        repBtn.disabled = true;
        keepBtn.disabled = true;
        box.replaceChildren(el("span", { class: "dish-meta" }, "Kept your existing cart."));
        if (onKeep) onKeep();
      });
      box.append(repBtn, keepBtn);
      wrap.appendChild(box);
      container.scrollTop = Math.min(container.scrollHeight, wrap.offsetTop - container.offsetTop - 16);
    },
    toolStart(tool, summary) {
      toolDetails.hidden = false;
      toolCount += 1;
      toolSummary.textContent = `Running ${toolCount} check${toolCount === 1 ? "" : "s"}…`;
      const pill = el("span", { class: "tool-pill pending", title: summary || tool }, `… ${TOOL_LABELS[tool] || tool}`);
      toolsEl.appendChild(pill);
      if (!pillMap.has(tool)) pillMap.set(tool, []);
      pillMap.get(tool).push(pill);
      container.scrollTop = Math.min(container.scrollHeight, wrap.offsetTop - container.offsetTop - 16);
    },
    toolEnd(tool, ok, durationMs, summary, errorCode) {
      toolDetails.hidden = false;
      const list = pillMap.get(tool) || [];
      const pill = list.shift();
      const label = TOOL_LABELS[tool] || tool;
      const msText = typeof durationMs === "number" ? ` (${durationMs} ms)` : "";
      const title = `${summary || label}${msText}`;
      if (pill) {
        pill.className = ok ? "tool-pill" : "tool-pill failed";
        pill.title = title;
        pill.textContent = ok ? `✓ ${label}${msText}` : `✕ ${errorCode || label}`;
      } else {
        const np = el("span", { class: ok ? "tool-pill" : "tool-pill failed", title }, ok ? `✓ ${label}${msText}` : `✕ ${errorCode || label}`);
        toolsEl.appendChild(np);
      }
      const doneCount = toolsEl.querySelectorAll(".tool-pill:not(.pending)").length;
      toolSummary.textContent = `${doneCount} verified tool step${doneCount === 1 ? "" : "s"}`;
      container.scrollTop = Math.min(container.scrollHeight, wrap.offsetTop - container.offsetTop - 16);
    },
    renderOptions(items, labelledAlternatives, { onSelectDish, onShowAlternatives, busyFn }) {
      if (!items || items.length === 0) return;
      optionsEl.hidden = false;
      optionsEl.replaceChildren();

      items.forEach((item, idx) => {
        const card = el("div", { class: idx === 0 && !labelledAlternatives ? "dish-card" : "dish-card alt-card" });

        const top = el("div", { class: "dish-card-top" });
        top.appendChild(el("h3", { class: "dish-name" }, item.name));
        top.appendChild(el("span", { class: "dish-price" }, formatINR(item.price)));
        const imageIndex = ["paneer butter masala", "masala dosa", "hakka noodles", "gulab jamun"].findIndex(term => item.name.toLowerCase().includes(term));
        if (imageIndex >= 0) card.appendChild(el("span", {class: "photo thumb food-" + imageIndex}));
        card.appendChild(top);

        const metaText = `${item.restaurant_name} · ★ ${item.rating} · ${item.eta_minutes} min · Spice ${item.spice_level}/5`;
        card.appendChild(el("div", { class: "dish-meta" }, metaText));

        const vegLabel = { veg: "Veg", egg: "Egg", nonveg: "Non-veg" }[item.veg_type] || item.veg_type;
        const jainTag = item.jain_friendly ? " • Jain-friendly" : "";
        const algText = item.allergens && item.allergens.length
          ? `Contains: ${item.allergens.join(", ")}`
          : "No tracked allergens listed";
        const evText = `${vegLabel}${jainTag} • ${algText} • ${item.prep_minutes} min prep + ${item.travel_minutes} min travel`;
        card.appendChild(el("div", { class: "dish-evidence" }, evText));

        const whyBox = el("div", { class: "dish-why-box", hidden: true },
          `Dish ID: ${item.dish_id} • Est. ETA ${item.eta_minutes} min (${item.distance_km} km, Haversine estimate at 20 km/h) • ` +
          `Leaves ${formatINR(item.remaining_budget)} in budget. Cross-contact cannot be guaranteed.`
        );
        card.appendChild(whyBox);

        const actions = el("div", { class: "dish-card-actions" });
        const whyBtn = el("button", { class: "link-btn", type: "button" }, "Why this dish?");
        whyBtn.addEventListener("click", () => {
          whyBox.hidden = !whyBox.hidden;
        });
        actions.appendChild(whyBtn);

        const pickBtn = el("button", { class: "pick btn btn-primary", type: "button" }, "Add to cart");
        pickBtn.addEventListener("click", () => {
          if (!busyFn?.()) onSelectDish(item);
        });
        pickBtn.dataset.dishId = item.dish_id;
        pickBtn.dataset.restaurant = item.restaurant_id;
        actions.appendChild(pickBtn);
        card.appendChild(actions);
        optionsEl.appendChild(card);
      });

      container.scrollTop = Math.min(container.scrollHeight, wrap.offsetTop - container.offsetTop - 16);
    },
  };
}

export function renderLimitsBar(container, profile, cart) {
  container.replaceChildren();
  if (!profile) return;
  const limits = (cart && cart.effective_limits) || {};
  const diet = limits.diet || profile.diet || "veg";
  const dietLabel = diet.charAt(0).toUpperCase() + diet.slice(1);
  container.appendChild(el("span", { class: "limit-chip" }, dietLabel));

  const algs = (limits.excluded_allergens && limits.excluded_allergens.length)
    ? limits.excluded_allergens
    : (profile.allergens || []);
  if (algs.length) {
    container.appendChild(el("span", { class: "limit-chip" }, `No ${algs.join(", ")}`));
  }

  const budget = limits.budget || profile.budget;
  const op = limits.budget_strict_lt ? "< " : "≤ ";
  container.appendChild(el("span", { class: "limit-chip" }, `${op}${formatINR(budget)}`));
}
