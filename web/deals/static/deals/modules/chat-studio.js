/* Deal Chat Studio: Phase Stepper, Execution Trace, EBITDA Bridge, and Interactive HITL Forms. */

import { element, exact, valueRow, isImeComposing, newClientMessageId } from "./api.js";

const PHASES = [
  { key: "intake", label: "1. Intake" },
  { key: "industry", label: "2. Industry" },
  { key: "peers", label: "3. Peers" },
  { key: "audit", label: "4. Audit" },
  { key: "completed", label: "5. Packet" },
];

export function renderPhaseStepper(container, phase, status) {
  if (!container) return;
  container.replaceChildren();
  const order = PHASES.map((p) => p.key);
  let activeIdx = order.indexOf(phase);
  if (status === "completed") activeIdx = order.length - 1;
  if (activeIdx < 0) activeIdx = 0;

  PHASES.forEach((step, idx) => {
    const pill = document.createElement("div");
    pill.className = "phase-step";
    if (status === "completed" || idx < activeIdx) {
      pill.classList.add("is-done");
    } else if (idx === activeIdx) {
      pill.classList.add("is-active");
      pill.setAttribute("aria-current", "step");
    }
    pill.textContent = step.label;
    container.appendChild(pill);
  });
}

export function renderTraceAccordion(container, traceSteps) {
  if (!container) return;
  container.replaceChildren();
  const steps = Array.isArray(traceSteps) ? traceSteps : [];
  if (steps.length === 0) {
    container.hidden = true;
    return;
  }
  container.hidden = false;

  const details = document.createElement("details");
  details.className = "trace-accordion";
  const summary = document.createElement("summary");
  const left = document.createElement("span");
  left.textContent = "Workflow details";
  summary.append(left);
  details.appendChild(summary);

  const ul = document.createElement("ul");
  ul.className = "trace-list";
  steps.forEach((step) => {
    const li = document.createElement("li");
    const tag = document.createElement("span");
    tag.className = "trace-node-tag";
    tag.textContent = String(step.node || "node");
    li.appendChild(tag);
    li.appendChild(document.createTextNode(" — " + String(step.detail || step.status || "")));
    ul.appendChild(li);
  });
  details.appendChild(ul);
  container.appendChild(details);
}

function bridge(parent, data) {
  if (!data) return;
  const values = element("dl", "", "values");
  valueRow(values, "Normalized EBITDA · " + (data.ebitda_period || "Unknown period") + " · USD",
    exact(data.normalized_ebitda));
  const breakdown = element("details");
  const lines = element("dl", "", "values");
  valueRow(lines, "Reported EBITDA", exact(data.reported_ebitda));
  valueRow(lines, "Net adjustments", exact(data.total_adjustments));
  for (const item of data.adjustment_items || []) valueRow(lines, item.description, exact(item.amount));
  breakdown.append(element("summary", "View adjustments"), lines);
  parent.append(values, breakdown);
}

function peerSelection(form, question, decision, btn, payload) {
  form.classList.add("workspace", "peer-layout");
  const min = payload.min_required || 3;
  const jump = element("a", "Jump to confirmation", "jump");
  jump.href = "#peer-choice";
  decision.id = "peer-choice";
  decision.tabIndex = -1;
  const head = element("div", "", "card-header");
  head.append(element("span", "Peer review", "note"), jump);
  question.prepend(head, element("h2", "Which companies should we include?"),
    element("p", "Choose at least " + min + " peers. We recommend 5.", "muted-note"));

  const candidates = element("section", "", "card candidates");
  const header = element("div", "", "card-header");
  const count = element("span", "", "note");
  count.setAttribute("role", "status");
  header.append(element("h3", "Comparable companies"), count);
  const scroll = element("div", "", "table-wrapper");
  scroll.tabIndex = 0;
  scroll.setAttribute("role", "region");
  scroll.setAttribute("aria-label", "Comparable companies");
  const table = element("table");
  const titles = table.createTHead().insertRow();
  for (const title of ["Ticker", "Rank", "Size", "Score"]) titles.append(element("th", title));
  const rows = table.createTBody();
  scroll.append(table);
  candidates.append(header, scroll);
  form.append(candidates);

  const input = element("input");
  input.id = "hitl-peers";
  input.value = (payload.selected_peers || []).join(", ");
  const label = element("label", "Selected tickers · separate with commas");
  label.append(input);
  const reasons = element("div");
  const error = element("p", "", "error-text");
  decision.append(label, reasons, error);
  const selected = () => new Set(input.value.split(",").map(x => x.trim().toUpperCase()).filter(Boolean));
  const scores = new Map((payload.peer_scores || []).map(row => [row.ticker, row]));
  const pool = new Set(payload.candidate_tickers || []);
  const controls = new Map();
  const rationale = new Map();

  for (const ticker of new Set([...selected(), ...scores.keys(), ...pool])) {
    const meta = scores.get(ticker) || {};
    const row = rows.insertRow();
    const label = element("label");
    const check = element("input");
    check.type = "checkbox";
    check.value = ticker;
    controls.set(ticker, check);
    label.append(check, ticker);
    row.insertCell().append(label);
    row.insertCell().textContent = meta.rank_order ?? "—";
    row.insertCell().textContent = (meta.ev_tier || "—").replaceAll("_", " ");
    const score = row.insertCell();
    if (meta.total_score != null) {
      const bar = element("meter");
      bar.max = 1;
      bar.value = Number(meta.total_score);
      bar.setAttribute("aria-hidden", "true");
      score.append(bar, String(meta.total_score));
    } else score.textContent = "—";
    check.onchange = () => {
      const chosen = selected();
      if (check.checked) chosen.add(ticker);
      else chosen.delete(ticker);
      input.value = [...chosen].join(", ");
      sync();
    };
  }
  candidates.append(element("p", "Score measures screening fit. A dash means unavailable.", "muted-note"));
  function sync() {
    const chosen = selected();
    for (const [ticker, check] of controls) check.checked = chosen.has(ticker);
    for (const [ticker, field] of rationale) {
      field.parentElement.hidden = !chosen.has(ticker);
      field.disabled = !chosen.has(ticker);
    }
    for (const ticker of chosen) {
      if (pool.has(ticker) || rationale.has(ticker)) continue;
      const label = element("label", "Why include " + ticker + " outside this industry?");
      const field = element("input");
      field.required = true;
      field.pattern = ".*\\S.*";
      field.dataset.outsideTicker = ticker;
      rationale.set(ticker, field);
      label.append(field);
      reasons.append(label);
    }
    count.textContent = chosen.size + " selected";
    btn.textContent = "Confirm " + chosen.size + " peers";
    btn.disabled = chosen.size < min;
    error.textContent = btn.disabled ? "Choose at least " + min + " different peers." : "";
  }
  input.oninput = sync;
  sync();
  return () => {
    const approved_peers = [...selected()];
    const outside = approved_peers.filter(t => !pool.has(t));
    if (!outside.length) return approved_peers;
    return { approved_peers, rationale: Object.fromEntries(outside.map(t => [t, rationale.get(t).value.trim()])) };
  };
}

