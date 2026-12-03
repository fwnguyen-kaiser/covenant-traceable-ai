/* CSRF-safe API client, numeric USD formatters, and DOM helpers. */

export function getCookie(name) {
  const parts = (document.cookie || "").split(";");
  for (const part of parts) {
    const trimmed = part.trim();
    if (trimmed.startsWith(name + "=")) {
      return decodeURIComponent(trimmed.slice(name.length + 1));
    }
  }
  return "";
}

export function newClientMessageId() {
  if (window.crypto && typeof window.crypto.randomUUID === "function") {
    return window.crypto.randomUUID();
  }
  return "msg-" + Date.now() + "-" + Math.random().toString(16).slice(2);
}

export async function apiFetch(url, options) {
  const opts = options || {};
  const headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
  if (opts.method && opts.method !== "GET") {
    headers["X-CSRFToken"] = getCookie("csrftoken");
  }
  const resp = await fetch(url, Object.assign({}, opts, { headers, credentials: "same-origin" }));
  const text = await resp.text();
  let payload = {};
  try {
    payload = text ? JSON.parse(text) : {};
  } catch (_e) {
    payload = { error: text };
  }
  if (!resp.ok) {
    const err = new Error(payload.error || ("HTTP " + resp.status));
    err.status = resp.status;
    err.payload = payload;
    throw err;
  }
  return payload;
}

export function showError(id, msg) {
  const el = document.getElementById(id);
  if (!el) return;
  el.hidden = !msg;
  el.textContent = msg;
  if (msg) el.scrollIntoView({ block: "nearest" });
}

export function exact(value) {
  if (value == null || value === "") return "Unknown";
  return String(value).replace(/^[+-]?\d+/, whole => whole.replace(/\B(?=(\d{3})+(?!\d))/g, ","));
}

export function element(tag, text = "", className = "") {
  const node = document.createElement(tag);
  node.textContent = text;
  node.className = className;
  return node;
}

export function valueRow(list, label, value) {
  const row = element("div");
  row.append(element("dt", label), element("dd", value));
  list.append(row);
}

export function confirmAction(title, subject, label) {
  const dialog = document.querySelector("dialog");
  document.getElementById("confirmation-title").textContent = title;
  document.getElementById("confirmation-text").textContent = subject;
  document.getElementById("confirm-action").textContent = label;
  dialog.returnValue = "";
  return new Promise(resolve => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true });
    dialog.showModal();
  });
}

export function numOrNull(val) {
  if (val === null || val === undefined || val === "") return null;
  const n = Number(val);
  return Number.isFinite(n) ? n : null;
}

const usd = new Intl.NumberFormat("en-US", {
  style: "currency", currency: "USD", notation: "compact",
  minimumFractionDigits: 0, maximumFractionDigits: 2,
});

export function formatShortUsd(val) {
  return val == null || val === "" ? "Unavailable" : usd.format(val);
}

export function isImeComposing(event) {
  return Boolean(event && (event.isComposing || event.keyCode === 229));
}
