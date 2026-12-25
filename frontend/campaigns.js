/* Campaign console: senders, brands, templates, campaigns, reporting. */
const $ = (id) => document.getElementById(id);

const MAPPING_FIELDS = [
  ["first_name", "First Name"],
  ["position", "Position / Job Title"],
  ["company_name", "Company Name"],
  ["personal_email", "Personal Email"],
  ["business_email", "Business Email"],
];

const SENDER_DEFAULTS = {
  smtp: {
    host: "",
    port: 587,
    security: "starttls",
    spfInclude: "",
    hostPlaceholder: "smtp.yourdomain.com",
    portPlaceholder: "465 or 587",
    imapHost: "",
    imapPort: 0,
    imapSecurity: "",
    imapHostPlaceholder: "imap.yourdomain.com",
    imapPortPlaceholder: "993",
    hint:
      "Using another email provider? Ask them for your outgoing mail server details. The server name is different from your email address.",
  },
  zoho: {
    host: "smtp.zoho.com",
    port: 465,
    security: "ssl",
    spfInclude: "include:zoho.com",
    hostPlaceholder: "smtp.zoho.com",
    portPlaceholder: "465",
    imapHost: "imap.zoho.com",
    imapPort: 993,
    imapSecurity: "ssl",
    imapHostPlaceholder: "imap.zoho.com",
    imapPortPlaceholder: "993",
    hint:
      "Use your Zoho email address and an app password from Zoho. Connection details are filled in for you.",
  },
  gmail: {
    host: "smtp.gmail.com",
    port: 465,
    security: "ssl",
    spfInclude: "include:_spf.google.com",
    hostPlaceholder: "smtp.gmail.com",
    portPlaceholder: "465",
    imapHost: "imap.gmail.com",
    imapPort: 993,
    imapSecurity: "ssl",
    imapHostPlaceholder: "imap.gmail.com",
    imapPortPlaceholder: "993",
    hint:
      "Use your Gmail address and an app password from Google. Two-step verification must be turned on.",
  },
};

// Four top tabs group the nine pages. Panel ids (page-<name>) and ?page= deep links are unchanged.
const GROUPS = {
  dashboard: { pages: ["dashboard"], home: "dashboard" },
  campaigns: { pages: ["campaigns", "campaign-detail", "templates"], home: "campaigns" },
  people: { pages: ["contacts", "senders", "sender-detail"], home: "contacts" },
  settings: { pages: ["settings", "whats-new"], home: "settings" },
};
const DETAIL_LIST_PAGE = { "campaign-detail": "campaigns", "sender-detail": "senders" };
const lastView = {};

const state = {
  campaigns: [],
  templates: [],
  senders: [],
  brands: [],
  contacts: [],
  contactsTotal: null,
  contactsTotalCapped: false,
  contactsOffset: 0,
  preflight: null,
  totals: {},
  limits: {},
  campaignDefaults: {},
  tab: "campaigns",
  editing: { campaign: null, template: null, sender: null, brand: null },
  mapping: {},
  preview: null,
  report: null,
  reportFilter: "all",
  testSenderId: "",
  dnsSenderId: "",
  lastTemplateInput: null,
  confirmResolve: null,
};

let toastTimer = null;
// Provider whose defaults are currently reflected in the sender form.
let activeSenderProvider = "smtp";

/* ------------------------------------------------------------------ */
/* Helpers                                                             */
/* ------------------------------------------------------------------ */

const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch])
  );

function formatApiError(data, fallback) {
  const payload = data && typeof data === "object" ? data : {};
  if (payload.error && payload.reference && !payload.detail) {
    return `${payload.error} (Reference: ${payload.reference})`;
  }
  return payload.detail || payload.message || fallback;
}

function resolveErrorText(messageOrError, fallback = "Something went wrong.") {
  if (typeof messageOrError === "string") return messageOrError;
  if (messageOrError && typeof messageOrError === "object") {
    return formatApiError(messageOrError.data, messageOrError.message || fallback);
  }
  return String(messageOrError ?? fallback);
}

function notify(message, type = "success") {
  const toast = $("toast");
  toast.textContent = resolveErrorText(message);
  toast.className = `toast${type === "error" ? " error" : ""}`;
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => toast.classList.add("hidden"), 4500);
}

function showNotice(message, type = "info") {
  const notice = $("console-notice");
  notice.textContent = resolveErrorText(message);
  notice.className = `notice${type === "error" ? " error" : type === "success" ? " info" : ""}`;
  notice.classList.remove("hidden");
}

function hideNotice() {
  $("console-notice").classList.add("hidden");
}

async function api(path, options = {}) {
  const config = { ...options };
  if (config.body && !(config.body instanceof FormData)) {
    config.headers = { "Content-Type": "application/json", ...(config.headers || {}) };
  }
  const response = await fetch(path, config);
  if (response.status === 401) {
    window.location.assign("/login?next=/campaigns");
    // Never settles, so callers do not flash an error toast mid-redirect.
    return new Promise(() => {});
  }
  let data = {};
  try {
    data = await response.json();
  } catch (error) {
    data = {};
  }
  if (!response.ok) {
    const label = `${(config.method || "GET").toUpperCase()} ${path.split("?")[0]}`;
    const payload = data && typeof data === "object" ? data : {};
    const message = formatApiError(
      payload,
      `Request failed (${response.status}) for ${label}.`
    );
    const requestError = new Error(message);
    requestError.status = response.status;
    requestError.data = payload;
    throw requestError;
  }
  return data;
}

async function withBusy(button, label, task) {
  const original = button.innerHTML;
  button.disabled = true;
  button.textContent = label;
  try {
    return await task();
  } catch (error) {
    notify(error, "error");
    return null;
  } finally {
    button.innerHTML = original;
    button.disabled = false;
  }
}

/* Serverless wake-up catch-up: Vercel sleeps, so opening the console wakes it. */

function timeAgo(value) {
  const then = Date.parse(value || "");
  if (!then) return "never";
  const seconds = Math.max(0, Math.round((Date.now() - then) / 1000));
  if (seconds < 60) return "just now";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} hr ago`;
  const days = Math.floor(hours / 24);
  return `${days} day${days === 1 ? "" : "s"} ago`;
}

function renderCatchupStatus(settings = {}) {
  const toggle = $("catchup-enabled");
  if (toggle && settings.serverless_catchup_enabled != null) {
    toggle.checked = Boolean(settings.serverless_catchup_enabled);
  }
  const status = $("catchup-status");
  const tick = settings.last_catchup_tick || "";
  if (status) {
    status.textContent = `Last check: ${timeAgo(tick)}`;
    status.title = tick
      ? new Date(tick).toLocaleString()
      : "No check has run yet.";
  }
  renderCatchupHealth(
    settings.serverless_catchup_enabled !== false,
    tick
  );
}

async function loadCatchupSettings() {
  try {
    renderCatchupStatus(await api("/api/settings/serverless"));
  } catch (error) {
    const status = $("catchup-status");
    if (status) status.textContent = "Last check: unavailable";
  }
}

async function wakeServer() {
  try {
    renderCatchupStatus(await api("/api/queue/wake", { method: "POST" }));
  } catch (error) {
    /* A failed wake must never block the rest of the dashboard. */
  }
}

function openModal(id) {
  $(id).classList.remove("hidden");
}

function closeModal(id) {
  $(id).classList.add("hidden");
}

function fmtDate(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function timeAgo(value) {
  if (!value) return "never";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "never";
  const seconds = Math.max(0, Math.round((Date.now() - date.getTime()) / 1000));
  if (seconds < 60) return "just now";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} hr ago`;
  const days = Math.round(hours / 24);
  return `${days} day${days === 1 ? "" : "s"} ago`;
}

const ZOHO_IMAP_HINT =
  "Zoho Free doesn't support checking this inbox for replies. Upgrade to Mail Lite, " +
  "or use an email plan that includes inbox access.";

function imapPlanHint(sender) {
  return sender?.provider === "zoho" && sender?.last_imap_error_kind === "auth"
    ? ZOHO_IMAP_HINT
    : "";
}

function connectionDetails(error) {
  return error
    ? `<details class="connection-details"><summary>Connection details</summary><span>${esc(
        error
      )}</span></details>`
    : "";
}

function securityLabel(security) {
  if (security === "ssl") return "Secure from the start";
  if (security === "starttls") return "Secure after connecting";
  if (security === "none") return "No security";
  return "Provider default";
}

function renderImapFailure(box, error, hint = "") {
  box.innerHTML =
    `<span>Couldn't check for replies. Check the email address and password.` +
    `${hint ? ` ${esc(hint)}` : ""}</span>${connectionDetails(error)}`;
}

function renderSenderImapHealth(sender) {
  const box = $("sender-imap-health");
  if (!box) return;
  if (!sender) {
    box.innerHTML = `<span class="muted small">Save the account, then check reply tracking.</span>`;
    return;
  }
  const parts = [
    `<span class="muted small">Checked: ${esc(timeAgo(sender.last_imap_checked_at))}</span>`,
  ];
  if (sender.last_imap_error) {
    parts.push(`<span class="imap-error">Reply tracking needs attention.</span>`);
    parts.push(connectionDetails(sender.last_imap_error));
  } else if (sender.imap_enabled) {
    parts.push(`<span class="imap-ok">No reply-tracking errors.</span>`);
  }
  const hint = imapPlanHint(sender);
  if (hint) parts.push(`<span class="imap-hint">${esc(hint)}</span>`);
  box.innerHTML = parts.join("");
}

function fillSelect(select, items, emptyLabel, labelFn, selected = "") {
  const options = [`<option value="">${esc(emptyLabel)}</option>`];
  for (const item of items) {
    options.push(
      `<option value="${esc(item.id)}"${item.id === selected ? " selected" : ""}>${esc(labelFn(item))}</option>`
    );
  }
  select.innerHTML = options.join("");
}

function statusChip(status) {
  const safe = esc(status || "draft");
  return `<span class="status-chip ${safe}">${safe.replace(/_/g, " ")}</span>`;
}

function senderLabel(sender) {
  return sender.name ? `${sender.email} · ${sender.name}` : sender.email;
}

/* Follow-up sequence builder: the wizard and the campaign Settings tab share it. */

const MAX_FOLLOWUPS = 5;

function sequenceRoot(container) {
  return container ? container.closest("[data-sequence]") : null;
}

function sequenceEnabledBox(container) {
  return sequenceRoot(container)?.querySelector("[data-sequence-enabled]") || null;
}

function refreshSequence(container) {
  if (!container) return;
  const root = sequenceRoot(container);
  const rows = [...container.querySelectorAll("[data-followup]")];
  rows.forEach((row, index) => {
    const title = row.querySelector(".sequence-step-title");
    if (title) title.textContent = `Follow-up ${index + 1}`;
    const marker = row.querySelector(".sequence-marker");
    if (marker) marker.textContent = String(index + 2);
    const remove = row.querySelector("[data-remove-followup]");
    if (remove) remove.setAttribute("aria-label", `Remove Follow-up ${index + 1}`);
  });
  if (!root) return;
  const box = root.querySelector("[data-sequence-enabled]");
  const add = root.querySelector("[data-add-followup]");
  if (add) {
    add.disabled = rows.length >= MAX_FOLLOWUPS;
    add.textContent = add.disabled ? "Follow-up limit reached (5)" : "+ Add Follow-up";
  }
  const hint = root.querySelector("[data-sequence-hint]");
  if (hint) {
    if (!rows.length) {
      hint.textContent = "No follow-ups yet — this campaign sends the initial email only.";
    } else if (box && !box.checked) {
      hint.textContent = `${rows.length} follow-up step(s) configured, but the sequence is disabled and will not send.`;
    } else {
      hint.textContent = `${rows.length} follow-up step(s) will send automatically after the initial email.`;
    }
  }
  root.classList.toggle("is-disabled", Boolean(box) && !box.checked);
}

function addFollowupRow(container, step = {}) {
  if (!container) return;
  if (container.querySelectorAll("[data-followup]").length >= MAX_FOLLOWUPS) {
    refreshSequence(container);
    return;
  }
  const delay = Math.min(60, Math.max(1, Math.round(Number(step.delay_days) || 3)));
  const templateId = step.template_id || state.templates[0]?.id || "";
  const row = document.createElement("div");
  row.className = "sequence-step sequence-step-followup";
  row.dataset.followup = "";
  row.innerHTML = `
    <span class="sequence-marker"></span>
    <div class="sequence-body">
      <div class="sequence-step-head">
        <strong class="sequence-step-title">Follow-up</strong>
        <button type="button" class="sequence-remove" data-remove-followup title="Remove this step">&times;</button>
      </div>
      <div class="sequence-fields">
        <label class="sequence-field">Wait
          <input class="followup-days" type="number" min="1" max="60" step="1" value="${delay}"
            aria-label="Days to wait after the previous email">
          <span class="muted small">days after previous email</span>
        </label>
        <label class="sequence-field">Send
          <select class="followup-template" aria-label="Follow-up template"></select>
        </label>
      </div>
    </div>`;
  fillSelect(
    row.querySelector(".followup-template"),
    state.templates,
    "Choose template",
    (item) => item.name,
    templateId
  );
  container.appendChild(row);
  refreshSequence(container);
}

function collectFollowups(container) {
  if (!container) return [];
  return [...container.querySelectorAll("[data-followup]")]
    .map((row) => {
      const raw = Number(row.querySelector(".followup-days").value);
      const delay = Math.min(60, Math.max(1, Math.round(Number.isFinite(raw) ? raw : 3)));
      return {
        delay_days: delay,
        template_id: row.querySelector(".followup-template").value,
      };
    })
    .filter((step) => step.template_id);
}

function renderFollowupEditor(container, steps, enabled, initialTemplateId) {
  if (!container) return;
  container.innerHTML = "";
  (steps || []).slice(0, MAX_FOLLOWUPS).forEach((step) => addFollowupRow(container, step));
  const root = sequenceRoot(container);
  const box = sequenceEnabledBox(container);
  if (box) box.checked = Boolean(enabled);
  const mirror = root?.querySelector(".sequence-initial-template");
  if (mirror) {
    const value =
      initialTemplateId !== undefined ? initialTemplateId : $("campaign-template")?.value || "";
    fillSelect(mirror, state.templates, "No template", (item) => item.name, value);
  }
  refreshSequence(container);
}

function handleSequenceClick(event) {
  const add = event.target.closest("[data-add-followup]");
  if (add) {
    const container = document.getElementById(add.dataset.addFollowup);
    if (!container) return;
    addFollowupRow(container);
    const box = sequenceEnabledBox(container);
    if (box) box.checked = true;
    refreshSequence(container);
    return;
  }
  const button = event.target.closest("[data-remove-followup]");
  if (!button) return;
  const row = button.closest("[data-followup]");
  if (!row) return;
  const container = row.parentElement;
  row.remove();
  refreshSequence(container);
}