function clarify(question, payload) {
  question.prepend(element("h2", "Confirm the missing information"));
  for (const prompt of payload.questions || []) question.append(element("p", prompt));
  const fields = payload.missing_fields || [];
  if (!fields.length) {
    const label = element("label", payload.structured ? 'Corrected fields, e.g. {"revenue":"12000000"}' : "Your answer");
    const input = element("input");
    input.required = true;
    input.onkeydown = event => {
      if (event.key === "Enter" && isImeComposing(event)) event.preventDefault();
    };
    label.append(input);
    question.append(label);
    return () => input.value.trim();
  }
  const pairs = fields.map(name => {
    const label = element("label", name.replaceAll("_", " "));
    const input = element(name === "ebitda_period" ? "select" : "input");
    if (name === "ebitda_period") {
      input.append(new Option("Choose a period", ""), new Option("FY"), new Option("LTM"));
    }
    input.required = true;
    label.append(input);
    question.append(label);
    return [name, input];
  });
  return () => Object.fromEntries(pairs.map(([name, input]) => [name, input.value.trim()]));
}

export function renderChatStudio({ data, canEdit, send, recover }) {
  renderPhaseStepper(document.getElementById("studio-phase-stepper"), data.phase, data.status);
  renderTraceAccordion(document.getElementById("studio-trace-box"), data.trace_steps);
  const log = document.getElementById("chat-log");
  log.replaceChildren();
  for (const m of data.messages || []) log.append(element("div", m.body, "msg msg-" + m.sender_type));

  const box = document.getElementById("chat-prompt-box");
  box.replaceChildren();
  const status = document.getElementById("run-status");
  const p = data.pending_action;
  status.textContent = "";
  if (!p || !canEdit) {
    status.textContent = p ? "Waiting for the assigned analyst." :
      data.needs_recovery ? "Interrupted run step pending recovery." :
      data.has_packet ? "Run complete. Open Report to inspect the frozen results." : "Run status: " + data.status;
    if (!p && canEdit && data.needs_recovery && typeof recover === "function") {
      const recBtn = element("button", "Recover pending step", "btn-secondary");
      recBtn.type = "button";
      recBtn.onclick = () => recover(recBtn);
      box.append(recBtn);
    }
    document.getElementById("conversation").open = true;
    return;
  }
  const form = element("form");
  const question = element("div", "", "card question");
  form.append(question);
  box.append(form);
  const payload = p.payload || {};
  if (payload.error) question.append(element("p", payload.error, "error-box"));
  for (const issue of payload.inconsistencies || []) question.append(element("p", issue, "warning"));
  const btn = element("button");
  btn.type = "submit";
  if (p.pending_reply) {
    question.append(element("h2", "Resume saved reply"), element("p", JSON.stringify(p.pending_reply.answer)), btn);
    btn.textContent = "Resume saved reply";
    form.onsubmit = event => { event.preventDefault(); send(btn, p.pending_reply); };
    return;
  }
  let answer;
  let decision = question;
  if (data.target_summary || payload.ebitda_summary) {
    bridge(question, { ...data.target_summary, ...payload.ebitda_summary });
  }
  if (p.action === "peer_review") {
    decision = element("div", "", "card decision");
    answer = peerSelection(form, question, decision, btn, payload);
    form.append(decision);
  } else if (p.action === "confirm_industry") {
    question.prepend(element("h2", "Which industry best describes this company?"));
    const label = element("label", "Industry for peer screening");
    const select = element("select");
    select.id = "hitl-industry";
    select.required = true;
    for (const id of payload.allowed || []) select.add(new Option(id.replaceAll("_", " "), id));
    select.value = payload.proposed || "";
    label.append(select);
    question.append(label);
    btn.textContent = "Confirm industry";
    answer = () => select.value;
  } else if (p.action === "intake_clarify") {
    answer = clarify(question, payload);
    btn.textContent = "Save answer";
  } else {
    question.append("This decision needs manual review.");
    return;
  }
  decision.append(btn);
  form.onsubmit = event => {
    event.preventDefault();
    if (!btn.disabled) send(btn, { client_message_id: newClientMessageId(), prompt_id: p.prompt_id, answer: answer() });
  };
}
