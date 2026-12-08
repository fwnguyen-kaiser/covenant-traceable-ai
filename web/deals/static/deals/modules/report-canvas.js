/* Paper Pitchbook Report Canvas: KPI strip, SVG charts, notices, and safe Markdown sheet. */

import { apiFetch, confirmAction, element, exact, formatShortUsd, numOrNull, showError, valueRow } from "./api.js";
import { renderPeerSpreadChart, renderValuationFootballField } from "./charts.js";
import { renderSafeMarkdown } from "./markdown.js";

function makeKpiCard(labelText, valueText, subText) {
  const card = document.createElement("div");
  card.className = "paper-kpi-card tabular";
  const lbl = document.createElement("div");
  lbl.className = "lbl";
  lbl.textContent = labelText;
  const val = document.createElement("div");
  val.className = "val";
  val.textContent = valueText;
  const sub = document.createElement("div");
  sub.className = "sub";
  sub.textContent = subText;
  card.append(lbl, val, sub);
  return card;
}

let renderSequence = 0;

function disclosures() {
  const fields = document.querySelectorAll("[data-disclosure]");
  return fields.length ? Object.fromEntries([...fields].map(f => [f.dataset.disclosure, f.value.trim()])) : undefined;
}

function ready(preview, status) {
  return preview?.integrity_ok === true && preview.status === status &&
    preview.report.unresolved_disclosures.length === 0;
}

function renderClientDeliverable(pkt, runId, clientPreview, identity, error) {
  const box = document.getElementById("client-deliverable-box");
  if (!box) return;
  const { edit, review, release } = document.body.dataset;
  const meta = document.getElementById("client-deliverable-meta");
  const actions = document.getElementById("client-deliverable-actions");
  const mdEl = document.getElementById("client-preview-md");
  actions.replaceChildren();
  box.hidden = false;
  if (!clientPreview) {
    mdEl.replaceChildren();
    meta.textContent = "Client approval is paused. " + error;
    const retry = element("button", "Reload preview", "btn-secondary");
    retry.onclick = () => location.reload();
    actions.append(retry);
    return;
  }
  const previous = ["changes_requested", "outdated"].includes(clientPreview.status) ? clientPreview.resolutions : {};
  const issues = new Set([...clientPreview.report.unresolved_disclosures, ...Object.keys(previous || {})]);
  for (const issue of issues) {
    const label = element("label", issue + " · Explain the limitation and its effect for the client");
    if (edit === "yes") {
      const field = element("textarea");
      field.dataset.disclosure = issue;
      field.value = previous?.[issue] || "";
      field.required = true;
      field.maxLength = 500;
      label.append(field);
    }
    actions.append(label);
  }
  meta.textContent = [
    `v${clientPreview.client_version}`,
    clientPreview.renderer_version,
    String(clientPreview.status || "draft").replaceAll("_", " ").toUpperCase(),
    String(clientPreview.content_hash || "").slice(0, 19),
  ].filter(Boolean).join(" · ");
  renderSafeMarkdown(mdEl, clientPreview.content_md || "");

  async function applyClientAction(payload) {
    actions.inert = true;
    showError("decision-error", "");
    try {
      await apiFetch(`/api/runs/${runId}/client-review`, {
        method: "POST",
        body: JSON.stringify({
          digest: pkt.digest,
          client_version: clientPreview.client_version,
          client_content_hash: clientPreview.content_hash,
          ...payload,
        }),
      });
      location.reload();
    } catch (err) {
      actions.inert = false;
      showError("decision-error", err.message);
    }
  }

  if (pkt.review_status === "released" && clientPreview.needs_client_review) {
    meta.textContent += " · Fresh client review required before download";
    const cStatus = clientPreview.status;
    if (edit === "yes" && ["outdated", "unreviewed_legacy", "changes_requested", "draft"].includes(cStatus)) {
      const btn = element("button", "Submit client version");
      btn.onclick = () => applyClientAction({ action: "submit", disclosures: disclosures() });
      actions.append(btn);
    }
    if (review === "yes" && ready(clientPreview, "submitted")) {
      const label = element("label", "Client review comment (required for changes)");
      const comment = element("textarea");
      label.append(comment);
      const approve = element("button", "Approve client deliverable");
      const revise = element("button", "Request client changes", "btn-secondary");
      approve.onclick = () => applyClientAction({ action: "approve", comment: comment.value.trim() });
      revise.onclick = () => {
        if (!comment.value.trim()) {
          showError("decision-error", "Provide a comment explaining requested client deliverable changes.");
          comment.focus();
          return;
        }
        applyClientAction({ action: "request_changes", comment: comment.value.trim() });
      };
      actions.append(label, approve, revise);
    }
    if (release === "yes" && ready(clientPreview, "reviewed")) {
      const btn = element("button", "Release client deliverable");
      const ack = element("input");
      if (pkt.audit_verdict === "warn") {
        btn.disabled = true;
        ack.type = "checkbox";
        const label = element("label", "", "check");
        label.append(ack, "I acknowledge the audit findings for this client deliverable.");
        actions.append(label);
        ack.onchange = () => { btn.disabled = !ack.checked; };
      }
      btn.onclick = async () => {
        if (await confirmAction("Release client deliverable?", identity, "Confirm client release")) {
          applyClientAction({ action: "release", acknowledge_warnings: ack.checked });
        }
      };
      actions.append(btn);
    }
  } else if (release === "yes" && pkt.review_status === "released" && clientPreview.can_download) {
    const dl = element("a", "Download client report (.md)", "btn");
    dl.href = `/api/runs/${runId}/client-report?version=${clientPreview.client_version}`;
    dl.id = "btn-download-client-report";
    actions.append(dl);
  }
  box.hidden = false;
}

