import { apiFetch, confirmAction, exact, showError } from "./modules/api.js";
import { renderChatStudio } from "./modules/chat-studio.js";
import { renderReportCanvas } from "./modules/report-canvas.js";
import { initTheme } from "./modules/theme.js";

const byId = id => document.getElementById(id);

function initCaseList() {
  const form = byId("create-case-form");
  if (!form) return;
  const toggle = byId("new-case");
  toggle.onclick = byId("cancel-case").onclick = () => {
    form.hidden = !form.hidden;
    toggle.setAttribute("aria-expanded", String(!form.hidden));
    (form.hidden ? toggle : byId("new_company_name")).focus();
  };
  form.onsubmit = async event => {
    event.preventDefault();
    const btn = form.querySelector("[type=submit]");
    btn.disabled = true;
    try {
      const created = await apiFetch("/api/cases", {
        method: "POST", body: JSON.stringify({ company_name: byId("new_company_name").value.trim() }),
      });
      location.assign("/cases/" + created.case_id + "/");
    } catch (err) {
      showError("create-case-error", err.message);
      btn.disabled = false;
    }
  };
}

function sections(initial) {
  const buttons = document.querySelectorAll(".sections button");
  function select(id) {
    for (const button of buttons) {
      const section = button.getAttribute("aria-controls");
      byId(section).hidden = section !== id;
      if (section === id) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
    }
    const url = new URL(location.href);
    url.hash = "";
    url.searchParams.set("section", id);
    history.replaceState(null, "", url);
  }
  const requested = new URL(location.href).searchParams.get("section");
  for (const button of buttons) {
    const key = button.getAttribute("aria-controls");
    button.onclick = () => select(key);
    if (requested === key && !button.disabled) initial = key;
  }
  select(initial);
  return select;
}

function initProfile(caseId) {
  document.querySelectorAll(".values dd").forEach(el => { el.textContent = exact(el.textContent); });
  const form = byId("profile-version-form");
  if (!form) return;
  const save = form.querySelector("[type=submit]");
  const start = byId("btn-start-run");
  const version = Number(byId("prof_base_version").value);
  const fields = {
    company_name: "prof_company_name", industry: "prof_industry", geography: "prof_geography",
    ebitda_period: "prof_period", ebitda: "prof_ebitda", revenue: "prof_revenue",
    total_debt: "prof_debt", cash: "prof_cash", business_description: "prof_desc",
  };
  const values = () => Object.fromEntries(Object.entries(fields).map(([key, id]) =>
    [key, byId(id).value.trim() || null]));
  const original = values();
  const changes = () => Object.fromEntries(Object.entries(values()).filter(([key, v]) => v !== original[key]));
  function update() {
    const dirty = Object.keys(changes()).length > 0;
    save.disabled = !dirty;
    form.querySelector("[type=reset]").disabled = !dirty;
    if (start) {
      start.disabled = dirty;
      byId("unsaved").hidden = !dirty;
    }
    window.onbeforeunload = dirty ? () => true : null;
  }
  form.oninput = update;
  form.onreset = () => setTimeout(update, 0);
  update();

  form.onsubmit = async event => {
    event.preventDefault();
    const answers = version ? changes() : values();
    save.disabled = true;
    form.inert = true;
    try {
      await apiFetch("/api/cases/" + caseId + "/profiles", {
        method: "POST",
        body: JSON.stringify({ intake_answers: answers, base_version: version, partial: Boolean(version) }),
      });
      window.onbeforeunload = null;
      location.reload();
    } catch (err) {
      form.inert = false;
      showError("profile-error", err.message);
      const key = Object.keys(err.payload?.field_errors || {}).find(k => fields[k]);
      if (key) {
        const input = byId(fields[key]);
        input.setAttribute("aria-describedby", "profile-error");
        input.focus();
      }
      if (err.status === 409) {
        const compare = document.createElement("a");
        compare.href = "?section=profile";
        compare.target = "_blank";
        compare.rel = "noopener";
        compare.textContent = "Open latest version in another tab";
        byId("profile-error").append(" ", compare);
      }
      update();
    }
  };
  if (start) start.onclick = async () => {
    start.disabled = true;
    start.textContent = "Starting run…";
    try {
      const data = await apiFetch("/api/cases/" + caseId + "/runs", {
        method: "POST", body: JSON.stringify({ base_version: version }),
      });
      location.assign("?run_id=" + encodeURIComponent(data.run_id));
    } catch (err) {
      showError("case-banner", err.message);
      start.textContent = "Start run with v" + version;
      update();
    }
  };
}