document.querySelectorAll("[data-sequence]").forEach((root) => {
  root.addEventListener("click", handleSequenceClick);
  root.querySelector("[data-sequence-enabled]")?.addEventListener("change", () => {
    refreshSequence(root.querySelector(".sequence-steps"));
  });
  if (root.dataset.sequence === "campaign") {
    root.querySelector(".sequence-initial-template")?.addEventListener("change", (event) => {
      const primary = $("campaign-template");
      if (primary) primary.value = event.target.value;
    });
  }
});

const primaryTemplateSelect = $("campaign-template");
if (primaryTemplateSelect) {
  primaryTemplateSelect.addEventListener("change", () => {
    const mirror = $("campaign-sequence-template");
    if (mirror) mirror.value = primaryTemplateSelect.value;
  });
}

/* ------------------------------------------------------------------ */
/* Data loading                                                        */
/* ------------------------------------------------------------------ */

async function loadOverview() {
  const data = await api("/api/outreach/overview");
  state.campaigns = data.campaigns || [];
  state.templates = data.templates || [];
  state.senders = data.senders || [];
  state.brands = data.brands || [];
  state.totals = data.totals || {};
  renderOverview(data);
  renderCampaigns();
  renderTemplates();
  renderSenders();
  renderBrands();
}

async function refreshAll() {
  try {
    await loadOverview();
    hideNotice();
  } catch (error) {
    showNotice(error.message || "Could not load the console.", "error");
  }
  await loadFeatureAvailability();
}

/* ------------------------------------------------------------------ */
/* Contacts page                                                       */
/* ------------------------------------------------------------------ */

const CONTACTS_PAGE_SIZE = 50;

function campaignLabel(campaignId) {
  if (!campaignId) return "—";
  const campaign = state.campaigns.find((item) => item.id === campaignId);
  return campaign ? campaign.name : campaignId;
}

const IMPORT_REASON_ORDER = [
  "bad_mx",
  "suppressed",
  "duplicate",
  "invalid_format",
  "missing_email",
];

function renderImportSummary(result) {
  const reasons = result.reasons || {};
  const ordered = [
    ...IMPORT_REASON_ORDER,
    ...Object.keys(reasons).filter((reason) => !IMPORT_REASON_ORDER.includes(reason)),
  ];
  const parts = ordered
    .filter((reason) => Number(reasons[reason] || 0) > 0)
    .map((reason) => `${reason}: ${Number(reasons[reason])}`);
  const text =
    Number(result.skipped || 0) === 0
      ? `Imported ${Number(result.imported || 0)}. No rows skipped.`
      : `Imported ${Number(result.imported || 0)}. Skipped ${Number(result.skipped || 0)} (${parts.join(
          ", "
        )}).`;
  $("contacts-import-summary-text").textContent = text;
  $("contacts-import-summary").classList.remove("hidden");
}

function renderContactsPage() {
  const empty = $("contacts-empty");
  const toolbar = $("contacts-toolbar");
  const wrap = $("contacts-table-wrap");
  const total = state.contactsTotal;

  if (total === null) {
    empty.classList.add("hidden");
    toolbar.classList.add("hidden");
    wrap.classList.add("hidden");
    return;
  }

  if (total === 0) {
    empty.classList.remove("hidden");
    toolbar.classList.add("hidden");
    wrap.classList.add("hidden");
    $("contacts-range").textContent = "0–0 of 0";
    return;
  }

  empty.classList.add("hidden");
  toolbar.classList.remove("hidden");
  wrap.classList.remove("hidden");

  const rows = state.contacts
    .map(
      (contact) => `<tr>
        <td>${esc(contact.first_name || "—")}</td>
        <td>${esc(contact.position || "—")}</td>
        <td>${esc(contact.company || "—")}</td>
        <td class="email-cell">${esc(contact.email || "—")}</td>
        <td>${esc(campaignLabel(contact.campaign_id))}</td>
        <td class="contacts-row-actions">
          <button type="button" class="btn btn-danger-ghost btn-sm" data-contact-delete="${esc(
            contact.email
          )}">Delete</button>
        </td>
      </tr>`
    )
    .join("");
  $("contacts-table-body").innerHTML =
    rows || `<tr><td colspan="6" class="muted">No contacts on this page.</td></tr>`;

  const start = state.contactsOffset + 1;
  const end = state.contactsOffset + state.contacts.length;
  const totalLabel = state.contactsTotalCapped ? `${total}+` : `${total}`;
  $("contacts-range").textContent = `${start}–${end} of ${totalLabel}`;
  $("contacts-prev").disabled = state.contactsOffset <= 0;
  $("contacts-next").disabled = state.contacts.length < CONTACTS_PAGE_SIZE;
}

async function loadContactsPage(offset = state.contactsOffset, options = {}) {
  const target = Math.max(0, Number(offset) || 0);
  const needsTotal = options.refreshTotal || state.contactsTotal === null;
  const [page, all] = await Promise.all([
    api(`/api/contacts?limit=${CONTACTS_PAGE_SIZE}&offset=${target}`),
    needsTotal ? api("/api/contacts?limit=500") : Promise.resolve(null),
  ]);
  state.contacts = Array.isArray(page) ? page : [];
  state.contactsOffset = target;
  if (all) {
    state.contactsTotal = Array.isArray(all) ? all.length : 0;
    state.contactsTotalCapped = state.contactsTotal >= 500;
  }
  renderContactsPage();
}

async function gotoContactsPage(offset) {
  try {
    await loadContactsPage(offset);
  } catch (error) {
    notify(error.message || "Could not load contacts.", "error");
  }
}

async function submitContactImport(formData, button) {
  await withBusy(button, "Importing…", async () => {
    const result = await api("/api/contacts/import", { method: "POST", body: formData });
    closeModal("contacts-import-modal");
    closeModal("contacts-sheet-modal");
    renderImportSummary(result);
    await loadContactsPage(0, { refreshTotal: true });
    await loadPreflight();
    notify(
      Number(result.imported || 0) === 1
        ? "Imported 1 contact."
        : `Imported ${Number(result.imported || 0)} contacts.`
    );
  });
}

async function importContactsFile(file) {
  if (!file) return;
  const formData = new FormData();
  formData.append("file", file, file.name);
  await submitContactImport(formData, $("contacts-choose-csv"));
}

async function importContactsFromSheet() {
  const url = $("contacts-sheet-url").value.trim();
  const errorBox = $("contacts-sheet-error");
  errorBox.classList.add("hidden");
  errorBox.textContent = "";
  if (!url) {
    errorBox.textContent = "Paste a Google Sheet URL first.";
    errorBox.classList.remove("hidden");
    return;
  }
  const formData = new FormData();
  formData.append("sheet_url", url);
  await submitContactImport(formData, $("contacts-sheet-submit"));
}

function openImportChooser() {
  openModal("contacts-import-modal");
}

function openSheetImport() {
  closeModal("contacts-import-modal");
  $("contacts-sheet-error").classList.add("hidden");
  $("contacts-sheet-url").value = "";
  openModal("contacts-sheet-modal");
  $("contacts-sheet-url").focus();
}

async function deleteContact(email, button) {
  const confirmed = await confirmAction(
    "Delete contact?",
    `${email} will be removed from the global contacts list. This cannot be undone.`,
    "Delete"
  );
  if (!confirmed) return;
  await withBusy(button, "Deleting…", async () => {
    await api(`/api/contacts/${encodeURIComponent(email)}`, { method: "DELETE" });
    if (state.contacts.length === 1 && state.contactsOffset > 0) {
      state.contactsOffset = Math.max(0, state.contactsOffset - CONTACTS_PAGE_SIZE);
    }
    await loadContactsPage(state.contactsOffset, { refreshTotal: true });
    await loadPreflight();
    notify("Contact removed.");
  });
}

/* ------------------------------------------------------------------ */
/* Readiness badge + panel                                             */
/* ------------------------------------------------------------------ */

function readinessCounts(data) {
  const checks = Array.isArray(data.checks) ? data.checks : [];
  return {
    checks,
    blocks: checks.filter((check) => check.severity === "block").length,
    warns: checks.filter((check) => check.severity === "warn").length,
  };
}

function renderReadinessBadge(data) {
  const badge = $("readiness-badge");
  if (!badge) return;
  const { blocks, warns } = readinessCounts(data);
  if (data.blocked) {
    badge.textContent = `🔴 ${blocks} blocking issue${blocks === 1 ? "" : "s"}`;
    badge.className = "readiness-badge block";
  } else if (data.warned) {
    badge.textContent = `🟡 ${warns} warning${warns === 1 ? "" : "s"}`;
    badge.className = "readiness-badge warn";
  } else {
    badge.textContent = "🟢 Ready";
    badge.className = "readiness-badge ok";
  }
  badge.title = "Open launch readiness checks";
}

function renderReadinessPanel(data) {
  const { checks, blocks, warns } = readinessCounts(data);
  $("readiness-subtitle").textContent = data.blocked
    ? `${blocks} blocking issue${blocks === 1 ? "" : "s"} must be fixed before sending.`
    : data.warned
      ? `${warns} warning${warns === 1 ? "" : "s"}. Sending is still possible.`
      : "No blocking issues or warnings.";

  $("readiness-checks").innerHTML = checks.length
    ? checks
        .map(
          (check) => `<div class="readiness-check ${esc(check.severity)}">
            <div class="readiness-check-head">
              <strong>${esc(check.title)}</strong>
              <span class="status-chip ${esc(check.severity)}">${esc(check.severity)}</span>
            </div>
            <p>${esc(check.detail)}</p>
            ${
              check.fix_hint
                ? `<p class="readiness-fix"><b>Fix:</b> ${esc(check.fix_hint)}</p>`
                : ""
            }
          </div>`
        )
        .join("")
    : '<p class="muted small">No checks returned.</p>';
}

async function loadPreflight() {
  const badge = $("readiness-badge");
  try {
    const data = await api("/api/preflight");
    state.preflight = data;
    renderReadinessBadge(data);
    return data;
  } catch (error) {
    if (badge) {
      badge.textContent = "⚪ Readiness unavailable";
      badge.className = "readiness-badge unknown";
      badge.title = error.message || "Could not load readiness checks.";
    }
    return null;
  }
}