function decisions(pkt, runId, identity, clientPreview) {
  const actions = document.getElementById("report-actions");
  const heading = document.getElementById("decision-heading");
  const status = pkt.review_status;
  const events = pkt.review_events || [];
  const { edit, review, release, user } = document.body.dataset;
  const acted = stage => events.some(e => e.actor_id === user && e.stage === stage);
  actions.replaceChildren();
  heading.textContent = status === "released" && clientPreview?.can_download
    ? "Released for client delivery" : "Review status";
  document.getElementById("decision-id").textContent = identity;
  document.getElementById("review-comment").textContent = pkt.review_comment || "";
  document.getElementById("review-history").replaceChildren(...events.map(e =>
    element("li", [e.stage.replaceAll("_", " "), e.actor_email, e.created_at, e.comment].filter(Boolean).join(" · "))));
  if (!events.length) document.getElementById("review-history").append(element("li", "No decisions recorded."));

  async function apply(action, body = {}) {
    actions.inert = true;
    showError("decision-error", "");
    try {
      await apiFetch("/api/runs/" + runId + "/" + action, {
        method: "POST",
        body: JSON.stringify({
          digest: pkt.digest,
          ...(clientPreview ? {
            client_version: clientPreview.client_version,
            client_content_hash: clientPreview.content_hash,
          } : {}),
          ...body,
        }),
      });
      location.reload();
    } catch (err) {
      if ([401,403,404].includes(err.status)) {
        location.replace("/");
      } else if (err.status === 400 || err.status === 422) {
        actions.inert = false;
        showError("decision-error", err.message);
      } else {
        actions.replaceChildren();
        showError("decision-error", err.message + " Reload to verify the current packet before continuing.");
      }
    }
  }

  const obsolete = ["outdated", "unreviewed_legacy"].includes(clientPreview?.status);
  if (edit === "yes" && (["draft", "changes_requested"].includes(status) ||
      (obsolete && ["submitted", "reviewed"].includes(status)))) {
    heading.textContent = obsolete ? "Submit updated client version" : status === "draft" ? "Draft report" : "Changes requested";
    if (status === "changes_requested") {
      actions.append(element("p", "For revised financials, open Profile and start a new run."));
    }
    const submit = element("button", status === "draft" ? "Submit for review" : "Resubmit this version");
    submit.disabled = !clientPreview;
    submit.onclick = () => {
      if (window.onbeforeunload) showError("decision-error", "Save or discard profile edits first.");
      else apply("submit", { disclosures: disclosures() });
    };
    actions.append(submit);
  }
  if (review === "yes" && status === "submitted" && !acted("submitted")) {
    heading.textContent = "Review this version";
    const label = element("label", "Comment (required for changes)");
    const comment = element("textarea");
    label.append(comment);
    const approve = element("button", "Mark reviewed");
    const revise = element("button", "Request changes", "btn-secondary");
    approve.disabled = !ready(clientPreview, "submitted");
    approve.onclick = () => apply("review", { comment: comment.value.trim() });
    revise.onclick = () => {
      if (!comment.value.trim()) {
        showError("decision-error", "Explain what the analyst needs to change.");
        comment.focus();
        return;
      }
      apply("request-changes", { comment: comment.value.trim() });
    };
    const buttons = element("div", "", "actions");
    buttons.append(approve, revise);
    actions.append(label, buttons);
  }
  if (release === "yes" && status === "reviewed" && !acted("submitted") && !acted("reviewed")) {
    heading.textContent = "Release for client delivery";
    if (!ready(clientPreview, "reviewed")) return;
    if (!["warn","pass"].includes(pkt.audit_verdict)) {
      actions.append(element("p", "The audit verdict prevents release."));
      return;
    }
    const btn = element("button", "Review release");
    const ack = element("input");
    if (pkt.audit_verdict === "warn") {
      btn.disabled = true;
      ack.type = "checkbox";
      ack.id = "ack-warn-" + runId;
      const label = element("label", "", "check");
      label.append(ack, "I acknowledge the audit findings for this version.");
      actions.append(label);
      ack.onchange = () => { btn.disabled = !ack.checked; };
    }
    btn.onclick = async () => {
      if (await confirmAction("Release this version?", identity, "Confirm release")) {
        apply("release", { acknowledge_warnings: ack.checked });
      }
    };
    actions.append(btn);
  }
}