function initCaseDetail(caseId, runId) {
  initProfile(caseId);
  const reportButton = document.querySelector('[aria-controls="report"]');
  const select = sections(!runId ? "profile" : reportButton.disabled ? "agent" : "report");
  const canEdit = document.body.dataset.edit === "yes";
  const name = byId("case-title").textContent;
  for (const action of ["archive", "restore", "delete"]) {
    const btn = byId("btn-" + action + "-case");
    if (!btn) continue;
    btn.onclick = async () => {
      if (window.onbeforeunload) {
        showError("case-banner", "Save or discard profile edits first.");
        return;
      }
      const deleting = action === "delete";
      if (!await confirmAction(btn.textContent + "?", name + (deleting ? " will be permanently deleted." : ""), btn.textContent)) return;
      btn.disabled = true;
      try {
        await apiFetch("/api/cases/" + caseId + (deleting ? "" : "/" + action), {
          method: deleting ? "DELETE" : "POST",
        });
        if (deleting) location.assign("/");
        else location.reload();
      } catch (err) {
        showError("case-banner", err.message);
        btn.disabled = false;
      }
    };
  }

  if (!runId) return;
  const url = new URL(location.href);
  url.searchParams.set("run_id", runId);
  history.replaceState(null, "", url);
  // A run owns the document and its pending requests. Back and reload use the pinned URL.
  const selector = byId("run-selector");
  selector.onchange = () => {
    const next = selector.value;
    selector.value = runId;
    location.assign("?run_id=" + encodeURIComponent(next));
  };
  window.addEventListener("pageshow", event => {
    selector.value = runId;
    if (event.persisted) location.reload();
  });

  const endpoint = "/api/runs/" + runId;
  async function render(data, advanced = false) {
    if (data.run_id !== runId) throw new Error("Run identity mismatch. Reload before continuing.");
    if ((data.profile_id || "") !== selector.dataset.profileId) {
      location.replace("?run_id=" + encodeURIComponent(runId));
      return;
    }
    renderChatStudio({ data, canEdit, send, recover });
    reportButton.disabled = !data.has_packet;
    if (data.has_packet) {
      if (advanced && !byId("agent").hidden) select("report");
      await renderReportCanvas(runId);
      selector.selectedOptions[0].textContent = runId.slice(0, 8) + " · v" +
        document.body.dataset.version + " · " + byId("report-card").dataset.status;
    }
    if (advanced) {
      const target = !byId("agent").hidden ? byId("agent").querySelector("h2") :
        !byId("report").hidden ? byId("packet-name") : null;
      if (target) {
        target.tabIndex = -1;
        target.focus();
      }
    }
  }
  async function recover(btn) {
    showError("chat-error", "");
    btn.disabled = true;
    byId("run-status").textContent = "Recovering run…";
    try {
      const result = await apiFetch(endpoint + "/recover", { method: "POST" });
      await render(result, true);
    } catch (err) {
      btn.disabled = false;
      showError("chat-error", err.message);
    }
  }
  async function send(btn, body) {
    if (window.onbeforeunload) {
      showError("chat-error", "Save or discard profile edits before answering this run.");
      return;
    }
    showError("chat-error", "");
    const box = byId("chat-prompt-box");
    box.inert = true;
    byId("run-status").textContent = "Saving response…";
    try {
      const result = await apiFetch(endpoint + "/messages", {
        method: "POST", body: JSON.stringify(body),
      });
      box.inert = false;
      await render(result, true);
    } catch (err) {
      showError("case-banner", err.message);
      try {
        const current = await apiFetch(endpoint);
        box.inert = false;
        if (current.pending_action?.prompt_id === body.prompt_id && !current.pending_action.pending_reply) {
          byId("run-status").textContent = "";
          btn.focus();
        } else {
          await render(current, true);
        }
      } catch (refreshError) {
        fail(refreshError);
      }
    }
  }
  function fail(err) {
    byId("report-card").hidden = true;
    byId("chat-prompt-box").replaceChildren();
    byId("run-status").textContent = "";
    if ([401,403,404].includes(err.status)) {
      location.replace("/");
      return;
    }
    showError("case-banner", err.message + " Reload to check the current run.");
  }
  byId("run-status").textContent = "Loading run…";
  apiFetch(endpoint).then(data => render(data)).catch(fail);
}

