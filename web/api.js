// API client & chunk-boundary-safe SSE parser for Twiggy Genie

export function getCookie(name) {
  const parts = document.cookie ? document.cookie.split(";") : [];
  for (const part of parts) {
    const [k, ...rest] = part.trim().split("=");
    if (k === name) return decodeURIComponent(rest.join("="));
  }
  return "";
}

export async function apiFetch(path, { method = "GET", body = undefined, headers = {} } = {}) {
  const opts = {
    method,
    credentials: "same-origin",
    headers: {
      Accept: "application/json",
      ...headers,
    },
  };
  if (method !== "GET" && method !== "HEAD") {
    const csrf = getCookie("twiggy_csrf");
    if (csrf) opts.headers["X-CSRF-Token"] = csrf;
  }
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch(path, opts);
  let data = null;
  const ct = resp.headers.get("content-type") || "";
  if (ct.includes("application/json")) {
    data = await resp.json();
  } else {
    const txt = await resp.text();
    data = { message: txt };
  }
  if (!resp.ok) {
    const err = new Error(
      (data && (data.message || (data.error && data.error.message) || data.detail)) ||
      `Request failed (${resp.status})`
    );
    err.status = resp.status;
    err.code = data && (data.code || (data.error && data.error.code));
    err.data = data;
    throw err;
  }
  return data;
}

/**
 * Parse SSE frames safely across arbitrary UTF-8 chunk boundaries.
 * Calls onEvent(eventName, parsedJsonData) for every complete frame.
 */
export async function streamSSE(path, { method = "POST", body = undefined, signal = undefined, onEvent }) {
  const headers = {
    Accept: "text/event-stream",
  };
  if (method !== "GET" && method !== "HEAD") {
    const csrf = getCookie("twiggy_csrf");
    if (csrf) headers["X-CSRF-Token"] = csrf;
  }
  const opts = {
    method,
    credentials: "same-origin",
    headers,
    signal,
  };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }

  const resp = await fetch(path, opts);
  if (!resp.ok) {
    let msg = `Request failed (${resp.status})`;
    try {
      const errData = await resp.json();
      msg = errData.message || (errData.error && errData.error.message) || errData.detail || msg;
    } catch {
      // ignore non-json error body
    }
    const err = new Error(msg);
    err.status = resp.status;
    throw err;
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  const processFrame = (rawFrame) => {
    if (!rawFrame.trim()) return;
    let eventName = "message";
    const dataLines = [];
    for (const line of rawFrame.split(/\r?\n/)) {
      if (line.startsWith(":")) continue; // comment/keepalive
      if (line.startsWith("event:")) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trimStart());
      }
    }
    if (dataLines.length === 0) return;
    const rawData = dataLines.join("\n");
    let parsed = rawData;
    try {
      parsed = JSON.parse(rawData);
    } catch {
      // leave as string
    }
    onEvent(eventName, parsed);
  };

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    // Split on blank line (\n\n or \r\n\r\n)
    let match;
    while ((match = buffer.match(/\r?\n\r?\n/)) !== null) {
      const frame = buffer.slice(0, match.index);
      buffer = buffer.slice(match.index + match[0].length);
      processFrame(frame);
    }
  }
  buffer += decoder.decode();
  if (buffer.trim()) {
    processFrame(buffer);
  }
}

export function formatINR(amount) {
  const n = Number(amount || 0);
  return `₹${Math.round(n).toLocaleString("en-IN")}`;
}

export function el(tag, attrs = {}, text = "") {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "hidden") node.hidden = Boolean(v);
    else if (k === "disabled") node.disabled = Boolean(v);
    else node.setAttribute(k, String(v));
  }
  if (text !== "") node.textContent = String(text);
  return node;
}