$("contacts-import-button").addEventListener("click", openImportChooser);
$("contacts-empty-csv").addEventListener("click", () => $("contacts-file-input").click());
$("contacts-empty-sheet").addEventListener("click", openSheetImport);
$("contacts-choose-csv").addEventListener("click", () => $("contacts-file-input").click());
$("contacts-choose-sheet").addEventListener("click", openSheetImport);
$("contacts-import-summary-close").addEventListener("click", () => {
  $("contacts-import-summary").classList.add("hidden");
});
$("contacts-file-input").addEventListener("change", async (event) => {
  const file = (event.target.files || [])[0];
  event.target.value = "";
  if (file) await importContactsFile(file);
});
$("contacts-sheet-form").addEventListener("submit", (event) => {
  event.preventDefault();
  importContactsFromSheet();
});
$("contacts-prev").addEventListener("click", () => {
  if (state.contactsOffset > 0) {
    gotoContactsPage(Math.max(0, state.contactsOffset - CONTACTS_PAGE_SIZE));
  }
});
$("contacts-next").addEventListener("click", () => {
  if (state.contacts.length >= CONTACTS_PAGE_SIZE) {
    gotoContactsPage(state.contactsOffset + CONTACTS_PAGE_SIZE);
  }
});
$("contacts-table-body").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-contact-delete]");
  if (!button) return;
  deleteContact(button.dataset.contactDelete, button);
});
$("readiness-badge").addEventListener("click", async () => {
  openModal("readiness-modal");
  if (state.preflight) {
    renderReadinessPanel(state.preflight);
    return;
  }
  $("readiness-checks").innerHTML = '<p class="muted small">Checking…</p>';
  const data = await loadPreflight();
  if (data) {
    renderReadinessPanel(data);
  } else {
    $("readiness-checks").innerHTML = '<div class="notice error">Could not load readiness checks.</div>';
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  ["readiness-modal", "contacts-import-modal", "contacts-sheet-modal"].forEach((id) => {
    if (!$(id).classList.contains("hidden")) closeModal(id);
    }
  );
});

function setHealthChip(id, state, label) {
  const chip = $(id);
  if (!chip) return;
  chip.className = `health-chip ${state}`;
  chip.textContent = label;
}

function renderCatchupHealth(enabled, tick) {
  setHealthChip("health-catchup", enabled ? "ok" : "warn", enabled ? "Active" : "Disabled");
  const chip = $("health-catchup");
  if (chip) {
    chip.title = tick
      ? `Last check: ${new Date(tick).toLocaleString()}`
      : "No check has run yet.";
  }
}

function replyTrackingHealth() {
  const tracked = (state.senders || []).filter((sender) => sender.imap_enabled);
  const broken = tracked.filter((sender) => sender.last_imap_error);
  return { tracked, broken };
}

function renderSystemHealth(data) {
  const workerActive = Boolean(data.queue_worker);
  setHealthChip("health-worker", workerActive ? "ok" : "warn", workerActive ? "Active" : "Idle");

  const { tracked, broken } = replyTrackingHealth();
  let imapState = "unknown";
  let imapLabel = "Not configured";
  if (tracked.length) {
    imapState = broken.length ? "bad" : "ok";
    imapLabel = broken.length ? `Needs attention (${broken.length})` : `Active (${tracked.length})`;
  }
  setHealthChip("health-imap", imapState, imapLabel);
  const imapChip = $("health-imap");
  if (imapChip) {
    imapChip.title = tracked.length
      ? broken.length
        ? broken[0].last_imap_error || "Reply tracking needs attention."
        : "Reply tracking is active."
      : "No account has reply tracking turned on. Open Email accounts → Reply tracking to enable it.";
  }

  const health = $("stat-health");
  if (health) {
    const degraded = (workerActive ? 0 : 1) + (broken.length ? 1 : 0);
    health.textContent = degraded ? "Needs attention" : tracked.length ? "Working" : "Ready";
  }
  if (featureAvailability.health || featureAvailability.replies) {
    renderFeatureAvailability();
  }
}

const featureAvailability = { health: null, replies: null };

function availabilityRow(label, chipState, chipLabel, reason) {
  return `<li><div><strong>${esc(label)}</strong></div><span class="health-chip ${chipState}">${esc(
    chipLabel
  )}</span><p class="availability-reason">${esc(reason)}</p></li>`;
}

function renderFeatureAvailability() {
  const health = featureAvailability.health;
  const replies = featureAvailability.replies;
  const senders = (replies && replies.senders) || [];
  const { tracked, broken } = replyTrackingHealth();
  const anyTracked = tracked.length > 0;
  const gmailTracked = tracked.filter(
    (sender) => String(sender.provider || "").trim().toLowerCase() === "gmail"
  );
  const gmailBroken = gmailTracked.filter((sender) => sender.last_imap_error);
  const rows = [];

  if (!health && !replies) {
    rows.push(
      availabilityRow(
        "Feature status",
        "unknown",
        "Unknown",
        "Status could not be checked. Click Refresh on the dashboard to try again."
      )
    );
  } else {
    const pushConfigured = Boolean(
      health && health.gmail_push_enabled && health.gmail_pubsub_topic_configured
    );
    if (!pushConfigured) {
      const pushOff =
        "Gmail push is off on the server (GMAIL_PUSH_ENABLED or GMAIL_PUBSUB_TOPIC is not set).";
      let reason;
      if (!anyTracked) {
        reason = `${pushOff} No account has reply tracking turned on, so replies are not being checked. Turn on reply tracking in Email accounts → Reply tracking.`;
      } else if (gmailBroken.length) {
        reason = `${pushOff} Polling is failing for ${gmailBroken.length} Gmail account${
          gmailBroken.length === 1 ? "" : "s"
        }, so Gmail replies are NOT being checked. Fix it in Email accounts → Reply tracking.`;
      } else if (gmailTracked.length) {
        reason = `${pushOff} Gmail replies are still checked by polling.`;
      } else {
        reason = `${pushOff} No Gmail account has reply tracking turned on, so Gmail replies are not checked.`;
      }
      rows.push(availabilityRow("Gmail push", "warn", "Not configured", reason));
    } else {
      const active = senders.filter((sender) => sender.mode === "gmail_push");
      const gmailAccounts = senders.filter((sender) => sender.provider === "gmail");
      const failed = gmailAccounts.find((sender) => sender.gmail_last_error);
      if (active.length) {
        rows.push(
          availabilityRow(
            "Gmail push",
            "ok",
            `Active (${active.length})`,
            "Gmail replies arrive through push. Polling still runs as a safety net."
          )
        );
      } else if (failed) {
        const failedTracked = tracked.find((sender) => sender.email === failed.email);
        const failedError = failedTracked && failedTracked.last_imap_error;
        rows.push(
          availabilityRow(
            "Gmail push",
            "warn",
            "Watch failed",
            failedError
              ? `The Gmail watch could not start: ${failed.gmail_last_error}. Polling is also failing, so replies are NOT being checked: ${failedError}.`
              : `The Gmail watch could not start: ${failed.gmail_last_error}. Replies fall back to polling.`
          )
        );
      } else if (gmailAccounts.length) {
        let reason;
        if (!anyTracked) {
          reason =
            "No Gmail watch is active yet. Turn on reply tracking for the Gmail account in Email accounts → Reply tracking, then reopen the dashboard.";
        } else if (broken.length) {
          reason = `Polling is failing, so replies are NOT being checked: ${
            broken[0].last_imap_error || "unknown error"
          }. Fix it in Email accounts → Reply tracking, then reopen the dashboard.`;
        } else if (gmailTracked.length) {
          reason =
            "No Gmail watch is active yet. Turn on reply tracking for the Gmail account in Email accounts → Reply tracking, then reopen the dashboard. Replies fall back to polling.";
        } else {
          reason =
            "No Gmail account has reply tracking turned on, so Gmail replies are not checked.";
        }
        rows.push(availabilityRow("Gmail push", "warn", "No active watch", reason));
      } else {
        rows.push(
          availabilityRow(
            "Gmail push",
            "unknown",
            "No Gmail account",
            "Add a Gmail email account and turn on reply tracking to use Gmail push."
          )
        );
      }
    }

    const idleActive = senders.filter((sender) => sender.mode === "imap_idle");
    if (broken.length) {
      const first = broken[0];
      const count = broken.length;
      const others = idleActive.length
        ? ` ${idleActive.length} account${idleActive.length === 1 ? "" : "s"} still use${
            idleActive.length === 1 ? "s" : ""
          } IMAP IDLE.`
        : "";
      rows.push(
        availabilityRow(
          "IMAP IDLE",
          "bad",
          `Polling failing (${count})`,
          `Polling is failing${first.email ? ` for ${first.email}` : ""}${
            count > 1 ? ` and ${count - 1} more` : ""
          }, so replies are NOT being checked: ${
            first.last_imap_error || "unknown error"
          }. Open Email accounts → Reply tracking to fix it, then click Refresh.${others}`
        )
      );
    } else if (idleActive.length) {
      rows.push(
        availabilityRow(
          "IMAP IDLE",
          "ok",
          `Active (${idleActive.length})`,
          "Non-Gmail accounts get replies as soon as they arrive."
        )
      );
    } else if (!senders.length && !anyTracked) {
      rows.push(
        availabilityRow(
          "IMAP IDLE",
          "unknown",
          "No email accounts",
          "Add an email account and turn on reply tracking to check this feature."
        )
      );
    } else {
      const intervals = senders
        .map((sender) => Number(sender.poll_interval_seconds || 0))
        .filter((value) => value > 0);
      const shortest = intervals.length
        ? Math.max(1, Math.round(Math.min(...intervals) / 60))
        : null;
      rows.push(
        availabilityRow(
          "IMAP IDLE",
          "warn",
          "Using polling",
          `IMAP IDLE is not active. It needs a long-running server; on serverless hosting replies are checked by polling${
            shortest ? ` about every ${shortest} min` : ""
          }.${anyTracked ? "" : " Turn on reply tracking in Email accounts → Reply tracking."}`
        )
      );
    }
  }

  rows.push(
    availabilityRow(
      "Follow-up plan",
      "ok",
      "Available",
      "Campaigns → New campaign → Step 3 — Sequence, or a campaign's Settings tab → Email sequence."
    )
  );
  rows.push(
    availabilityRow(
      "Cross-sender exclusion",
      "ok",
      "Always on",
      "Already-pitched addresses show as Deduplicated. Filter by Deduplicated in a campaign's Email status tab."
    )
  );

  const html = rows.join("");
  ["feature-availability", "whats-new-availability"].forEach((id) => {
    const target = $(id);
    if (target) target.innerHTML = html;
  });
}

async function loadFeatureAvailability() {
  const [healthResult, repliesResult] = await Promise.allSettled([
    api("/api/health"),
    api("/api/replies/status"),
  ]);
  featureAvailability.health = healthResult.status === "fulfilled" ? healthResult.value : null;
  featureAvailability.replies = repliesResult.status === "fulfilled" ? repliesResult.value : null;
  renderFeatureAvailability();
}

/* ---------- Help popover positioning ---------- */
function positionHelpTip(details) {
  const panel = details && details.querySelector(".help-tip-panel");
  const summary = details && details.querySelector("summary");
  if (!panel || !summary) return;
  panel.classList.remove("flip-right", "open-up");
  panel.style.removeProperty("left");
  panel.style.removeProperty("right");
  const margin = 12;
  const viewportWidth = document.documentElement.clientWidth || window.innerWidth;
  const viewportHeight = window.innerHeight;
  const summaryRect = summary.getBoundingClientRect();
  const panelRect = panel.getBoundingClientRect();
  if (panelRect.right > viewportWidth - margin) {
    panel.classList.add("flip-right");
    const flippedRect = panel.getBoundingClientRect();
    if (flippedRect.left < margin) {
      panel.style.right = "auto";
      panel.style.left = `${Math.round(margin - summaryRect.left)}px`;
    }
  } else if (panelRect.left < margin) {
    panel.style.left = `${Math.round(margin - summaryRect.left)}px`;
  }
  const settledRect = panel.getBoundingClientRect();
  if (settledRect.bottom > viewportHeight - margin) {
    const spaceAbove = summaryRect.top - margin;
    const spaceBelow = viewportHeight - summaryRect.bottom - margin;
    if (spaceAbove >= settledRect.height + 8 || spaceAbove > spaceBelow) {
      panel.classList.add("open-up");
    }
  }
}

document.addEventListener(
  "toggle",
  (event) => {
    const details = event.target;
    if (!details || !details.classList || !details.classList.contains("help-tip")) return;
    if (details.open) positionHelpTip(details);
  },
  true
);
window.addEventListener("resize", () => {
  document.querySelectorAll(".help-tip[open]").forEach(positionHelpTip);
});

function renderOverview(data) {
  const totals = data.totals || {};
  $("stat-sent").textContent = Number(totals.sent || 0).toLocaleString();
  $("stat-today").textContent = `${Number(totals.sent_today || 0).toLocaleString()} today`;
  $("stat-replied").textContent = Number(totals.replied || 0).toLocaleString();
  const sentTotal = Number(totals.sent || 0);
  const replyRate = sentTotal > 0 ? ((Number(totals.replied || 0) / sentTotal) * 100).toFixed(1) : "0.0";
  $("stat-reply-rate").textContent = `${replyRate}% reply rate`;
  $("stat-queued").textContent = Number(totals.queued || 0).toLocaleString();
  $("stat-running").textContent = `${Number(totals.running || 0)} running campaign${
    Number(totals.running || 0) === 1 ? "" : "s"
  }`;

  const settingsWorker = $("settings-worker");
  if (settingsWorker) settingsWorker.textContent = data.queue_worker ? "Continuous" : "Scheduled";
  const settingsSmtp = $("settings-smtp");
  if (settingsSmtp) settingsSmtp.textContent = "Default";

  const limits = data.limits || {};
  state.limits = limits;
  state.campaignDefaults = data.campaign_defaults || {};
  const hourlyInput = $("limit-hourly");
  const dailyInput = $("limit-daily");
  if (hourlyInput && limits.hourly_limit != null) hourlyInput.value = limits.hourly_limit;
  if (dailyInput && limits.daily_limit != null) dailyInput.value = limits.daily_limit;
  const usage = data.limits_usage || {};
  const usageLine = $("limits-usage");
  if (usageLine) {
    usageLine.textContent =
      `Last hour: ${Number(usage.sent_last_hour || 0)} / ${limits.hourly_limit ?? "—"} · ` +
      `Today (UTC): ${Number(usage.sent_today || 0)} / ${limits.daily_limit ?? "—"}`;
  }

  const worker = $("worker-dot");
  const workerText = $("worker-text");
  if (data.queue_worker) {
    worker.classList.add("ready");
    workerText.textContent = "Sending active";
  } else {
    worker.classList.remove("ready");
    workerText.textContent = "Scheduled sending";
  }

  renderSystemHealth(data);
}

/* ------------------------------------------------------------------ */
/* Campaigns                                                           */
/* ------------------------------------------------------------------ */

function campaignProgress(campaign) {
  const stats = campaign.stats || {};
  return `${Number(stats.sent || 0)} sent / ${Number(stats.replied || 0)} replied`;
}

function renderCampaigns() {
  const html = !state.campaigns.length
    ? `<div class="empty">No campaigns yet. Create one, paste a Google Sheet URL, then sync and start.</div>`
    : state.campaigns
        .map((campaign) => {
          const stats = campaign.stats || {};
          const total = Number(stats.total || 0);
          const sent = Number(stats.sent || 0);
          const percent = total > 0 ? Math.min(100, Math.round((sent / total) * 100)) : 0;
          const limits = `${campaign.hourly_limit}/hr · ${campaign.daily_limit}/day · ${campaign.delay_min_minutes}–${campaign.delay_max_minutes} min delay`;
          const nextSend = campaign.next_send_at
            ? `<span>Next send <b>${esc(fmtDate(campaign.next_send_at))}</b></span>`
            : "";
          const toggle =
            campaign.status === "running"
              ? `<button type="button" class="btn btn-ghost btn-sm" data-act="pause" data-id="${esc(campaign.id)}">Pause</button>`
              : campaign.status === "completed"
                ? `<button type="button" class="btn btn-ghost btn-sm" data-act="requeue" data-id="${esc(campaign.id)}">Try again</button>`
                : `<button type="button" class="btn btn-ghost btn-sm" data-act="start" data-id="${esc(campaign.id)}">Start</button>`;
          return `
        <article class="entity-card campaign-card">
          <div class="entity-head">
            <div class="campaign-card-title">
              <h3>${esc(campaign.name)} ${statusChip(campaign.status)}</h3>
              <p class="entity-sub">${esc(campaignProgress(campaign))} · ${esc(
                campaign.sender_email || "No sender"
              )} · ${esc(campaign.template_name || "No template")}${
                campaign.brand_name ? ` · ${esc(campaign.brand_name)}` : ""
              }</p>
            </div>
            <div class="entity-actions">
              <button type="button" class="btn btn-primary btn-sm" data-act="details" data-id="${esc(campaign.id)}">View details</button>
            </div>
          </div>
          <progress class="campaign-progress" max="100" value="${percent}" aria-label="${percent}% sent">${percent}%</progress>
          <div class="entity-meta">
            <span>${esc(limits)}</span>
            <span>Window <b>${String(campaign.work_start_hour ?? 9).padStart(2, "0")}:00–${String(
              campaign.work_end_hour ?? 18
            ).padStart(2, "0")}:00</b> ${esc(campaign.timezone || "UTC")}</span>
            ${nextSend}
          </div>
          <div class="entity-actions campaign-card-actions">
            ${toggle}
            <button type="button" class="btn btn-ghost btn-sm" data-act="sync" data-id="${esc(campaign.id)}">Sync</button>
            <button type="button" class="btn btn-ghost btn-sm" data-act="edit" data-id="${esc(campaign.id)}">Edit</button>
            <button type="button" class="btn btn-danger-ghost btn-sm" data-act="delete" data-id="${esc(campaign.id)}">Delete</button>
          </div>
        </article>`;
        })
        .join("");
  ["campaign-list", "campaign-list-page"].forEach((id) => {
    const el = $(id);
    if (el) el.innerHTML = html;
  });
}

async function startCampaign(campaign) {
  if (campaign.sender_id) {
    try {
      const dns = await api(`/api/senders/${encodeURIComponent(campaign.sender_id)}/deliverability`);
      if (!dns.authenticated) {
        const proceed = await confirmAction(
          "Domain setup needs attention",
          `Some email-provider checks are not ready for ${dns.domain || "this domain"}. Starting now could make messages more likely to land in spam.`,
          "Start anyway"
        );
        if (!proceed) {
          openDns(campaign.sender_id, dns);
          return;
        }
      }
    } catch (error) {
      /* DNS is advisory; do not block on a resolver hiccup. */
    }
  }
  await api(`/api/campaigns/${encodeURIComponent(campaign.id)}/start`, { method: "POST" });
  notify("Campaign started.");
  await refreshAll();
}

async function syncCampaign(campaign, button) {
  await withBusy(button, "Syncing…", async () => {
    const result = await api(`/api/campaigns/${encodeURIComponent(campaign.id)}/sync`, {
      method: "POST",
    });
    const sheet = result.sheet || {};
    notify(
      `Synced ${Number(result.added || 0)} new leads (${Number(result.duplicates || 0)} duplicates, ${
        sheet.usable_leads ?? 0
      } usable rows).`
    );
    await refreshAll();
  });
}

async function deleteCampaign(campaign) {
  const confirmed = await confirmAction(
    "Delete campaign?",
    `"${campaign.name}" and its ${Number((campaign.stats || {}).total || 0)} recipients will be removed. This cannot be undone.`,
    "Delete"
  );
  if (!confirmed) return;
  await api(`/api/campaigns/${encodeURIComponent(campaign.id)}`, { method: "DELETE" });
  notify("Campaign deleted.");
  await refreshAll();
}

async function handleCampaignListClick(event) {
  const __list = event.currentTarget;
  if (!__list) return;
  const button = event.target.closest("button[data-act]");
  if (!button) return;
  const campaign = state.campaigns.find((item) => item.id === button.dataset.id);
  if (!campaign) return;
  const act = button.dataset.act;

  if (act === "edit") return openCampaignModal(campaign);
  if (act === "details") return openCampaignDetail(campaign.id);
  if (act === "sync") return syncCampaign(campaign, button);
  if (act === "delete") return deleteCampaign(campaign);

  if (act === "start") {
    await withBusy(button, "Starting…", () => startCampaign(campaign));
  } else if (act === "pause") {
    await withBusy(button, "Pausing…", async () => {
      await api(`/api/campaigns/${encodeURIComponent(campaign.id)}/pause`, { method: "POST" });
      notify("Campaign paused.");
      await refreshAll();
    });
  } else if (act === "requeue") {
    await withBusy(button, "Preparing…", async () => {
      await api(`/api/campaigns/${encodeURIComponent(campaign.id)}/requeue`, { method: "POST" });
      notify("Campaign is ready to try again. Start it when you are ready.");
      await refreshAll();
    });
  }
}

["campaign-list", "campaign-list-page"].forEach((id) => {
  const el = $(id);
  if (el) el.addEventListener("click", handleCampaignListClick);
});

/* ------------------------------------------------------------------ */
/* Campaign editor                                                     */
/* ------------------------------------------------------------------ */

function fillHourSelects() {
  const start = $("campaign-work-start");
  const end = $("campaign-work-end");
  start.innerHTML = Array.from({ length: 24 }, (_, hour) => {
    const label = `${String(hour).padStart(2, "0")}:00`;
    return `<option value="${hour}">${label}</option>`;
  }).join("");
  end.innerHTML = Array.from({ length: 24 }, (_, index) => {
    const hour = index + 1;
    const label = `${String(hour).padStart(2, "0")}:00`;
    return `<option value="${hour}">${label}</option>`;
  }).join("");
}

function mappingOptions() {
  const headers = state.preview?.headers || [];
  const values = Object.values(state.mapping || {});
  return Array.from(new Set([...headers, ...values].filter(Boolean)));
}

function renderMapping() {
  const options = mappingOptions();
  $("mapping-grid").innerHTML = MAPPING_FIELDS.map(([field, label]) => {
    const current = state.mapping[field] || "";
    const choices = options
      .map(
        (header) =>
          `<option value="${esc(header)}"${header === current ? " selected" : ""}>${esc(header)}</option>`
      )
      .join("");
    return `<label>${esc(label)}<select data-map="${field}"><option value="">Not mapped</option>${choices}</select></label>`;
  }).join("");
}

$("mapping-grid").addEventListener("change", (event) => {
  const select = event.target.closest("select[data-map]");
  if (!select) return;
  state.mapping[select.dataset.map] = select.value;
});

function openCampaignModal(campaign = null) {
  state.editing.campaign = campaign;
  state.preview = null;
  state.mapping = { ...(campaign?.mapping || {}) };
  $("campaign-modal-title").textContent = campaign ? "Edit campaign" : "New campaign";
  $("campaign-name").value = campaign?.name || "";
  $("campaign-sheet-url").value = campaign?.sheet_url || "";
  $("campaign-sheet-tab").value = campaign?.sheet_tab || "";
  // Blank means "take the gid from the sheet URL"; never prefill a fake gid.
  $("campaign-sheet-gid").value = campaign?.sheet_gid ?? "";
  $("campaign-timezone").value =
    campaign?.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  $("campaign-hourly").value = campaign?.hourly_limit ?? "";
  $("campaign-daily").value = campaign?.daily_limit ?? "";
  $("campaign-delay-min").value = campaign?.delay_min_minutes ?? "";
  $("campaign-delay-max").value = campaign?.delay_max_minutes ?? "";
  $("campaign-weekdays").checked = Boolean(campaign?.weekdays_only);
  $("campaign-autocomplete").checked = campaign ? Boolean(campaign.auto_complete) : true;
  $("campaign-use-ai").checked = Boolean(campaign?.use_ai);
  $("campaign-ai-prompt").value = campaign?.ai_prompt || "";
  $("campaign-unsubscribe").value = campaign?.unsubscribe_base_url || "";

  fillSelect($("campaign-sender"), state.senders, "No sender", senderLabel, campaign?.sender_id || "");
  const defaultTemplate =
    campaign?.template_id ||
    state.templates.find((item) => item.name === "first_touch")?.id ||
    "";
  fillSelect(
    $("campaign-template"),
    state.templates,
    "No template",
    (item) => item.name,
    defaultTemplate
  );
  fillSelect(
    $("campaign-brand"),
    state.brands,
    "No brand",
    (item) => item.name,
    campaign?.brand_id || ""
  );

  $("campaign-work-start").value = String(campaign?.work_start_hour ?? 9);
  $("campaign-work-end").value = String(campaign?.work_end_hour ?? 18);
  $("campaign-ai-wrap").classList.toggle("hidden", !$("campaign-use-ai").checked);
  // Open an Advanced section only when this campaign already changed something in it.
  $("campaign-message-advanced").open = Boolean(
    campaign &&
      (campaign.use_ai || campaign.ai_prompt || campaign.unsubscribe_base_url || !campaign.auto_complete)
  );
  const paceDefaults = state.campaignDefaults;
  $("campaign-pacing-advanced").open = Boolean(
    campaign &&
      ["hourly_limit", "daily_limit", "delay_min_minutes", "delay_max_minutes"].some(
        (key) => campaign[key] != null && campaign[key] !== paceDefaults[key]
      )
  );
  renderFollowupEditor(
    $("campaign-followups"),
    campaign?.followups || [],
    campaign ? campaign.followup_enabled !== false : true
  );
  $("sheet-preview").classList.add("hidden");
  $("sheet-preview").innerHTML = "";
  $("campaign-form-error").classList.add("hidden");
  renderMapping();
  updateGidHint();
  openModal("campaign-modal");
}

const GID_IN_URL = /[?&#]gid=(\d+)/;

function updateGidHint() {
  const hint = $("campaign-gid-hint");
  if (!hint) return;
  const url = $("campaign-sheet-url").value.trim();
  const typed = $("campaign-sheet-gid").value.trim();
  const urlGid = (url.match(GID_IN_URL) || [])[1] || "";
  const warning = $("campaign-gid-warning");
  if (warning) {
    if (typed && urlGid && typed !== urlGid) {
      warning.textContent = `URL gid ${urlGid} differs from stored ${typed} — which tab should this campaign use?`;
      warning.classList.remove("hidden");
    } else {
      warning.textContent = "";
      warning.classList.add("hidden");
    }
  }
  if (typed) {
    hint.textContent = `Using gid ${typed} from the gid field.`;
  } else if (urlGid) {
    hint.textContent = `Using gid ${urlGid} from the sheet URL.`;
  } else if (url) {
    hint.textContent =
      "No gid in URL — will use the first tab. Open the desired tab and copy the address-bar URL to target it.";
  } else {
    hint.textContent = "The gid is the number after #gid= in the sheet URL.";
  }
}

$("campaign-sheet-url").addEventListener("input", updateGidHint);
$("campaign-sheet-gid").addEventListener("input", updateGidHint);

$("campaign-use-ai").addEventListener("change", () => {
  $("campaign-ai-wrap").classList.toggle("hidden", !$("campaign-use-ai").checked);
});

function renderSheetPreview(result) {
  const headers = result.headers || [];
  const sample = result.sample || [];
  const fieldMap = result.field_map || {};
  const missingFields = (result.missing_fields || []).map((m) => m.label).filter(Boolean);
  const warnings = (result.warnings || [])
    .concat(
      missingFields.length
        ? [`Sheet is missing column(s): ${missingFields.join(", ")}. Placeholders for those fields will render empty.`]
        : []
    )
    .map((warning) => `<li>${esc(warning)}</li>`)
    .join("");

  const previewFields = [
    ["first_name", "First Name"],
    ["position", "Position / Job Title"],
    ["company_name", "Company Name"],
    ["personal_email", "Personal Email"],
    ["business_email", "Business Email"],
  ];
  const firstRows = sample.slice(0, 8);

  const dataRowHtml = firstRows.length
    ? firstRows
        .map(
          (row) =>
            `<tr>${previewFields
              .map(
                ([field]) =>
                  `<td>${esc(row[field] ?? "")}</td>`
              )
              .join("")}
            </tr>`
        )
        .join("")
    : `<tr><td colspan="${previewFields.length}" class="muted">No valid contacts found in the preview.</td></tr>`;

  // Per-field mapping indicator: green dot = column found, grey dot = missing.
  const indicatorHtml = MAPPING_FIELDS.map(([field, label]) => {
    const info = fieldMap[field] || {};
    const cls = info.found ? "found" : "missing";
    const labelClass = info.found ? "" : "excluded";
    return `<span class="field-indicator ${labelClass}">
      <span class="dot ${cls}"></span>
      ${esc(label)}
    </span>`;
  }).join("");

  // Resolve the sheet identity the preview actually used.
  const spreadsheetId = result.spreadsheet_id || "";
  const gid = (result.gid || "").trim();
  const usedTab = result.used_tab || "first sheet";
  const requestUrl = result.request_url || "";
  const resolvedGid = gid || "first sheet";
  const dataRowCount = Number.isFinite(result.total_rows) ? result.total_rows : Math.max(headers.length - 1, 0);

  $("sheet-preview").innerHTML = `
    <div class="preview-meta">
      <span class="meta-row">
        <span class="meta-label">Sheet</span>
        <span class="meta-value">${esc(spreadsheetId || "—")}</span>
      </span>
      <span class="meta-row">
        <span class="meta-label">GID</span>
        <span class="meta-value ${resolvedGid === "first sheet" ? "muted" : ""}">${esc(resolvedGid)}</span>
      </span>
      <span class="meta-row">
        <span class="meta-label">Tab</span>
        <span class="meta-value">${esc(String(usedTab))}</span>
      </span>
      <span class="meta-row">
        <span class="meta-label">Rows</span>
        <span class="meta-value">${esc(String(headers.length))} columns · ${esc(String(dataRowCount))} data rows</span>
      </span>
      ${requestUrl ? `<span class="meta-row">
        <span class="meta-label">Request URL</span>
        <span class="meta-value muted">${esc(requestUrl)}</span>
      </span>` : ""}
    </div>
    <div class="preview-meta preview-meta-split preview-meta-center">
      <span class="meta-row">
        <span class="meta-label">Field mapping</span>
      </span>
      <span class="field-indicator">${indicatorHtml}</span>
    </div>
    <div class="preview-meta preview-meta-split">
      <span class="meta-row">
        <span class="meta-label">Header row</span>
        <span class="meta-value">${esc(headers.join(", ") || "—")}</span>
      </span>
    </div>
    ${warnings ? `<ul class="preview-missing-fields">${warnings}</ul>` : ""}
    <div class="preview-scroll">
      <table>
        <thead><tr>${previewFields
          .map(([, label]) => `<th>${esc(label)}</th>`)
          .join("")}
        </tr></thead>
        <tbody>${dataRowHtml}</tbody>
      </table>
    </div>
    <p class="muted small">Showing up to ${firstRows.length} mapped contacts. Rows without a valid email are excluded; phone fields are not imported.</p>`;
  $("sheet-preview").classList.remove("hidden");
}

async function previewSheet(button) {
  const sheetUrl = $("campaign-sheet-url").value.trim();
  if (!sheetUrl) {
    notify("Paste a Google Sheet URL first.", "error");
    return;
  }
  await withBusy(button, "Reading sheet…", async () => {
    const result = await api("/api/sheets/preview", {
      method: "POST",
      body: JSON.stringify({
        sheet_url: sheetUrl,
        gid: $("campaign-sheet-gid").value.trim(),
        tab: $("campaign-sheet-tab").value.trim(),
        mapping: state.mapping,
      }),
    });
    state.preview = result;
    state.mapping = { ...(result.column_map || result.suggested_map || {}) };
    renderMapping();
    renderSheetPreview(result);
    notify("Sheet preview loaded. Check the mapping below.");
  });
}

$("preview-sheet-button").addEventListener("click", (event) => previewSheet(event.currentTarget));

function numberOrUndefined(id) {
  const raw = $(id).value.trim();
  if (!raw) return undefined;
  const value = Number(raw);
  return Number.isFinite(value) ? value : undefined;
}

function setFormError(id, message) {
  const notice = $(id);
  const text = resolveErrorText(message, "");
  if (!text) {
    notice.classList.add("hidden");
    notice.textContent = "";
    return;
  }
  notice.textContent = text;
  notice.classList.remove("hidden");
}

// A browser cannot focus an invalid field inside a closed <details>, so open it.
$("campaign-form").addEventListener(
  "invalid",
  (event) => {
    const advanced = event.target.closest && event.target.closest("details.mapping-details");
    if (advanced) advanced.open = true;
  },
  true
);

$("campaign-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  setFormError("campaign-form-error", "");
  const button = $("save-campaign-button");
  const campaign = state.editing.campaign;

  const payload = {
    name: $("campaign-name").value.trim(),
    sheet_url: $("campaign-sheet-url").value.trim(),
    sheet_gid: $("campaign-sheet-gid").value.trim(),
    sheet_tab: $("campaign-sheet-tab").value.trim(),
    sender_id: $("campaign-sender").value,
    template_id: $("campaign-template").value,
    brand_id: $("campaign-brand").value,
    timezone: $("campaign-timezone").value.trim() || "UTC",
    weekdays_only: $("campaign-weekdays").checked,
    auto_complete: $("campaign-autocomplete").checked,
    use_ai: $("campaign-use-ai").checked,
    ai_prompt: $("campaign-ai-prompt").value.trim(),
    unsubscribe_base_url: $("campaign-unsubscribe").value.trim(),
    mapping: state.mapping,
    followups: collectFollowups($("campaign-followups")),
    followup_enabled: $("campaign-followup-enabled").checked,
  };
  const hourly = numberOrUndefined("campaign-hourly");
  const daily = numberOrUndefined("campaign-daily");
  const delayMin = numberOrUndefined("campaign-delay-min");
  const delayMax = numberOrUndefined("campaign-delay-max");
  if (hourly !== undefined) payload.hourly_limit = hourly;
  if (daily !== undefined) payload.daily_limit = daily;
  if (delayMin !== undefined) payload.delay_min_minutes = delayMin;
  if (delayMax !== undefined) payload.delay_max_minutes = delayMax;
  payload.work_start_hour = Number($("campaign-work-start").value);
  payload.work_end_hour = Number($("campaign-work-end").value);

  await withBusy(button, "Saving…", async () => {
    try {
      await api(
        campaign
          ? `/api/campaigns/${encodeURIComponent(campaign.id)}`
          : "/api/campaigns",
        {
          method: campaign ? "PUT" : "POST",
          body: JSON.stringify(payload),
        }
      );
      closeModal("campaign-modal");
      notify(campaign ? "Campaign updated." : "Campaign created.");
      await refreshAll();
    } catch (error) {
      setFormError("campaign-form-error", error.message);
    }
  });
});

/* ------------------------------------------------------------------ */
/* Templates                                                           */
/* ------------------------------------------------------------------ */

function renderTemplates() {
  const list = $("template-list");
  if (!state.templates.length) {
    list.innerHTML = `<div class="empty">No templates yet. Templates support {{First Name}}, {{Company Name}}, {{Position}}, and {{signature}}.</div>`;
    return;
  }
  list.innerHTML = state.templates
    .map((template) => {
      const brand = state.brands.find((item) => item.id === template.brand_id);
      return `
        <article class="entity-card">
          <div class="entity-head">
            <div>
              <h3>${esc(template.name)}</h3>
              <p class="entity-sub">${esc(template.subject || "No subject")}${
                brand ? ` · ${esc(brand.name)}` : ""
              }</p>
            </div>
            <div class="entity-actions">
              <button type="button" class="btn btn-ghost btn-sm" data-act="edit" data-id="${esc(template.id)}">Edit</button>
              <button type="button" class="btn btn-danger-ghost btn-sm" data-act="delete" data-id="${esc(template.id)}">Delete</button>
            </div>
          </div>
          <div class="entity-meta"><span>${esc((template.body || "").slice(0, 180))}${
            (template.body || "").length > 180 ? "…" : ""
          }</span></div>
        </article>`;
    })
    .join("");
}

function openTemplateModal(template = null) {
  state.editing.template = template;
  $("template-modal-title").textContent = template ? "Edit template" : "New template";
  $("template-name").value = template?.name || "";
  $("template-subject").value = template?.subject || "";
  $("template-body").value = template?.body || "";
  $("template-prompt").value = template?.prompt || "";
  fillSelect(
    $("template-brand"),
    state.brands,
    "No brand",
    (item) => item.name,
    template?.brand_id || ""
  );
  setFormError("template-form-error", "");
  openModal("template-modal");
}

$("template-list").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-act]");
  if (!button) return;
  const template = state.templates.find((item) => item.id === button.dataset.id);
  if (!template) return;
  if (button.dataset.act === "edit") return openTemplateModal(template);
  if (button.dataset.act === "delete") {
    const confirmed = await confirmAction(
      "Delete template?",
      `"${template.name}" will be removed. Campaigns using it must be reassigned first.`,
      "Delete"
    );
    if (!confirmed) return;
    try {
      await api(`/api/templates/${encodeURIComponent(template.id)}`, { method: "DELETE" });
      notify("Template deleted.");
      await refreshAll();
    } catch (error) {
      notify(error.message, "error");
    }
  }
});