function initAdminConsole() {
  async function change(button, path, body) {
    showError("admin-error", "");
    button.disabled = true;
    try {
      await apiFetch("/api/admin/" + path, { method: "POST", body: JSON.stringify(body) });
      location.reload();
    } catch (err) {
      showError("admin-error", err.message);
      button.disabled = false;
    }
  }
  byId("admin-create-user").onsubmit = event => {
    event.preventDefault();
    change(event.currentTarget.querySelector("button"), "users", {
      email: byId("adm_email").value.trim(), password: byId("adm_password").value,
      role: byId("adm_role").value,
    });
  };
  document.querySelectorAll("[data-user-id]").forEach(btn => {
    btn.onclick = async () => {
      const email = btn.closest("tr").cells[0].textContent;
      const label = btn.textContent.trim();
      const permission = btn.hasAttribute("data-next-release");
      const scope = permission ? " · Account-wide release permission. Case assignment is also required." :
        " · Account access to this workspace.";
      if (!await confirmAction(label + "?", email + scope, label)) return;
      const userPath = "users/" + btn.dataset.userId;
      if (permission) change(btn, userPath + "/release-permission", { can_release_report: btn.dataset.nextRelease === "true" });
      else change(btn, userPath, { is_active: btn.dataset.nextActive === "true" });
    };
  });
  document.querySelectorAll("[data-admin-assign-case]").forEach(btn => {
    btn.onclick = async () => {
      const id = btn.dataset.adminAssignCase;
      const user = byId("assign-user-" + id);
      const role = byId("assign-role-" + id);
      if (!user.value || !role.value) {
        showError("admin-error", "Choose both a user and a case role.");
        (!user.value ? user : role).focus();
        return;
      }
      const company = btn.closest("tr").querySelector("strong").textContent;
      const scope = [company, user.selectedOptions[0].text, role.selectedOptions[0].text].join(" · ");
      const ownerNote = role.value === "analyst" ? " This analyst becomes the owner if the case is unowned." : "";
      if (!await confirmAction("Assign case access?", scope + ownerNote, "Assign")) return;
      change(btn, "cases/" + id + "/members", {
        user_id: user.value, role: role.value, set_owner_if_unowned: role.value === "analyst",
      });
    };
  });
}

initTheme();
const menu = document.querySelector(".nav-toggle");
if (menu) menu.onclick = () => menu.setAttribute("aria-expanded", String(menu.getAttribute("aria-expanded") !== "true"));
document.addEventListener("click", event => {
  document.querySelectorAll(".menu[open]").forEach(el => {
    if (!el.contains(event.target)) el.open = false;
  });
});
document.addEventListener("keydown", event => {
  if (event.key !== "Escape" || document.querySelector("dialog[open]")) return;
  const open = document.querySelector(".menu[open]");
  if (open) {
    open.open = false;
    open.querySelector("summary").focus();
  }
});
const { page, caseId, runId } = document.body.dataset;
if (page === "case-list") initCaseList();
if (page === "case-detail") initCaseDetail(caseId, runId);
if (page === "admin-console") {
  sections("users");
  initAdminConsole();
}