export async function renderReportCanvas(runId) {
  const seq = ++renderSequence;
  const card = document.getElementById("report-card");
  card.hidden = true;
  const pkt = await apiFetch("/api/runs/" + runId + "/report");
  let clientPreview = null;
  let previewError = "";
  try {
    const preview = await apiFetch("/api/runs/" + runId + "/client-preview");
    const bytes = new TextEncoder().encode(preview.content_md);
    const hash = await crypto.subtle.digest("SHA-256", bytes);
    const hex = Array.from(new Uint8Array(hash), x => x.toString(16).padStart(2, "0")).join("");
    if (preview.run_id !== runId || preview.packet_digest !== pkt.digest ||
        preview.client_version !== pkt.client_report?.client_version ||
        preview.content_hash !== pkt.client_report?.content_hash ||
        preview.review_status !== pkt.review_status || !Number.isSafeInteger(preview.client_version) ||
        preview.client_version < 1 || !preview.content_md || !preview.integrity_ok ||
        !Array.isArray(preview.report?.unresolved_disclosures) || preview.content_hash !== "sha256:" + hex) {
      throw new Error("Client preview could not be verified for this version.");
    }
    clientPreview = preview;
  } catch (err) {
    previewError = err.message || "Client preview unavailable.";
  }
  if (seq !== renderSequence) return;
  const profile = pkt.company_profile || {};
  const name = profile.company_name || "Unnamed target";
  const version = document.body.dataset.version;
  const status = pkt.review_status.replaceAll("_", " ");
  const identity = [name, "Run " + runId.slice(0, 8), "Profile v" + version,
    "Packet " + pkt.digest.slice(0, 12), "Audit " + String(pkt.audit_verdict || "unknown").toUpperCase()].join(" · ");
  card.dataset.status = status;
  document.getElementById("report-meta").textContent =
    [status.toUpperCase(), "Run " + runId.slice(0,8), "v" + version, profile.ebitda_period, "USD"].filter(Boolean).join(" · ");
  document.getElementById("packet-name").textContent = name;
  const values = document.getElementById("exact-values");
  values.replaceChildren();
  valueRow(values, "Run", runId);
  valueRow(values, "SHA-256", pkt.digest);
  valueRow(values, "Method", pkt.method_version || "Unrecorded");
  for (const [key, title] of [["ev","Enterprise value"], ["equity","Equity value"]]) {
    for (const [field, label] of [["mid","median-based"],["low","low"],["high","high"],["arithmetic_midpoint","arithmetic midpoint"]]) {
      const value = pkt.valuation?.[key + "_" + field];
      if (value != null) valueRow(values, title + " · " + label, exact(value));
    }
  }
  valueRow(values, "Total debt", exact(profile.total_debt));
  valueRow(values, "Cash", exact(profile.cash));
  const sales = pkt.valuation?.implied_ev_by_sales;
  if (sales) {
    for (const [key, label] of [["ev_low","low"], ["ev_mid","median-based"], ["ev_high","high"]]) {
      valueRow(values, "Enterprise value by sales · " + label, exact(sales[key]));
    }
  }
  for (const [ticker, multiple] of Object.entries(pkt.valuation?.multiples_used || {})) {
    valueRow(values, ticker + " · EV / EBITDA", exact(multiple));
  }

  const kpiGrid = document.getElementById("report-kpi-grid");
  if (kpiGrid) {
    kpiGrid.replaceChildren();
    const v = pkt.valuation || {};
    const medMult = numOrNull(v?.peer_stats?.ev_ebitda?.median);
    const p25 = numOrNull(v?.peer_stats?.ev_ebitda?.p25);
    const p75 = numOrNull(v?.peer_stats?.ev_ebitda?.p75);
    const evArith = numOrNull(v.ev_arithmetic_midpoint);
    const eqMid = v.equity_mid !== null && v.equity_mid !== undefined ? formatShortUsd(v.equity_mid) : "Unavailable";
    const eqArith = numOrNull(v.equity_arithmetic_midpoint);
    const eqSub =
      v.equity_mid !== null && v.equity_mid !== undefined
        ? formatShortUsd(v.equity_low) + " – " + formatShortUsd(v.equity_high) +
          (eqArith !== null ? ` · Range midpoint ${formatShortUsd(v.equity_arithmetic_midpoint)}` : "")
        : "Total debt: " + exact(profile.total_debt) + " · Cash: " + exact(profile.cash);

    const sensMed = numOrNull(v?.sensitivity?.excluding_statistical_outliers?.ev_ebitda_median);
    const multSub =
      p25 !== null && p75 !== null
        ? `P25 ${p25.toFixed(2)}x · P75 ${p75.toFixed(2)}x` +
          (sensMed !== null ? ` · Excluding outliers ${sensMed.toFixed(2)}×` : "")
        : "Comparable cohort";

    kpiGrid.append(
      makeKpiCard(
        "Median-based enterprise value",
        formatShortUsd(v.ev_mid),
        formatShortUsd(v.ev_low) + " – " + formatShortUsd(v.ev_high) +
          (evArith !== null ? ` · Range midpoint ${formatShortUsd(v.ev_arithmetic_midpoint)}` : "")
      ),
      makeKpiCard(
        "Median EV / EBITDA",
        medMult !== null ? medMult.toFixed(2) + "x" : "N/A",
        multSub
      ),
      makeKpiCard("Median-based equity value", eqMid, eqSub)
    );
  }

  renderValuationFootballField(document.getElementById("report-chart-football"), pkt.valuation);
  renderPeerSpreadChart(document.getElementById("report-chart-peers"), pkt.valuation);
  renderSafeMarkdown(document.getElementById("report-md"), pkt.explanation || "");

  const notices = document.getElementById("report-notices");
  const items = [
    ...(pkt.review_notices || []), ...(pkt.inconsistencies || []),
    ...(pkt.audit_findings || []).map(f => f.message || String(f)),
  ];
  if (pkt.valuation?.equity_mid == null) items.push("Enterprise value only. Total debt: " +
    exact(profile.total_debt) + " · Cash: " + exact(profile.cash));
  if (!items.length && pkt.audit_verdict === "warn") items.push("Audit warning. Inspect the analysis and sources before release.");
  for (const [ticker, failure] of Object.entries(pkt.screening_failures || {})) {
    items.push(ticker + " (screening): " + failure.message);
  }
  for (const [ticker, reason] of Object.entries(pkt.failed_peers || {})) {
    items.push(ticker + " (valuation): " + reason);
  }
  notices.querySelector("ul").replaceChildren(
    ...[...new Set(items)].map((message) => {
      const li = document.createElement("li");
      li.textContent = message;
      return li;
    })
  );
  notices.hidden = items.length === 0;

  const exportsEl = document.getElementById("report-exports");
  exportsEl.replaceChildren();
  [
    { href: `/api/runs/${runId}/exports/xlsx`, label: "Download XLSX" },
    { href: `/api/runs/${runId}/exports/md`, label: "Markdown" },
    { href: `/api/runs/${runId}/exports/json`, label: "JSON" },
  ].forEach((linkSpec) => {
    const a = document.createElement("a");
    a.className = "btn btn-secondary";
    a.href = linkSpec.href;
    a.textContent = linkSpec.label;
    exportsEl.appendChild(a);
  });

  document.getElementById("export-title").textContent = "Internal exports only";
  decisions(pkt, runId, identity, clientPreview);
  renderClientDeliverable(pkt, runId, clientPreview, identity, previewError);
  card.hidden = false;
}