$("template-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  setFormError("template-form-error", "");
  const template = state.editing.template;
  const payload = {
    name: $("template-name").value.trim(),
    brand_id: $("template-brand").value,
    subject: $("template-subject").value.trim(),
    body: $("template-body").value.trim(),
    prompt: $("template-prompt").value.trim(),
  };
  await withBusy($("save-template-button"), "Saving…", async () => {
    try {
      await api(template ? `/api/templates/${encodeURIComponent(template.id)}` : "/api/templates", {
        method: template ? "PUT" : "POST",
        body: JSON.stringify(payload),
      });
      closeModal("template-modal");
      notify(template ? "Template updated." : "Template created.");
      await refreshAll();
    } catch (error) {
      setFormError("template-form-error", error.message);
    }
  });
});

["template-subject", "template-body"].forEach((id) => {
  $(id).addEventListener("focus", () => {
    state.lastTemplateInput = $(id);
  });
});

document.querySelectorAll(".chip[data-placeholder]").forEach((chip) => {
  chip.addEventListener("click", () => {
    const target = state.lastTemplateInput || $("template-body");
    const text = chip.dataset.placeholder;
    const start = target.selectionStart ?? target.value.length;
    const end = target.selectionEnd ?? start;
    target.value = target.value.slice(0, start) + text + target.value.slice(end);
    target.focus();
    target.selectionStart = target.selectionEnd = start + text.length;
  });
});

