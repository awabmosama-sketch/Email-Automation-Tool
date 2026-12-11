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
      "Sending from your own domain? Copy the host, port, and security mode from your mailbox host's SMTP settings " +
      "(usually smtp.yourdomain.com or mail.yourdomain.com), use the full mailbox address as the username, " +
      "then fill in SPF, DKIM, and DMARC for that domain below.",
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
      "Zoho: smtp.zoho.com on 465 with SSL (or 587 with STARTTLS). Use a Zoho App Password and " +
      "include:zoho.com as the SPF include.",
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
      "Gmail: smtp.gmail.com on 465 with SSL. Use a 16-character Google App Password; " +
      "the account needs 2-Step Verification enabled.",
  },
};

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
    throw new Error("Your session expired. Please sign in again.");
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
  if (!status) return;
  const tick = settings.last_catchup_tick || "";
  status.textContent = `Last catch-up: ${timeAgo(tick)}`;
  status.title = tick
    ? new Date(tick).toLocaleString()
    : "No catch-up has run yet.";
}

async function loadCatchupSettings() {
  try {
    renderCatchupStatus(await api("/api/settings/serverless"));
  } catch (error) {
    const status = $("catchup-status");
    if (status) status.textContent = "Last catch-up: unavailable";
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
  "Zoho Free plan does not include IMAP access. Upgrade to Mail Lite, or switch " +
  "this sender to a provider whose plan supports IMAP.";

function imapPlanHint(sender) {
  return sender?.provider === "zoho" && sender?.last_imap_error_kind === "auth"
    ? ZOHO_IMAP_HINT
    : "";
}

function renderSenderImapHealth(sender) {
  const box = $("sender-imap-health");
  if (!box) return;
  if (!sender) {
    box.innerHTML = `<span class="muted small">Save the sender, then test IMAP.</span>`;
    return;
  }
  const parts = [
    `<span class="muted small">Checked: ${esc(timeAgo(sender.last_imap_checked_at))}</span>`,
  ];
  if (sender.last_imap_error) {
    parts.push(`<span class="imap-error">${esc(sender.last_imap_error)}</span>`);
  } else if (sender.imap_enabled) {
    parts.push(`<span class="imap-ok">No IMAP errors.</span>`);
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

function countCell(label, value) {
  return `<div class="count-cell"><span>${esc(label)}</span><strong>${Number(value || 0)}</strong></div>`;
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
  });
});

function renderOverview(data) {
  const totals = data.totals || {};
  $("stat-sent").textContent = Number(totals.sent || 0).toLocaleString();
  $("stat-today").textContent = `${Number(totals.sent_today || 0).toLocaleString()} today`;
  $("stat-queued").textContent = Number(totals.queued || 0).toLocaleString();
  $("stat-running").textContent = `${Number(totals.running || 0)} running campaign${
    Number(totals.running || 0) === 1 ? "" : "s"
  }`;
  $("stat-bounced").textContent = Number(totals.bounced || 0).toLocaleString();
  $("stat-bounce-rate").textContent = `${Number(totals.bounce_rate || 0)}% bounce rate`;
  $("stat-inboxed").textContent = Number(totals.inboxed || 0).toLocaleString();
  $("stat-spam").textContent = Number(totals.spam_alert || 0).toLocaleString();
  $("stat-spam-rate").textContent = `${Number(totals.spam_rate || 0)}% spam rate`;

  const settingsWorker = $("settings-worker");
  if (settingsWorker) settingsWorker.textContent = data.queue_worker ? "active" : "cron mode";
  const settingsSmtp = $("settings-smtp");
  if (settingsSmtp) settingsSmtp.textContent = "default (.env)";

  const limits = data.limits || {};
  state.limits = limits;
  const hourlyInput = $("limit-hourly");
  const dailyInput = $("limit-daily");
  if (hourlyInput && limits.hourly_limit != null) {
    hourlyInput.value = limits.hourly_limit;
  }
  if (dailyInput && limits.daily_limit != null) {
    dailyInput.value = limits.daily_limit;
  }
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
    workerText.textContent = "Worker active";
  } else {
    worker.classList.remove("ready");
    workerText.textContent = "Cron mode";
  }
}

/* ------------------------------------------------------------------ */
/* Campaigns                                                           */
/* ------------------------------------------------------------------ */