/* ------------------------------------------------------------------ */
/* Senders                                                             */
/* ------------------------------------------------------------------ */

function senderTracking(sender) {
  if (!sender.imap_enabled) {
    return { state: "unknown", label: "Tracking off" };
  }
  if (sender.last_imap_error) {
    return { state: "bad", label: "Tracking failed" };
  }
  return { state: "ok", label: "Tracking active" };
}

function trackingChip(sender) {
  const tracking = senderTracking(sender);
  return `<span class="health-chip ${tracking.state}" title="${esc(
    sender.last_imap_error ? "Reply tracking needs attention." : "Reply tracking"
  )}">${tracking.label}</span>`;
}

function renderSenders() {
  const list = $("sender-list");
  if (!state.senders.length) {
    list.innerHTML = `<div class="empty">No email accounts yet. Add an account and its provider password to get started.</div>`;
    return;
  }
  list.innerHTML = state.senders
    .map((sender) => {
      const caps = [];
      const warmupActive = Boolean(sender.warmup_active);
      const effectiveDaily = Number(sender.effective_daily_cap ?? sender.daily_limit ?? 0);
      if (Number(sender.hourly_limit || 0) > 0) caps.push(`${sender.hourly_limit}/hr`);
      if (warmupActive) {
        caps.push(`${effectiveDaily}/day warm-up`);
      } else if (effectiveDaily > 0) {
        caps.push(`${effectiveDaily}/day`);
      }
      return `
        <article class="entity-card sender-card">
          <div class="entity-head">
            <div>
              <h3>${esc(sender.email)} ${sender.has_password ? "" : statusChip("draft")}</h3>
              <p class="entity-sub">${esc(sender.name || "No display name")} · ${esc(
                sender.provider
              )} · ${esc(securityLabel(sender.security))}</p>
            </div>
            <div class="entity-actions">
              ${trackingChip(sender)}
              <button type="button" class="btn btn-primary btn-sm" data-act="details" data-id="${esc(
                sender.id
              )}">View details</button>
            </div>
          </div>
          <div class="entity-meta">
            <span>Message signature <b>${esc(sender.dkim_selector || "auto")}</b></span>
            <span>Sending limits <b>${esc(caps.join(" · ") || "unlimited")}</b></span>
            <span>Timezone <b>${esc(sender.timezone || "UTC")}</b></span>
            ${
              sender.brand ? `<span>Brand <b>${esc(sender.brand)}</b></span>` : ""
            }
          </div>
        </article>`;
    })
    .join("");
}

function showSenderDetailTab(tab) {
  state.senderTab = tab;
  document.querySelectorAll("[data-sender-tab]").forEach((button) => {
    const active = button.dataset.senderTab === tab;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  });
  ["overview", "auth", "imap", "limits"].forEach((name) => {
    const panel = $(`sender-tab-${name}`);
    if (panel) panel.classList.toggle("hidden", name !== tab);
  });
}

function renderSenderDetail(sender) {
  state.detailSender = sender;
  const tracking = senderTracking(sender);
  $("sender-detail-name").textContent = sender.email || "Sender";
  const chip = $("sender-detail-tracking");
  chip.className = `health-chip ${tracking.state}`;
  chip.textContent = tracking.label;
  chip.title = sender.last_imap_error
    ? "Reply tracking needs attention."
    : sender.last_imap_checked_at
      ? `Checked ${timeAgo(sender.last_imap_checked_at)}`
      : "Reply tracking is not enabled.";
  $("sender-detail-sub").textContent = `${sender.name || "No display name"} · ${securityLabel(
    sender.security
  )}`;

  const effectiveDaily = Number(sender.effective_daily_cap ?? sender.daily_limit ?? 0);
  const caps = [
    Number(sender.hourly_limit || 0) > 0 ? `${sender.hourly_limit}/hr` : "Hourly unlimited",
    effectiveDaily > 0 ? `${effectiveDaily}/day` : "Daily unlimited",
  ].join(" · ");
  const imapDetail = !sender.imap_enabled
    ? "Not enabled. Replies are not tracked for this sender."
    : sender.last_imap_error
      ? "Reply tracking needs attention."
      : `Last checked ${timeAgo(sender.last_imap_checked_at)}.`;

  $("sender-overview-body").innerHTML = `
    <div class="sender-overview-grid">
      <div><span class="meta-label">From email</span><b>${esc(sender.email)}</b></div>
      <div><span class="meta-label">Provider</span><b>${esc(sender.provider)}</b></div>
      <div><span class="meta-label">Outgoing mail server</span><b>${esc(sender.host)}:${esc(sender.port)} ${esc(
        sender.security
      )}</b></div>
      <div><span class="meta-label">Sign-in email</span><b>${esc(sender.username || sender.email)}</b></div>
      <div><span class="meta-label">Display name</span><b>${esc(sender.name || "—")}</b></div>
      <div><span class="meta-label">Timezone</span><b>${esc(sender.timezone || "UTC")}</b></div>
      <div><span class="meta-label">Caps</span><b>${esc(caps)}</b></div>
      <div><span class="meta-label">Brand</span><b>${esc(sender.brand || "—")}</b></div>
      <div class="sender-overview-wide">
        <span class="meta-label">Reply tracking</span>
        <b>${trackingChip(sender)} <span class="muted small">${esc(imapDetail)}</span></b>
      </div>
      ${
        sender.provider === "outlook"
          ? `<div class="sender-overview-wide"><span class="meta-label">Sign-in note</span><b>Microsoft 365 requires a different sign-in method and can't use a mailbox password.</b></div>`
          : ""
      }
    </div>`;

  $("sd-dkim").value = sender.dkim_selector || "";
  $("sd-spf").value = sender.spf_include || "";
  $("sd-dmarc").value = sender.dmarc_policy || "none";
  $("sd-imap-host").value = sender.imap_host || "";
  $("sd-imap-port").value = sender.imap_port || "";
  $("sd-imap-security").value = sender.imap_security || "";
  $("sd-imap-username").value = sender.imap_username || "";
  $("sd-imap-enabled").checked = Boolean(sender.imap_enabled);
  $("sd-hourly").value = sender.hourly_limit || 0;
  $("sd-daily").value = sender.daily_limit || 0;
  $("sd-warmup-disabled").checked = Boolean(sender.warmup_disabled);
  $("sd-warmup-note").textContent = sender.warmup_active
    ? `Warm-up is active with about ${Number(sender.warmup_days_remaining || 0)} day(s) left.`
    : "Warm-up is not limiting this sender right now.";
  $("sd-imap-result").classList.add("hidden");
}

async function openSenderDetail(senderId) {
  state.detailSenderId = senderId;
  state.senderTab = "overview";
  showPage("sender-detail");
  $("sender-overview-body").innerHTML = '<p class="muted small">Loading sender…</p>';
  try {
    const sender = await api(`/api/senders/${encodeURIComponent(senderId)}`);
    renderSenderDetail(sender);
    showSenderDetailTab("overview");
  } catch (error) {
    notify(error.message, "error");
    showPage("senders");
  }
}

async function saveSenderSection(payload, button, message) {
  const sender = state.detailSender;
  if (!sender) return;
  await withBusy(button, "Saving…", async () => {
    try {
      const updated = await api(`/api/senders/${encodeURIComponent(sender.id)}`, {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      renderSenderDetail(updated);
      await refreshAll();
      notify(message);
    } catch (error) {
      notify(error.message, "error");
    }
  });
}

function renderSenderImapTest(result) {
  const box = $("sd-imap-result");
  if (!box) return;
  if (result.ok) {
    box.textContent = `Reply tracking is connected — ${Number(result.message_count || 0)} messages found in the inbox.`;
    box.className = "notice info";
  } else {
    const hint =
      state.detailSender &&
      state.detailSender.provider === "zoho" &&
      result.error_kind === "auth"
        ? ZOHO_IMAP_HINT
        : "";
    renderImapFailure(box, result.error, hint);
    box.className = "notice error";
  }
  box.classList.remove("hidden");
}

$("sender-detail-back").addEventListener("click", () => showPage("senders"));
document.querySelectorAll("[data-sender-tab]").forEach((button) => {
  button.addEventListener("click", () => showSenderDetailTab(button.dataset.senderTab));
});
$("sender-detail-edit").addEventListener("click", () => {
  if (state.detailSender) openSenderModal(state.detailSender);
});
$("sender-detail-test").addEventListener("click", () => {
  if (state.detailSender) openTestModal(state.detailSender);
});
$("sender-detail-delete").addEventListener("click", async (event) => {
  const sender = state.detailSender;
  if (!sender) return;
  const confirmed = await confirmAction(
    "Delete sender?",
    `${sender.email} will be removed. Campaigns using it must be reassigned first.`,
    "Delete"
  );
  if (!confirmed) return;
  await withBusy(event.currentTarget, "Deleting…", async () => {
    try {
      await api(`/api/senders/${encodeURIComponent(sender.id)}`, { method: "DELETE" });
      notify("Sender deleted.");
      showPage("senders");
      await refreshAll();
    } catch (error) {
      notify(error.message, "error");
    }
  });
});
$("sd-save-auth").addEventListener("click", (event) =>
  saveSenderSection(
    {
      dkim_selector: $("sd-dkim").value.trim(),
      spf_include: $("sd-spf").value.trim(),
      dmarc_policy: $("sd-dmarc").value,
    },
    event.currentTarget,
    "Domain settings saved."
  )
);
$("sd-imap-save").addEventListener("click", (event) =>
  saveSenderSection(
    {
      imap_host: $("sd-imap-host").value.trim(),
      imap_port: Number($("sd-imap-port").value) || 0,
      imap_security: $("sd-imap-security").value,
      imap_username: $("sd-imap-username").value.trim(),
      imap_enabled: $("sd-imap-enabled").checked,
    },
    event.currentTarget,
    "Reply settings saved."
  )
);
$("sd-save-limits").addEventListener("click", (event) => {
  const hourly = Number($("sd-hourly").value);
  const daily = Number($("sd-daily").value);
  if (!Number.isInteger(hourly) || hourly < 0 || hourly > 100) {
    notify("Hourly cap must be a whole number from 0 to 100.", "error");
    return;
  }
  if (!Number.isInteger(daily) || daily < 0 || daily > 1000) {
    notify("Daily cap must be a whole number from 0 to 1000.", "error");
    return;
  }
  saveSenderSection(
    {
      hourly_limit: hourly,
      daily_limit: daily,
      warmup_disabled: $("sd-warmup-disabled").checked,
    },
    event.currentTarget,
    "Sender limits saved."
  );
});
$("sd-dns-check").addEventListener("click", async (event) => {
  const sender = state.detailSender;
  if (!sender) return;
  const container = $("sd-dns-result");
  container.innerHTML = '<p class="muted small">Checking your domain…</p>';
  await withBusy(event.currentTarget, "Checking…", async () => {
    try {
      const data = await api(`/api/senders/${encodeURIComponent(sender.id)}/deliverability`);
      container.innerHTML = dnsHtml(data);
    } catch (error) {
      container.innerHTML = `<div class="notice error">${esc(error.message)}</div>`;
    }
  });
});
$("sd-imap-test").addEventListener("click", async (event) => {
  const sender = state.detailSender;
  if (!sender) return;
  const box = $("sd-imap-result");
  box.textContent = "Checking reply tracking…";
  box.className = "notice info";
  box.classList.remove("hidden");
  await withBusy(event.currentTarget, "Testing…", async () => {
    try {
      renderSenderImapTest(
        await api(`/api/senders/${encodeURIComponent(sender.id)}/imap-test`, { method: "POST" })
      );
    } catch (error) {
      renderSenderImapTest({ ok: false, error: error.message });
    }
  });
});

function openSenderModal(sender = null) {
  state.editing.sender = sender;
  $("sender-modal-title").textContent = sender ? "Edit email account" : "Add email account";
  // Providers that are no longer offered (Outlook/M365 needs OAuth) stay visible
  // for saved senders so editing one cannot silently rewrite its provider.
  const providerSelect = $("sender-provider");
  providerSelect.querySelectorAll("option[data-legacy]").forEach((option) => option.remove());
  if (
    sender?.provider &&
    ![...providerSelect.options].some((option) => option.value === sender.provider)
  ) {
    const option = document.createElement("option");
    option.value = sender.provider;
    option.textContent = `${sender.provider} (legacy — OAuth required)`;
    option.dataset.legacy = "1";
    providerSelect.append(option);
  }
  activeSenderProvider = sender?.provider || "smtp";
  $("sender-email").value = sender?.email || "";
  $("sender-name").value = sender?.name || "";
  $("sender-provider").value = sender?.provider || "smtp";
  $("sender-host").value = sender?.host || "";
  $("sender-port").value = sender?.port || "";
  $("sender-security").value = sender?.security || "ssl";
  $("sender-username").value = sender?.username || "";
  $("sender-password").value = "";
  $("sender-password").placeholder = sender
    ? "Leave blank to keep the saved password"
    : "Password supplied by your email provider";
  $("sender-connection-details").open = activeSenderProvider === "smtp";
  applySenderProviderHints(activeSenderProvider);
  $("sender-password-req").classList.toggle("hidden", Boolean(sender));
  $("sender-brand").value = sender?.brand || "";
  $("sender-dkim").value = sender?.dkim_selector || "";
  $("sender-spf").value = sender?.spf_include || "";
  $("sender-dmarc").value = sender?.dmarc_policy || "none";
  $("sender-timezone").value = sender?.timezone || "UTC";
  $("sender-hourly").value = sender?.hourly_limit || 0;
  $("sender-daily").value = sender?.daily_limit || 0;
  $("sender-warmup-disabled").checked = Boolean(sender?.warmup_disabled);
  $("sender-imap-host").value = sender?.imap_host || "";
  $("sender-imap-port").value = sender?.imap_port || "";
  $("sender-imap-security").value = sender?.imap_security || "";
  $("sender-imap-username").value = sender?.imap_username || "";
  $("sender-imap-enabled").checked = Boolean(sender?.imap_enabled);
  fillSelect(
    $("sender-reply-inbox"),
    (state.senders || []).filter(
      (item) => item.id !== sender?.id && (item.imap_enabled || item.gmail_push_enabled)
    ),
    "This account's own inbox",
    (item) => item.email,
    sender?.reply_inbox_sender_id || ""
  );
  renderSenderImapHealth(sender);
  setFormError("sender-form-error", "");
  openModal("sender-modal");
}

function applySenderProviderDefaults(provider) {
  const next = SENDER_DEFAULTS[provider] || SENDER_DEFAULTS.smtp;
  const previous = SENDER_DEFAULTS[activeSenderProvider] || SENDER_DEFAULTS.smtp;
  const fields = [
    ["sender-host", next.host, previous.host],
    ["sender-port", next.port, previous.port],
    ["sender-security", next.security, previous.security],
    ["sender-spf", next.spfInclude, previous.spfInclude],
    ["sender-imap-host", next.imapHost, previous.imapHost],
    ["sender-imap-port", next.imapPort, previous.imapPort],
    ["sender-imap-security", next.imapSecurity, previous.imapSecurity],
  ];
  for (const [id, value, previousValue] of fields) {
    const input = $(id);
    // Only fill fields that are empty or still hold the previous provider's
    // default; custom hosts, ports, and SPF includes are left untouched.
    if (input.value.trim() === "" || input.value === String(previousValue)) {
      input.value = value === 0 ? "" : value;
    }
  }
  activeSenderProvider = provider;
}

function applySenderProviderHints(provider) {
  const preset = SENDER_DEFAULTS[provider] || SENDER_DEFAULTS.smtp;
  $("sender-host").placeholder = preset.hostPlaceholder;
  $("sender-port").placeholder = preset.portPlaceholder;
  if ($("sender-imap-host")) $("sender-imap-host").placeholder = preset.imapHostPlaceholder;
  if ($("sender-imap-port")) $("sender-imap-port").placeholder = preset.imapPortPlaceholder;
  const hint = $("sender-provider-hint");
  if (hint) hint.textContent = preset.hint;
}

$("sender-provider").addEventListener("change", (event) => {
  applySenderProviderDefaults(event.target.value);
  applySenderProviderHints(event.target.value);
  $("sender-connection-details").open = event.target.value === "smtp";
});

$("sender-list").addEventListener("click", async (event) => {
  const details = event.target.closest("button[data-act=\"details\"]");
  if (details) return openSenderDetail(details.dataset.id);
  const button = event.target.closest("button[data-act]");
  if (!button) return;
  const sender = state.senders.find((item) => item.id === button.dataset.id);
  if (!sender) return;
  const act = button.dataset.act;
  if (act === "edit") return openSenderModal(sender);
  if (act === "dns") return openDns(sender.id);
  if (act === "test") return openTestModal(sender);
  if (act === "delete") {
    const confirmed = await confirmAction(
      "Delete sender?",
      `${sender.email} will be removed. Campaigns using it must be reassigned first.`,
      "Delete"
    );
    if (!confirmed) return;
    try {
      await api(`/api/senders/${encodeURIComponent(sender.id)}`, { method: "DELETE" });
      notify("Email account removed.");
      await refreshAll();
    } catch (error) {
      notify(error.message, "error");
    }
  }
});

$("sender-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  setFormError("sender-form-error", "");
  const sender = state.editing.sender;
  const password = $("sender-password").value;
  const payload = {
    email: $("sender-email").value.trim(),
    name: $("sender-name").value.trim(),
    provider: $("sender-provider").value,
    host: $("sender-host").value.trim(),
    port: Number($("sender-port").value) || 465,
    security: $("sender-security").value,
    username: $("sender-username").value.trim() || $("sender-email").value.trim(),
    brand: $("sender-brand").value.trim(),
    dkim_selector: $("sender-dkim").value.trim(),
    spf_include: $("sender-spf").value.trim(),
    dmarc_policy: $("sender-dmarc").value || "none",
    timezone: $("sender-timezone").value.trim() || "UTC",
    hourly_limit: Number($("sender-hourly").value) || 0,
    daily_limit: Number($("sender-daily").value) || 0,
    warmup_disabled: $("sender-warmup-disabled").checked,
    imap_host: $("sender-imap-host").value.trim(),
    imap_port: Number($("sender-imap-port").value) || 0,
    imap_security: $("sender-imap-security").value,
    imap_username: $("sender-imap-username").value.trim(),
    imap_enabled: $("sender-imap-enabled").checked,
    reply_inbox_sender_id: $("sender-reply-inbox").value,
  };
  if (password) payload.password = password;
  if (!sender && !password) {
    setFormError("sender-form-error", "Enter the password required by your email provider.");
    return;
  }
  await withBusy($("save-sender-button"), "Saving…", async () => {
    try {
      await api(sender ? `/api/senders/${encodeURIComponent(sender.id)}` : "/api/senders", {
        method: sender ? "PUT" : "POST",
        body: JSON.stringify(payload),
      });
      closeModal("sender-modal");
      notify(sender ? "Email account updated." : "Email account added.");
      await refreshAll();
    } catch (error) {
      setFormError("sender-form-error", error.message);
    }
  });
});

/* ------------------------------------------------------------------ */
/* Brands                                                              */
/* ------------------------------------------------------------------ */

function renderBrands() {
  const list = $("brand-list");
  if (!state.brands.length) {
    list.innerHTML = `<div class="empty">No brands yet. Add the domain and signature once, then reuse it in campaigns.</div>`;
    return;
  }
  list.innerHTML = state.brands
    .map(
      (brand) => `
      <article class="entity-card">
        <div class="entity-head">
          <div>
            <h3>${esc(brand.name)}</h3>
            <p class="entity-sub">${esc(brand.domain || "No domain")}${
              brand.website ? ` · ${esc(brand.website)}` : ""
            }</p>
          </div>
          <div class="entity-actions">
            <button type="button" class="btn btn-ghost btn-sm" data-act="edit" data-id="${esc(brand.id)}">Edit</button>
            <button type="button" class="btn btn-danger-ghost btn-sm" data-act="delete" data-id="${esc(brand.id)}">Delete</button>
          </div>
        </div>
        <div class="entity-meta">
          <span>${esc((brand.description || brand.signature || "No description").slice(0, 200))}</span>
        </div>
      </article>`
    )
    .join("");
}

function openBrandModal(brand = null) {
  state.editing.brand = brand;
  $("brand-modal-title").textContent = brand ? "Edit brand" : "New brand";
  $("brand-name").value = brand?.name || "";
  $("brand-domain").value = brand?.domain || "";
  $("brand-website").value = brand?.website || "";
  $("brand-description").value = brand?.description || "";
  $("brand-signature").value = brand?.signature || "";
  setFormError("brand-form-error", "");
  openModal("brand-modal");
}

$("brand-list").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-act]");
  if (!button) return;
  const brand = state.brands.find((item) => item.id === button.dataset.id);
  if (!brand) return;
  if (button.dataset.act === "edit") return openBrandModal(brand);
  if (button.dataset.act === "delete") {
    const confirmed = await confirmAction(
      "Delete brand?",
      `"${brand.name}" will be removed. Campaigns using it must be reassigned first.`,
      "Delete"
    );
    if (!confirmed) return;
    try {
      await api(`/api/brands/${encodeURIComponent(brand.id)}`, { method: "DELETE" });
      notify("Brand deleted.");
      await refreshAll();
    } catch (error) {
      notify(error.message, "error");
    }
  }
});

$("brand-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  setFormError("brand-form-error", "");
  const brand = state.editing.brand;
  const payload = {
    name: $("brand-name").value.trim(),
    domain: $("brand-domain").value.trim(),
    website: $("brand-website").value.trim(),
    description: $("brand-description").value.trim(),
    signature: $("brand-signature").value.trim(),
  };
  await withBusy($("save-brand-button"), "Saving…", async () => {
    try {
      await api(brand ? `/api/brands/${encodeURIComponent(brand.id)}` : "/api/brands", {
        method: brand ? "PUT" : "POST",
        body: JSON.stringify(payload),
      });
      closeModal("brand-modal");
      notify(brand ? "Brand updated." : "Brand created.");
      await refreshAll();
    } catch (error) {
      setFormError("brand-form-error", error.message);
    }
  });
});

/* ------------------------------------------------------------------ */
/* Report                                                              */
/* ------------------------------------------------------------------ */

function reportTile(label, value) {
  return `<div class="report-tile"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`;
}

function showCampaignDetailTab(tab) {
  state.detailTab = tab;
  document.querySelectorAll("[data-detail-tab]").forEach((button) => {
    const active = button.dataset.detailTab === tab;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  });
  ["queue", "report", "settings"].forEach((name) => {
    const panel = $(`campaign-detail-${name}`);
    if (panel) panel.classList.toggle("hidden", name !== tab);
  });
}

function queueFilterMatch(recipient, filter) {
  if (filter === "replied") return recipient.status === "replied";
  if (filter === "bounced") return recipient.status === "bounced";
  if (filter === "awaiting") return recipient.status === "awaiting_followup";
  if (filter === "deduped") return recipient.status === "deduped";
  if (filter === "queued") return ["queued", "scheduled", "sending"].includes(recipient.status);
  if (filter === "failed") return recipient.status === "failed";
  return true;
}

function renderRecipientRows(report) {
  const filter = state.reportFilter || "all";
  const rows = (report.recipients || [])
    .filter((recipient) => queueFilterMatch(recipient, filter))
    .map((recipient) => {
      const options = [
        "sent",
        "inboxed",
        "spam_alert",
        "awaiting_followup",
        "replied",
        "bounced",
        "failed",
        "skipped",
      ]
        .map(
          (status) =>
            `<option value="${status}"${status === recipient.status ? " selected" : ""}>${status.replace(
              /_/g,
              " "
            )}</option>`
        )
        .join("");
      const replyTitle =
        recipient.status === "replied"
          ? `${recipient.reply_kind === "auto_reply" ? "Auto-reply" : "Human reply"}${
              recipient.reply_snippet ? ` — ${String(recipient.reply_snippet).slice(0, 200)}` : ""
            }`
          : recipient.sequence_stop_reason || "";
      const dedupState =
        recipient.deduped_by_status && recipient.deduped_by_status !== "sent"
          ? ` (${String(recipient.deduped_by_status).replace(/_/g, " ")})`
          : "";
      const statusTitle =
        recipient.status === "deduped"
          ? `Already pitched in ${recipient.deduped_by_campaign_name || "another campaign"} on ${
              fmtDate(recipient.deduped_at) || "an earlier date"
            }${dedupState}`
          : replyTitle;
      return `<tr>
        <td class="email-cell">${esc(recipient.email)}</td>
        <td>${esc(recipient.first_name || "—")}<br><span class="muted small">${esc(
          recipient.company_name || ""
        )}</span></td>
        <td title="${esc(statusTitle)}">${statusChip(recipient.status)}</td>
        <td>${Number(recipient.followup_step || 0)}</td>
        <td class="muted small">${esc(fmtDate(recipient.next_followup_at))}</td>
        <td><select data-recipient="${esc(recipient.id)}" aria-label="Update status">${options}</select></td>
        <td class="muted small">${esc(fmtDate(recipient.updated_at))}</td>
      </tr>`;
    })
    .join("");
  $("campaign-detail-queue-body").innerHTML =
    rows || `<tr><td colspan="7" class="muted">No recipients match this filter.</td></tr>`;
}

function renderCampaignDetail(report) {
  const campaign = report.campaign || {};
  const counts = report.counts || {};
  state.report = report;

  $("campaign-detail-name").textContent = campaign.name || "Campaign";
  $("campaign-detail-status").innerHTML = statusChip(campaign.status);
  $("campaign-detail-sub").textContent = `${campaign.sender_email || "No sender"} · ${
    campaign.template_name || "No template"
  } · ${campaign.timezone || "UTC"}`;

  const chips = [
    ["Total", counts.total],
    ["Sent", counts.sent],
    ["Replied", counts.replied],
    ["Awaiting", counts.pending_followup ?? counts.awaiting_followup],
    ["Bounced", counts.bounced],
    ["In progress", Number(counts.queued || 0) + Number(counts.scheduled || 0)],
    ["Deduplicated", counts.deduped],
  ];
  $("campaign-detail-counts").innerHTML = chips
    .map(
      ([label, value]) =>
        `<span class="count-pill"><b>${Number(value || 0).toLocaleString()}</b>${esc(label)}</span>`
    )
    .join("");

  document.querySelectorAll("[data-queue-filter]").forEach((button) => {
    const active = button.dataset.queueFilter === (state.reportFilter || "all");
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  });
  renderRecipientRows(report);

  const delivery = report.deliverability || {};
  $("campaign-detail-tiles").innerHTML = `
    ${reportTile("Sent", counts.sent ?? 0)}
    ${reportTile("Replied", counts.replied ?? 0)}
    ${reportTile("Bounced", counts.bounced ?? 0)}
    ${reportTile("Deduplicated", counts.deduped ?? 0)}
    ${reportTile("Total recipients", counts.total ?? 0)}
    ${reportTile("In progress", Number(counts.queued || 0) + Number(counts.scheduled || 0))}
    ${reportTile("Inboxed", counts.inboxed ?? 0)}
    ${reportTile("Bounce rate", `${delivery.bounce_rate ?? 0}%`)}`;

  const events = (report.events || [])
    .map(
      (event) => `<div class="event-row"><time>${esc(fmtDate(event.created_at))}</time>
        <span>${esc(event.message || event.status || "")}</span>
        <span class="muted small">${esc(event.email || "")}</span></div>`
    )
    .join("");
  $("campaign-detail-events").innerHTML = events || `<p class="muted small">No events yet.</p>`;

  const toggle = $("campaign-detail-toggle");
  if (campaign.status === "running") {
    toggle.textContent = "Pause";
    toggle.dataset.mode = "pause";
  } else if (campaign.status === "completed") {
    toggle.textContent = "Try again";
    toggle.dataset.mode = "requeue";
  } else {
    toggle.textContent = "Start";
    toggle.dataset.mode = "start";
  }

  renderFollowupEditor(
    $("settings-followups"),
    campaign.followups || [],
    campaign.followup_enabled !== false,
    campaign.template_id || ""
  );
  setFormError("settings-form-error", "");
  showCampaignDetailTab(state.detailTab || "queue");
}

async function openCampaignDetail(campaignId) {
  state.detailCampaignId = campaignId;
  state.detailTab = "queue";
  state.reportFilter = "all";
  showPage("campaign-detail");
  $("campaign-detail-name").textContent = "Loading…";
  $("campaign-detail-status").innerHTML = "";
  $("campaign-detail-sub").textContent = "";
  $("campaign-detail-queue-body").innerHTML =
    '<tr><td colspan="7" class="muted">Loading recipients…</td></tr>';
  try {
    const report = await api(`/api/campaigns/${encodeURIComponent(campaignId)}?limit=300`);
    renderCampaignDetail(report);
  } catch (error) {
    $("campaign-detail-queue-body").innerHTML =
      `<tr><td colspan="7" class="muted">${esc(error.message)}</td></tr>`;
    notify(error.message, "error");
  }
}

async function toggleCampaignFromDetail(button) {
  const report = state.report;
  if (!report) return;
  const campaign = report.campaign;
  const mode = button.dataset.mode;
  await withBusy(button, "Working…", async () => {
    try {
      if (mode === "start") {
        await startCampaign(campaign);
      } else if (mode === "pause") {
        await api(`/api/campaigns/${encodeURIComponent(campaign.id)}/pause`, { method: "POST" });
        notify("Campaign paused.");
      } else {
        await api(`/api/campaigns/${encodeURIComponent(campaign.id)}/requeue`, {
          method: "POST",
        });
        notify("Campaign is ready to try again.");
      }
      await refreshAll();
      await openCampaignDetail(campaign.id);
    } catch (error) {
      notify(error.message, "error");
    }
  });
}

$("campaign-detail-back").addEventListener("click", () => showPage("campaigns"));
document.querySelectorAll("[data-detail-tab]").forEach((button) => {
  button.addEventListener("click", () => showCampaignDetailTab(button.dataset.detailTab));
});
$("campaign-detail-filters").addEventListener("click", (event) => {
  const button = event.target.closest("[data-queue-filter]");
  if (!button || !state.report) return;
  state.reportFilter = button.dataset.queueFilter;
  renderCampaignDetail(state.report);
});
$("campaign-detail-queue-body").addEventListener("change", async (event) => {
  const select = event.target.closest("select[data-recipient]");
  if (!select || !state.report) return;
  const campaignId = state.report.campaign.id;
  try {
    await api(
      `/api/campaigns/${encodeURIComponent(campaignId)}/recipients/${encodeURIComponent(
        select.dataset.recipient
      )}/status`,
      { method: "POST", body: JSON.stringify({ status: select.value }) }
    );
    notify("Recipient status updated.");
    await refreshAll();
    await openCampaignDetail(campaignId);
  } catch (error) {
    notify(error.message, "error");
  }
});
$("campaign-detail-sync").addEventListener("click", async (event) => {
  const campaign = state.report && state.report.campaign;
  if (!campaign) return;
  await withBusy(event.currentTarget, "Syncing…", async () => {
    try {
      const result = await api(`/api/campaigns/${encodeURIComponent(campaign.id)}/sync`, {
        method: "POST",
      });
      notify(`Synced ${Number(result.added || 0)} new leads.`);
      await refreshAll();
      await openCampaignDetail(campaign.id);
    } catch (error) {
      notify(error.message, "error");
    }
  });
});
$("campaign-detail-edit").addEventListener("click", () => {
  if (state.report && state.report.campaign) openCampaignModal(state.report.campaign);
});
$("campaign-detail-toggle").addEventListener("click", (event) =>
  toggleCampaignFromDetail(event.currentTarget)
);

$("save-followups-button").addEventListener("click", async (event) => {
  const report = state.report;
  if (!report) return;
  setFormError("settings-form-error", "");
  const steps = collectFollowups($("settings-followups"));
  await withBusy(event.currentTarget, "Saving…", async () => {
    try {
      await api(`/api/campaigns/${encodeURIComponent(report.campaign.id)}`, {
        method: "PUT",
        body: JSON.stringify({
          template_id: $("settings-sequence-template").value,
          followups: steps,
          followup_enabled: steps.length > 0 && $("settings-followup-enabled").checked,
        }),
      });
      notify("Follow-ups saved.");
      await refreshAll();
      await openCampaignDetail(report.campaign.id);
      showCampaignDetailTab("settings");
    } catch (error) {
      setFormError("settings-form-error", error.message);
    }
  });
});

/* ------------------------------------------------------------------ */
/* DNS + sender tests                                                  */
/* ------------------------------------------------------------------ */

function dnsCheckRow(label, check) {
  if (!check) return "";
  const status = check.status || "unknown";
  const statusLabel = {
    pass: "Ready",
    missing: "Needs setup",
    error: "Could not check",
    unknown: "Not checked",
  }[status] || status;
  return `<div class="dns-row ${esc(status)}">
    <div class="dns-head"><strong>${esc(label)}</strong><span class="status-chip ${esc(status)}">${esc(
      statusLabel
    )}</span></div>
    <span class="muted small">${esc(check.detail || "")}</span>
    ${check.record ? `<code>${esc(check.record)}</code>` : ""}
  </div>`;
}

function dnsHtml(data) {
  const setup = data.setup || {};
  const recordLabels = {
    spf: "Approved email services (SPF)",
    dkim: "Message signature (DKIM)",
    dmarc: "Spoofing protection (DMARC)",
  };
  const setupRows = Object.entries(setup)
    .map(
      ([key, record]) => `<div class="dns-row">
        <div class="dns-head"><strong>${esc(recordLabels[key.toLowerCase()] || key.toUpperCase())} record to add</strong><span class="muted small">${esc(
          record.type || "TXT"
        )}</span></div>
        <code>${esc(record.host || "")}</code>
        <code>${esc(record.value || "")}</code>
        <span class="muted small">${esc(record.note || "")}</span>
      </div>`
    )
    .join("");
  const tips = (data.tips || []).map((tip) => `<li>${esc(tip)}</li>`).join("");
  return `
    <div class="dns-grid">
      ${dnsCheckRow("Approved email services (SPF)", data.spf)}
      ${dnsCheckRow("Message signature (DKIM)", data.dkim)}
      ${dnsCheckRow("Spoofing protection (DMARC)", data.dmarc)}
    </div>
    <div class="report-section"><h4>Recommended records</h4><div class="dns-grid">${setupRows}</div></div>
    <div class="report-section"><h4>Notes</h4><ul class="dns-tips">${tips}</ul></div>`;
}

function renderDns(data) {
  $("dns-subtitle").textContent = `${data.domain || "Your domain"} · ${
    data.authenticated ? "Ready to send" : "Needs setup"
  }`;
  $("dns-body").innerHTML = dnsHtml(data);
}

async function openDns(senderId, initialData = null) {
  state.dnsSenderId = senderId;
  openModal("dns-modal");
  if (initialData) {
    renderDns(initialData);
    return;
  }
  $("dns-body").innerHTML = `<p class="muted">Checking your domain…</p>`;
  try {
    const data = await api(`/api/senders/${encodeURIComponent(senderId)}/deliverability`);
    renderDns(data);
  } catch (error) {
    $("dns-body").innerHTML = `<div class="notice error">${esc(error.message)}</div>`;
  }
}

$("dns-refresh-button").addEventListener("click", async (event) => {
  if (!state.dnsSenderId) return;
  await withBusy(event.currentTarget, "Checking…", async () => {
    try {
      const data = await api(
        `/api/senders/${encodeURIComponent(state.dnsSenderId)}/deliverability?refresh=true`
      );
      renderDns(data);
    } catch (error) {
      notify(error.message, "error");
    }
  });
});

function openTestModal(sender) {
  state.testSenderId = sender.id;
  $("test-modal-title").textContent = `Check ${sender.email}`;
  $("test-subtitle").textContent =
    "Add an address to send a sample email. Leave it blank to check that this account can connect.";
  $("test-recipient").value = "";
  $("test-result").classList.add("hidden");
  updateTestActionLabel();
  openModal("test-modal");
}

function updateTestActionLabel() {
  $("run-test-button").textContent = $("test-recipient").value.trim()
    ? "Send sample email"
    : "Check account";
}

$("test-recipient").addEventListener("input", updateTestActionLabel);

$("test-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const resultBox = $("test-result");
  const recipient = $("test-recipient").value.trim();
  await withBusy(
    $("run-test-button"),
    recipient ? "Sending sample…" : "Checking account…",
    async () => {
    try {
      const result = await api(`/api/senders/${encodeURIComponent(state.testSenderId)}/test`, {
        method: "POST",
        body: JSON.stringify({ recipient }),
      });
      resultBox.textContent =
        result.message || (result.ok ? "Email account is ready." : "We couldn't check this account.");
      resultBox.className = `notice ${result.ok ? "info" : "error"}`;
      resultBox.classList.remove("hidden");
    } catch (error) {
      resultBox.textContent = error.message;
      resultBox.className = "notice error";
      resultBox.classList.remove("hidden");
    }
  });
});

/* ------------------------------------------------------------------ */
/* Confirm dialog                                                      */
/* ------------------------------------------------------------------ */

function confirmAction(title, message, acceptLabel = "Confirm") {
  $("confirm-title").textContent = title;
  $("confirm-message").textContent = message;
  $("confirm-accept").textContent = acceptLabel;
  openModal("confirm-modal");
  return new Promise((resolve) => {
    state.confirmResolve = resolve;
  });
}

function settleConfirm(result) {
  closeModal("confirm-modal");
  const resolve = state.confirmResolve;
  state.confirmResolve = null;
  if (resolve) resolve(result);
}

$("confirm-accept").addEventListener("click", () => settleConfirm(true));
$("confirm-cancel").addEventListener("click", () => settleConfirm(false));
$("confirm-modal").addEventListener("click", (event) => {
  if (event.target === $("confirm-modal")) settleConfirm(false);
});

/* ------------------------------------------------------------------ */
/* Tabs, modals, shell                                                 */
/* ------------------------------------------------------------------ */


document.querySelectorAll("[data-close]").forEach((button) => {
  button.addEventListener("click", () => closeModal(button.dataset.close));
});

document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
  backdrop.addEventListener("click", (event) => {
    if (event.target === backdrop && backdrop.id !== "confirm-modal") {
      backdrop.classList.add("hidden");
    }
  });
});

$("new-campaign-button").addEventListener("click", () => openCampaignModal());
const quickNewCampaign = $("quick-new-campaign");
if (quickNewCampaign) quickNewCampaign.addEventListener("click", () => openCampaignModal());
$("new-template-button").addEventListener("click", () => openTemplateModal());
$("new-sender-button").addEventListener("click", () => openSenderModal());
$("new-brand-button").addEventListener("click", () => openBrandModal());
$("refresh-button").addEventListener("click", (event) =>
  withBusy(event.currentTarget, "Refreshing…", refreshAll)
);

$("run-queue-button").addEventListener("click", async (event) => {
  await withBusy(event.currentTarget, "Running…", async () => {
    try {
      const result = await api("/api/queue/tick", { method: "POST" });
      const processed = Number(result.processed || 0);
      notify(`${processed} pending email${processed === 1 ? "" : "s"} processed.`);
      await refreshAll();
    } catch (error) {
      notify(error.message, "error");
    }
  });
});

$("logout-button").addEventListener("click", async () => {
  try {
    await api("/api/auth/logout", { method: "POST" });
  } catch (error) {
    /* Ignore: redirect regardless. */
  }
  window.location.assign("/login");
});

const limitsForm = $("settings-limits-form");
if (limitsForm) {
  limitsForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const hourly = Number($("limit-hourly").value);
    const daily = Number($("limit-daily").value);
    if (!Number.isInteger(hourly) || hourly < 1 || hourly > 100) {
      notify("Emails per hour must be a whole number from 1 to 100.", "error");
      return;
    }
    if (!Number.isInteger(daily) || daily < 1 || daily > 500) {
      notify("Emails per day must be a whole number from 1 to 500.", "error");
      return;
    }
    await withBusy($("save-limits-button"), "Saving…", async () => {
      const result = await api("/api/outreach/limits", {
        method: "PUT",
        body: JSON.stringify({ hourly_limit: hourly, daily_limit: daily }),
      });
      notify(
        `Limits saved: ${result.limits.hourly_limit}/hr · ${result.limits.daily_limit}/day.`
      );
      await loadOverview();
    });
  });
}

const catchupToggle = $("catchup-enabled");
if (catchupToggle) {
  catchupToggle.addEventListener("change", async () => {
    const enabled = catchupToggle.checked;
    catchupToggle.disabled = true;
    try {
      renderCatchupStatus(
        await api("/api/settings/serverless", {
          method: "PUT",
          body: JSON.stringify({ serverless_catchup_enabled: enabled }),
        })
      );
      notify(
        enabled
          ? "Automatic checks for missed emails enabled."
          : "Automatic checks for missed emails disabled."
      );
    } catch (error) {
      catchupToggle.checked = !enabled;
      notify(error.message, "error");
    } finally {
      catchupToggle.disabled = false;
    }
  });
}

async function runCatchup(button) {
  await withBusy(button, "Checking…", async () => {
    const result = await api("/api/queue/wake", { method: "POST" });
    renderCatchupStatus(result);
    notify(
      !result.serverless_catchup_enabled
        ? "Automatic checks are turned off in Settings."
        : result.dispatch
          ? "Checked for missed emails and processed them."
          : "A check already ran in the last minute."
    );
    await refreshAll();
  });
}

const forceCatchupButton = $("force-catchup-button");
if (forceCatchupButton) {
  forceCatchupButton.addEventListener("click", (event) => runCatchup(event.currentTarget));
}
const quickCatchup = $("quick-force-catchup");
if (quickCatchup) {
  quickCatchup.addEventListener("click", (event) => runCatchup(event.currentTarget));
}

async function initAuth() {
  try {
    const me = await api("/api/auth/me");
    if (!me.auth_enabled) {
      $("account-block").classList.add("hidden");
      $("logout-button").classList.add("hidden");
      const account = $("settings-account");
      if (account) account.textContent = "Sign-in not required";
      return true;
    }
    if (!me.authenticated) {
      window.location.assign("/login?next=/campaigns");
      return false;
    }
    const email = me.email || "";
    $("account-email").textContent = email;
    $("account-avatar").textContent = (email.charAt(0) || "A").toUpperCase();
    const account = $("settings-account");
    if (account) account.textContent = email || "Signed in";
    return true;
  } catch (error) {
    // A network blip or 5xx must not sign the user out; real 401s redirect in api().
    showNotice("Could not confirm your session. Some actions may fail until the connection recovers.", "error");
    return true;
  }
}

const initialPage = new URLSearchParams(window.location.search).get("page") || "dashboard";
showPage(initialPage);

fillHourSelects();
renderMapping();
initAuth().then(async (signedIn) => {
  if (!signedIn) return;
  // Opening the console is the wake signal for a sleeping serverless app;
  // it is fire-and-forget, so it must not delay the first render.
  const woken = wakeServer();
  await refreshAll();
  const requested = new URLSearchParams(window.location.search).get("page");
  showPage(requested || "dashboard");
  await Promise.allSettled([
    loadContactsPage(0, { refreshTotal: true }),
    loadPreflight(),
    loadCatchupSettings(),
    woken,
  ]);
});

// Campaigns send in the background, so refresh when the tab comes back into view.
let lastAutoRefresh = Date.now();
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  if (Date.now() - lastAutoRefresh < 60000) return;
  const active = document.activeElement;
  if (active && /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName)) return;
  lastAutoRefresh = Date.now();
  refreshAll().catch(() => {});
});

/* ------------------------------------------------------------------ */
/* Page swap (4 tabs, 9 pages)                                        */
/* ------------------------------------------------------------------ */

function groupOf(page) {
  return Object.keys(GROUPS).find((name) => GROUPS[name].pages.includes(page)) || "dashboard";
}

function showPage(page) {
  if (!document.getElementById(`page-${page}`)) page = "dashboard";
  const group = groupOf(page);
  const listPage = DETAIL_LIST_PAGE[page] || page;
  lastView[group] = listPage;
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.classList.toggle("hidden", panel.id !== `page-${page}`);
  });
  document.querySelectorAll(".console-tabs .tab").forEach((tab) => {
    const active = tab.dataset.group === group;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", String(active));
  });
  document.querySelectorAll(".view-switch").forEach((bar) => {
    bar.classList.toggle("hidden", bar.dataset.switch !== group || page in DETAIL_LIST_PAGE);
    bar.querySelectorAll(".switch-btn").forEach((button) => {
      const active = button.dataset.page === listPage;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    });
  });
  if (page === "contacts" && state.contactsTotal === null) {
    loadContactsPage(0, { refreshTotal: true }).catch((error) =>
      notify(error.message || "Could not load contacts.", "error")
    );
  }
}

document.querySelectorAll("[data-page]").forEach((button) => {
  button.addEventListener("click", () => showPage(button.dataset.page));
});
document.querySelectorAll(".console-tabs .tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    const group = tab.dataset.group;
    showPage(lastView[group] || GROUPS[group].home);
  });
});

/* ------------------------------------------------------------------ */
/* Campaign wizard                                                    */
/* ------------------------------------------------------------------ */

function sequenceReviewText() {
  const steps = collectFollowups($("campaign-followups"));
  if (!steps.length) return "Initial email only";
  const timing = steps.map((step) => `+${step.delay_days}d`).join(", ");
  const enabled = $("campaign-followup-enabled").checked;
  return `${steps.length} follow-up(s)${enabled ? "" : " (disabled)"} · ${timing}`;
}

let campaignWizardStep = 1;
function showCampaignWizardStep(step) {
  campaignWizardStep = step;
  document.querySelectorAll('[data-wizard="campaign"] .wizard-step').forEach((el) => {
    el.classList.toggle("hidden", Number(el.dataset.step) !== step);
  });
  const back = $("campaign-wizard-back");
  const next = $("campaign-wizard-next");
  const create = $("save-campaign-button");
  if (back) back.classList.toggle("hidden", step === 1);
  if (next) next.classList.toggle("hidden", step === 4);
  if (create) create.classList.toggle("hidden", step !== 4);
  if (step === 4) {
    const review = $("campaign-review");
    if (review) {
      review.innerHTML = `
        <span>Name: <b>${esc($("campaign-name").value.trim() || "—")}</b></span>
        <span>Sheet: <b>${esc($("campaign-sheet-url").value.trim() || "—")}</b></span>
        <span>Sender: <b>${esc($("campaign-sender").selectedOptions[0]?.textContent || "—")}</b></span>
        <span>Template: <b>${esc($("campaign-template").selectedOptions[0]?.textContent || "—")}</b></span>
        <span>Brand: <b>${esc($("campaign-brand").selectedOptions[0]?.textContent || "—")}</b></span>
        <span>Caps: <b>${esc($("campaign-hourly").value || "default")}/hr · ${esc($("campaign-daily").value || "default")}/day</b></span>
        <span>Sequence: <b>${esc(sequenceReviewText())}</b></span>
      `;
    }
  }
}

const cwNext = $("campaign-wizard-next");
if (cwNext) {
  cwNext.addEventListener("click", () => {
    if (campaignWizardStep === 1) {
      if (!$("campaign-name").value.trim()) {
        notify("Campaign name is required.", "error");
        return;
      }
      if (!$("campaign-sheet-url").value.trim()) {
        notify("Google Sheet URL is required.", "error");
        return;
      }
    }
    if (campaignWizardStep < 4) showCampaignWizardStep(campaignWizardStep + 1);
  });
}
const cwBack = $("campaign-wizard-back");
if (cwBack) {
  cwBack.addEventListener("click", () => {
    if (campaignWizardStep > 1) showCampaignWizardStep(campaignWizardStep - 1);
  });
}

// Reset wizard step when modal opens
const origOpenCampaignModal = openCampaignModal;
openCampaignModal = function (campaign = null) {
  origOpenCampaignModal(campaign);
  showCampaignWizardStep(1);
};

/* ------------------------------------------------------------------ */
/* Sender wizard                                                      */
/* ------------------------------------------------------------------ */

let senderWizardStep = 1;
function showSenderWizardStep(step) {
  senderWizardStep = step;
  document.querySelectorAll('[data-wizard="sender"] .wizard-step').forEach((el) => {
    el.classList.toggle("hidden", Number(el.dataset.step) !== step);
  });
  const back = $("sender-wizard-back");
  const next = $("sender-wizard-next");
  const save = $("save-sender-button");
  if (back) back.classList.toggle("hidden", step === 1);
  if (next) next.classList.toggle("hidden", step === 3);
  if (save) save.classList.toggle("hidden", step !== 3);
}

const swNext = $("sender-wizard-next");
if (swNext) {
  swNext.addEventListener("click", () => {
    if (senderWizardStep === 1) {
      if (!$("sender-email").value.trim()) {
        $("sender-email").focus();
        notify("Enter the email address this account will send from.", "error");
        return;
      }
      if (!state.editing.sender && !$("sender-password").value.trim()) {
        $("sender-password").focus();
        notify("Enter the password required by your email provider.", "error");
        return;
      }
      if ($("sender-provider").value === "smtp") {
        const host = $("sender-host").value.trim();
        if (!host) {
          $("sender-connection-details").open = true;
          $("sender-host").focus();
          notify("Add your provider's outgoing mail server to continue.", "error");
          return;
        }
        if (host.includes("@")) {
          $("sender-connection-details").open = true;
          $("sender-host").focus();
          notify("This needs a server name, not an email address.", "error");
          return;
        }
      }
    }
    if (senderWizardStep < 3) showSenderWizardStep(senderWizardStep + 1);
  });
}
const swBack = $("sender-wizard-back");
if (swBack) {
  swBack.addEventListener("click", () => {
    if (senderWizardStep > 1) showSenderWizardStep(senderWizardStep - 1);
  });
}

const origOpenSenderModal = openSenderModal;
openSenderModal = function (sender = null) {
  origOpenSenderModal(sender);
  showSenderWizardStep(1);
};

// Inline Test DNS button in sender wizard
const senderTestDnsBtn = $("sender-test-dns-button");
if (senderTestDnsBtn) {
  senderTestDnsBtn.addEventListener("click", async () => {
    const sender = state.editing.sender;
    const box = $("sender-dns-inline-result");
    if (!sender) {
      if (box) {
        box.textContent = "Save this email account first, then check its domain setup.";
        box.className = "notice error";
        box.classList.remove("hidden");
      }
      return;
    }
    if (box) {
      box.textContent = "Checking your domain…";
      box.className = "notice info";
      box.classList.remove("hidden");
    }
    try {
      const data = await api(`/api/senders/${encodeURIComponent(sender.id)}/deliverability`);
      const auth = data.authenticated ? "PASS" : "FAIL";
      if (box) {
        box.textContent = `Domain check ${auth === "PASS" ? "passed" : "needs attention"} — ${data.domain || ""}`;
        box.className = `notice ${data.authenticated ? "info" : "error"}`;
      }
    } catch (error) {
      if (box) {
        box.textContent = error.message;
        box.className = "notice error";
      }
    }
  });
}

// Inline Test IMAP button in sender wizard
const senderTestImapBtn = $("sender-test-imap-button");
if (senderTestImapBtn) {
  senderTestImapBtn.addEventListener("click", async () => {
    const sender = state.editing.sender;
    const box = $("sender-imap-inline-result");
    if (!sender) {
      if (box) {
        box.textContent = "Save this email account first, then check reply tracking.";
        box.className = "notice error";
        box.classList.remove("hidden");
      }
      return;
    }
    if (box) {
      box.textContent = "Checking reply tracking…";
      box.className = "notice info";
      box.classList.remove("hidden");
    }
    try {
      const data = await api(`/api/senders/${encodeURIComponent(sender.id)}/imap-test`, {
        method: "POST",
      });
      if (!box) return;
      if (data.ok) {
        box.textContent = `Reply tracking is connected — ${Number(data.message_count || 0)} messages found in the inbox.`;
        box.className = "notice info";
      } else {
        const hint =
          sender.provider === "zoho" && data.error_kind === "auth"
            ? ` ${ZOHO_IMAP_HINT}`
            : "";
        renderImapFailure(box, data.error, hint);
        box.className = "notice error";
      }
    } catch (error) {
      if (box) {
        renderImapFailure(box, resolveErrorText(error), imapPlanHint(sender));
        box.className = "notice error";
      }
    }
  });
}

const senderImapSaveBtn = $("sender-imap-save");
if (senderImapSaveBtn) {
  senderImapSaveBtn.addEventListener("click", () => $("sender-form").requestSubmit());
}

// Initialize wizard steps on load
showCampaignWizardStep(1);
showSenderWizardStep(1);