function renderCampaigns() {
  const html = !state.campaigns.length
    ? `<div class="empty">No campaigns yet. Create one, paste a Google Sheet URL, then sync and start.</div>`
    : state.campaigns
    .map((campaign) => {
      const stats = campaign.stats || {};
      const toggle =
        campaign.status === "running"
          ? `<button type="button" class="btn btn-ghost btn-sm" data-act="pause" data-id="${esc(campaign.id)}">Pause</button>`
          : campaign.status === "completed"
            ? `<button type="button" class="btn btn-ghost btn-sm" data-act="requeue" data-id="${esc(campaign.id)}">Requeue</button>`
            : `<button type="button" class="btn btn-primary btn-sm" data-act="start" data-id="${esc(campaign.id)}">Start</button>`;
      const nextSend = campaign.next_send_at
        ? `<span>Next send <b>${esc(fmtDate(campaign.next_send_at))}</b></span>`
        : "";
      const limits = `${campaign.hourly_limit}/hr · ${campaign.daily_limit}/day · ${campaign.delay_min_minutes}–${campaign.delay_max_minutes} min delay`;
      return `
        <article class="entity-card">
          <div class="entity-head">
            <div>
              <h3>${esc(campaign.name)} ${statusChip(campaign.status)}</h3>
              <p class="entity-sub">${esc(campaign.sender_email || "No sender")} · ${esc(
                campaign.template_name || "No template"
              )}${campaign.brand_name ? ` · ${esc(campaign.brand_name)}` : ""}</p>
            </div>
            <div class="entity-actions">
              ${toggle}
              <button type="button" class="btn btn-ghost btn-sm" data-act="sync" data-id="${esc(campaign.id)}">Sync</button>
              <button type="button" class="btn btn-ghost btn-sm" data-act="report" data-id="${esc(campaign.id)}">Report</button>
              <button type="button" class="btn btn-ghost btn-sm" data-act="edit" data-id="${esc(campaign.id)}">Edit</button>
              <button type="button" class="btn btn-danger-ghost btn-sm" data-act="delete" data-id="${esc(campaign.id)}">Delete</button>
            </div>
          </div>
          <div class="count-strip">
            ${countCell("Total", stats.total)}
            ${countCell("Queued", Number(stats.queued || 0) + Number(stats.scheduled || 0))}
            ${countCell("Sent", stats.sent)}
            ${countCell("Inboxed", stats.inboxed)}
            ${countCell("Bounced", stats.bounced)}
            ${countCell("Spam", stats.spam_alert)}
          </div>
          <div class="entity-meta">
            <span>${esc(limits)}</span>
            <span>Window <b>${String(campaign.work_start_hour ?? 9).padStart(2, "0")}:00–${String(
              campaign.work_end_hour ?? 18
            ).padStart(2, "0")}:00</b> ${esc(campaign.timezone || "UTC")}</span>
            <span>Sheet <b>${campaign.sheet_url ? "linked" : "missing"}</b></span>
            ${nextSend}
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
          "DNS needs attention",
          `SPF, DKIM, and DMARC are not all passing for ${dns.domain || "this domain"}. Starting now can hurt inbox placement.`,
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
  if (act === "report") return openReport(campaign.id);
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
    await withBusy(button, "Requeuing…", async () => {
      await api(`/api/campaigns/${encodeURIComponent(campaign.id)}/requeue`, { method: "POST" });
      notify("Campaign requeued. Start it when you are ready.");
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
    <div class="preview-meta" style="justify-content:space-between; align-items:center;">
      <span class="meta-row">
        <span class="meta-label">Field mapping</span>
      </span>
      <span class="field-indicator" style="gap:10px;">${indicatorHtml}</span>
    </div>
    <div class="preview-meta" style="justify-content:space-between;">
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

function renderSenders() {
  const list = $("sender-list");
  if (!state.senders.length) {
    list.innerHTML = `<div class="empty">No sending accounts yet. Add an SMTP app password for the mailbox you send from.</div>`;
    return;
  }
  list.innerHTML = state.senders
    .map((sender) => {
      const caps = [];
      const warmupActive = Boolean(sender.warmup_active);
      const effectiveDaily = Number(
        sender.effective_daily_cap ?? sender.daily_limit ?? 0
      );
      if (Number(sender.hourly_limit || 0) > 0) caps.push(`${sender.hourly_limit}/hr`);
      if (warmupActive) {
        caps.push(`${effectiveDaily}/day warm-up`);
      } else if (effectiveDaily > 0) {
        caps.push(`${effectiveDaily}/day`);
      }
      return `
        <article class="entity-card">
          <div class="entity-head">
            <div>
              <h3>${esc(sender.email)} ${sender.has_password ? "" : statusChip("draft")}</h3>
              <p class="entity-sub">${esc(sender.name || "No display name")} · ${esc(
                sender.provider
              )} · ${esc(sender.host)}:${esc(sender.port)} ${esc(sender.security)}</p>
            </div>
            <div class="entity-actions">
              <button type="button" class="btn btn-ghost btn-sm" data-act="dns" data-id="${esc(sender.id)}">DNS</button>
              <button type="button" class="btn btn-ghost btn-sm" data-act="test" data-id="${esc(sender.id)}">Test</button>
              <button type="button" class="btn btn-ghost btn-sm" data-act="edit" data-id="${esc(sender.id)}">Edit</button>
              <button type="button" class="btn btn-danger-ghost btn-sm" data-act="delete" data-id="${esc(sender.id)}">Delete</button>
            </div>
          </div>
          <div class="entity-meta">
            <span>DKIM selector <b>${esc(sender.dkim_selector || "auto")}</b></span>
            <span>SPF <b>${esc(sender.spf_include || "not set")}</b></span>
            <span>DMARC <b>p=${esc(sender.dmarc_policy || "none")}</b></span>
            ${
              sender.provider === "outlook"
                ? `<span>M365 needs OAuth — this sender cannot authenticate</span>`
                : ""
            }
            <span>Timezone <b>${esc(sender.timezone || "UTC")}</b></span>
            <span>Caps <b>${esc(caps.join(" · ") || "unlimited")}</b></span>
            ${
              sender.imap_enabled
                ? `<span>IMAP <b>${
                    sender.last_imap_error
                      ? esc(sender.last_imap_error)
                      : `checked ${esc(timeAgo(sender.last_imap_checked_at))}`
                  }</b></span>`
                : ""
            }
            ${
              warmupActive
                ? `<span>Warm-up <b>${Number(sender.warmup_days_remaining || 0)} day(s) left</b></span>`
                : ""
            }
            ${sender.brand ? `<span>Brand <b>${esc(sender.brand)}</b></span>` : ""}
          </div>
        </article>`;
    })
    .join("");
}

function openSenderModal(sender = null) {
  state.editing.sender = sender;
  $("sender-modal-title").textContent = sender ? "Edit sender" : "New sender";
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
    : "SMTP or app password from your host";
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
});

$("sender-list").addEventListener("click", async (event) => {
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
      notify("Sender deleted.");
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
    username: $("sender-username").value.trim(),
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
  };
  if (password) payload.password = password;
  if (!sender && !password) {
    setFormError("sender-form-error", "An app password is required for a new sender.");
    return;
  }
  await withBusy($("save-sender-button"), "Saving…", async () => {
    try {
      await api(sender ? `/api/senders/${encodeURIComponent(sender.id)}` : "/api/senders", {
        method: sender ? "PUT" : "POST",
        body: JSON.stringify(payload),
      });
      closeModal("sender-modal");
      notify(sender ? "Sender updated." : "Sender created.");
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

function showReportTab(tab) {
  document.querySelectorAll("[data-report-tab]").forEach((button) => {
    const active = button.dataset.reportTab === tab;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  });
  $("report-body").classList.toggle("hidden", tab !== "report");
  $("report-settings").classList.toggle("hidden", tab !== "settings");
  $("report-sync-button").classList.toggle("hidden", tab !== "report");
  $("report-toggle-button").classList.toggle("hidden", tab !== "report");
}

document.querySelectorAll("[data-report-tab]").forEach((button) => {
  button.addEventListener("click", () => showReportTab(button.dataset.reportTab));
});

function renderReport(report) {
  const campaign = report.campaign || {};
  const counts = report.counts || {};
  const delivery = report.deliverability || {};
  $("report-modal-title").textContent = campaign.name || "Campaign report";
  $("report-subtitle").textContent = `${campaign.sender_email || "No sender"} · ${
    campaign.template_name || "No template"
  } · ${campaign.timezone || "UTC"}`;

  const filter = state.reportFilter || "all";
  const filterMatch = (recipient) => {
    if (filter === "replied") return recipient.status === "replied";
    if (filter === "bounced") return recipient.status === "bounced";
    if (filter === "deduped") return recipient.status === "deduped";
    if (filter === "awaiting") return recipient.status === "awaiting_followup";
    return true;
  };
  const recipients = (report.recipients || [])
    .filter(filterMatch)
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
              recipient.reply_snippet
                ? ` — ${String(recipient.reply_snippet).slice(0, 200)}`
                : ""
            }`
          : recipient.sequence_stop_reason || "";
      // A deduplicated row was never sent: show who pitched it and when.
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
        <td class="muted small">${esc(
          recipient.error || recipient.sequence_stop_reason || "—"
        )}</td>
        <td class="muted small">${esc(fmtDate(recipient.updated_at))}</td>
      </tr>`;
    })
    .join("");

  const events = (report.events || [])
    .map(
      (event) => `<div class="event-row"><time>${esc(fmtDate(event.created_at))}</time>
        <span>${esc(event.message || event.status || "")}</span>
        <span class="muted small">${esc(event.email || "")}</span></div>`
    )
    .join("");

  $("report-body").innerHTML = `
    <div class="report-summary">
      ${reportTile("Total", counts.total ?? 0)}
      ${reportTile("Sent", counts.sent ?? 0)}
      ${reportTile(
        "Replied",
        `${counts.replied ?? 0} (${
          Number(counts.fully_sent || 0) > 0
            ? ((Number(counts.replied || 0) / Number(counts.fully_sent)) * 100).toFixed(1)
            : "0.0"
        }%)`
      )}
      ${reportTile("Pending follow-up", counts.pending_followup ?? counts.awaiting_followup ?? 0)}
      ${reportTile("Queued", (counts.queued ?? 0) + (counts.scheduled ?? 0))}
      ${reportTile("Bounced", counts.bounced ?? 0)}
      ${reportTile("Deduplicated", counts.deduped ?? 0)}
      ${reportTile("Inboxed", counts.inboxed ?? 0)}
      ${reportTile("Spam alerts", counts.spam_alert ?? 0)}
      ${reportTile("Failed", counts.failed ?? 0)}
      ${counts.stale ? reportTile("Awaiting confirmation", counts.stale) : ""}
      ${reportTile("Bounce rate", `${delivery.bounce_rate ?? 0}%`)}
    </div>
    <div class="report-section">
      <h4>Recipients</h4>
      <div class="report-filters" role="group" aria-label="Filter recipients">
        ${[
          ["all", "All"],
          ["replied", "Replied"],
          ["bounced", "Bounced"],
          ["deduped", "Deduplicated"],
          ["awaiting", "Awaiting follow-up"],
        ]
          .map(
            ([key, label]) =>
              `<button type="button" class="filter-chip${
                filter === key ? " active" : ""
              }" data-report-filter="${key}" aria-pressed="${filter === key}">${label}</button>`
          )
          .join("")}
      </div>
      <div class="table-scroll">
        <table class="recipient-table">
          <thead><tr><th>Email</th><th>Lead</th><th>Status</th><th>Step</th><th>Next follow-up</th><th>Set status</th><th>Last error</th><th>Updated</th></tr></thead>
          <tbody>${recipients || `<tr><td colspan="8" class="muted">No recipients yet. Sync the sheet.</td></tr>`}</tbody>
        </table>
      </div>
    </div>
    <div class="report-section">
      <h4>Recent events</h4>
      <div class="event-list">${events || `<p class="muted small">No events yet.</p>`}</div>
    </div>`;

  const toggle = $("report-toggle-button");
  if (campaign.status === "running") {
    toggle.textContent = "Pause";
    toggle.dataset.mode = "pause";
  } else if (campaign.status === "completed") {
    toggle.textContent = "Requeue";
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
  showReportTab("report");
}

$("report-body").addEventListener("click", (event) => {
  const button = event.target.closest("[data-report-filter]");
  if (!button || !state.report) return;
  state.reportFilter = button.dataset.reportFilter;
  renderReport(state.report);
});

async function openReport(campaignId) {
  state.reportFilter = "all";
  openModal("report-modal");
  $("report-body").innerHTML = `<p class="muted">Loading report…</p>`;
  try {
    const report = await api(`/api/campaigns/${encodeURIComponent(campaignId)}?limit=300`);
    state.report = report;
    renderReport(report);
  } catch (error) {
    $("report-body").innerHTML = `<div class="notice error">${esc(error.message)}</div>`;
  }
}

$("report-sync-button").addEventListener("click", async (event) => {
  const report = state.report;
  if (!report) return;
  const campaign = report.campaign;
  await withBusy(event.currentTarget, "Syncing…", async () => {
    try {
      const result = await api(`/api/campaigns/${encodeURIComponent(campaign.id)}/sync`, {
        method: "POST",
      });
      notify(`Synced ${Number(result.added || 0)} new leads.`);
      await loadOverview();
      await openReport(campaign.id);
    } catch (error) {
      notify(error.message, "error");
    }
  });
});

$("report-toggle-button").addEventListener("click", async (event) => {
  const report = state.report;
  if (!report) return;
  const campaign = report.campaign;
  const mode = event.currentTarget.dataset.mode;
  await withBusy(event.currentTarget, "Working…", async () => {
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
        notify("Campaign requeued.");
      }
      await loadOverview();
      await openReport(campaign.id);
    } catch (error) {
      notify(error.message, "error");
    }
  });
});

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
      await loadOverview();
      await openReport(report.campaign.id);
      showReportTab("settings");
    } catch (error) {
      setFormError("settings-form-error", error.message);
    }
  });
});

$("report-body").addEventListener("change", async (event) => {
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
    await loadOverview();
    await openReport(campaignId);
  } catch (error) {
    notify(error.message, "error");
  }
});

/* ------------------------------------------------------------------ */
/* DNS + sender tests                                                  */
/* ------------------------------------------------------------------ */

function dnsCheckRow(label, check) {
  if (!check) return "";
  const status = check.status || "unknown";
  return `<div class="dns-row ${esc(status)}">
    <div class="dns-head"><strong>${esc(label)}</strong>${statusChip(status)}</div>
    <span class="muted small">${esc(check.detail || "")}</span>
    ${check.record ? `<code>${esc(check.record)}</code>` : ""}
  </div>`;
}

function renderDns(data) {
  const setup = data.setup || {};
  const setupRows = Object.entries(setup)
    .map(
      ([key, record]) => `<div class="dns-row">
        <div class="dns-head"><strong>${esc(key.toUpperCase())} record to publish</strong><span class="muted small">${esc(
          record.type || "TXT"
        )}</span></div>
        <code>${esc(record.host || "")}</code>
        <code>${esc(record.value || "")}</code>
        <span class="muted small">${esc(record.note || "")}</span>
      </div>`
    )
    .join("");
  const tips = (data.tips || []).map((tip) => `<li>${esc(tip)}</li>`).join("");

  $("dns-subtitle").textContent = `${data.domain || "Domain"} · ${
    data.authenticated ? "authenticated" : "needs attention"
  }`;
  $("dns-body").innerHTML = `
    <div class="dns-grid">
      ${dnsCheckRow("SPF", data.spf)}
      ${dnsCheckRow("DKIM", data.dkim)}
      ${dnsCheckRow("DMARC", data.dmarc)}
    </div>
    <div class="report-section"><h4>Recommended records</h4><div class="dns-grid">${setupRows}</div></div>
    <div class="report-section"><h4>Notes</h4><ul class="dns-tips">${tips}</ul></div>`;
}

async function openDns(senderId, initialData = null) {
  state.dnsSenderId = senderId;
  openModal("dns-modal");
  if (initialData) {
    renderDns(initialData);
    return;
  }
  $("dns-body").innerHTML = `<p class="muted">Checking DNS…</p>`;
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
  $("test-modal-title").textContent = `Test ${sender.email}`;
  $("test-subtitle").textContent = `${sender.host}:${sender.port} · leave the recipient blank to test only the login.`;
  $("test-recipient").value = "";
  $("test-result").classList.add("hidden");
  openModal("test-modal");
}

$("test-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const resultBox = $("test-result");
  const recipient = $("test-recipient").value.trim();
  await withBusy($("run-test-button"), "Testing…", async () => {
    try {
      const result = await api(`/api/senders/${encodeURIComponent(state.testSenderId)}/test`, {
        method: "POST",
        body: JSON.stringify({ recipient }),
      });
      resultBox.textContent = result.message || (result.ok ? "Test passed." : "Test failed.");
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
      notify(`Queue processed ${Number(result.processed || 0)} message(s).`);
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
        enabled ? "Wake-up catch-up enabled." : "Wake-up catch-up disabled."
      );
    } catch (error) {
      catchupToggle.checked = !enabled;
      notify(error.message, "error");
    } finally {
      catchupToggle.disabled = false;
    }
  });
}

const forceCatchupButton = $("force-catchup-button");
if (forceCatchupButton) {
  forceCatchupButton.addEventListener("click", async (event) => {
    await withBusy(event.currentTarget, "Waking…", async () => {
      const result = await api("/api/queue/wake", { method: "POST" });
      renderCatchupStatus(result);
      notify(
        !result.serverless_catchup_enabled
          ? "Wake-up catch-up is disabled in Settings."
          : result.dispatch
            ? "Catch-up ran. Overdue emails were processed."
            : "A catch-up already ran in the last minute."
      );
      await refreshAll();
    });
  });
}

async function initAuth() {
  try {
    const me = await api("/api/auth/me");
    if (!me.auth_enabled) {
      $("account-block").classList.add("hidden");
      $("logout-button").classList.add("hidden");
      return;
    }
    if (!me.authenticated) {
      window.location.assign("/login?next=/campaigns");
      return;
    }
    const email = me.email || "";
    $("account-email").textContent = email;
    $("account-avatar").textContent = (email.charAt(0) || "A").toUpperCase();
  } catch (error) {
    window.location.assign("/login?next=/campaigns");
  }
}

fillHourSelects();
renderMapping();
initAuth().finally(async () => {
  await refreshAll();
  await Promise.allSettled([
    loadContactsPage(0, { refreshTotal: true }),
    loadPreflight(),
  ]);
  // Opening the console is the wake signal for a sleeping serverless app.
  await loadCatchupSettings();
  await wakeServer();
});

/* ------------------------------------------------------------------ */
/* Page swap (6 top-level pages)                                      */
/* ------------------------------------------------------------------ */

document.querySelectorAll("[data-page]").forEach((button) => {
  button.addEventListener("click", () => {
    const page = button.dataset.page;
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("hidden", panel.id !== `page-${page}`);
    });
    document.querySelectorAll("[data-page]").forEach((item) => {
      const active = item === button;
      item.classList.toggle("active", active);
      item.setAttribute("aria-selected", String(active));
    });
    if (page === "contacts" && state.contactsTotal === null) {
      loadContactsPage(0, { refreshTotal: true }).catch((error) =>
        notify(error.message || "Could not load contacts.", "error")
      );
    }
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
        notify("From email is required.", "error");
        return;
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
        box.textContent = "Save the sender first, then test DNS.";
        box.className = "notice error";
        box.classList.remove("hidden");
      }
      return;
    }
    if (box) {
      box.textContent = "Checking DNS…";
      box.className = "notice info";
      box.classList.remove("hidden");
    }
    try {
      const data = await api(`/api/senders/${encodeURIComponent(sender.id)}/deliverability`);
      const auth = data.authenticated ? "PASS" : "FAIL";
      if (box) {
        box.textContent = `DNS ${auth} — ${data.domain || ""}`;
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
        box.textContent = "Save the sender first, then test IMAP.";
        box.className = "notice error";
        box.classList.remove("hidden");
      }
      return;
    }
    if (box) {
      box.textContent = "Testing IMAP…";
      box.className = "notice info";
      box.classList.remove("hidden");
    }
    try {
      const data = await api(`/api/senders/${encodeURIComponent(sender.id)}/imap-test`, {
        method: "POST",
      });
      if (!box) return;
      if (data.ok) {
        box.textContent = `IMAP OK — ${Number(data.message_count || 0)} messages in inbox`;
        box.className = "notice info";
      } else {
        const hint =
          sender.provider === "zoho" && data.error_kind === "auth"
            ? ` ${ZOHO_IMAP_HINT}`
            : "";
        box.textContent = `${data.error || "IMAP test failed."}${hint}`;
        box.className = "notice error";
      }
    } catch (error) {
      if (box) {
        box.textContent = resolveErrorText(error);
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
