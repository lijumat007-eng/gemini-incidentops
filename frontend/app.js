const { useState, useEffect, useRef, useMemo } = React;

/* =====================================================================
   Helpers
   ===================================================================== */

// Privileged API calls (approve/reject, project admin, learning-card publish) send the operator key when the
// backend has OPERATOR_API_KEY set. In local mode the key is not required and nothing is prompted.
// Today's date (YYYY-MM-DD) in the browser's time zone: the default business date of a new incident.
function localToday() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

// After speech stops, how long the mic keeps sending silence so Gemini's voice detection can end the turn.
const SILENCE_TAIL_MS = 2000;

function readStore(key, fallback = "") {
  try { return window.localStorage.getItem(key) || fallback; } catch { return fallback; }
}
function writeStore(key, value) {
  try { window.localStorage.setItem(key, value); } catch { /* storage unavailable */ }
}

async function operatorFetch(url, options = {}, retried = false) {
  const headers = { ...(options.headers || {}) };
  const key = readStore("incidentops_operator_key");
  if (key) headers["X-Operator-Key"] = key;
  const res = await fetch(url, { ...options, headers });
  if (res.status === 401 && !retried) {
    const entered = window.prompt("This action needs the operator key (OPERATOR_API_KEY):", "");
    if (entered) {
      writeStore("incidentops_operator_key", entered.trim());
      return operatorFetch(url, options, true);
    }
  }
  return res;
}

async function errorText(res) {
  try { return (await res.json()).detail || res.statusText; } catch { return res.statusText; }
}

function postJson(url, body, privileged = false) {
  const opts = { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) };
  return privileged ? operatorFetch(url, opts) : fetch(url, opts);
}

function timeAgo(iso) {
  if (!iso) return "";
  const secs = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (secs < 60) return "just now";
  if (secs < 3600) return `${Math.floor(secs / 60)}m ago`;
  if (secs < 86400) return `${Math.floor(secs / 3600)}h ago`;
  return `${Math.floor(secs / 86400)}d ago`;
}

function clockTime(iso) {
  if (!iso) return "";
  return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function humanize(s) {
  return (s || "").replaceAll("_", " ").replace(/^\w/, (c) => c.toUpperCase());
}

/* Status vocabulary shown to people (one word or short phrase, one colour). */
const STATUS = {
  IN_PROGRESS: { label: "Analyzing", tone: "working" },
  TRIAGING: { label: "Analyzing", tone: "working" },
  ANALYZING: { label: "Analyzing", tone: "working" },
  VOICE_BRIDGE_ACTIVE: { label: "In discussion", tone: "active" },
  AWAITING_EMAIL_APPROVAL: { label: "Waiting for approval", tone: "approval" },
  EXECUTING: { label: "Applying fix", tone: "working" },
  VERIFIED_RESOLVED: { label: "Resolved", tone: "done" },
  ESCALATED: { label: "Needs a person", tone: "alert" },
  FAILED: { label: "Failed", tone: "alert" },
  REASSIGNED: { label: "Reassigned", tone: "done" },
  CLOSED_EXTERNALLY: { label: "Closed in ServiceNow", tone: "done" },
};
// A proposal blocked by its pre-check (e.g. force success on a run that didn't complete) needs a person.
const isBlocked = (inc) => inc.status === "AWAITING_EMAIL_APPROVAL" && inc.email_approval?.status === "BLOCKED";
const statusOf = (inc) =>
  isBlocked(inc)
    ? { label: "Blocked: pre-check failed", tone: "alert" }
    : STATUS[inc.status] || { label: humanize(inc.status), tone: "working" };

function StatusText({ inc }) {
  const s = statusOf(inc);
  return <span className={`status s-${s.tone}`}>{s.label}</span>;
}

function Sev({ value }) {
  return <span className={`sev ${value === "P1" ? "p1" : ""}`}>{value}</span>;
}

// Lower = needs attention sooner.
const ATTENTION_ORDER = {
  AWAITING_EMAIL_APPROVAL: 0, FAILED: 1, ESCALATED: 1, VOICE_BRIDGE_ACTIVE: 2,
  EXECUTING: 3, ANALYZING: 3, TRIAGING: 3, IN_PROGRESS: 3, VERIFIED_RESOLVED: 9, REASSIGNED: 9, CLOSED_EXTERNALLY: 9,
};

/* Five-step progress shown on the incident page. */
const STEPS = ["Reported", "Diagnosed", "Discussion", "Approval", "Resolved"];
function progressState(inc) {
  const stage = inc.current_stage || "";
  let current = 1;
  if (stage.startsWith("03")) current = 1;
  if (stage.startsWith("04")) current = 2;
  if (stage.startsWith("05")) current = 3;
  if (stage.startsWith("06")) current = 4;
  const resolved = inc.status === "VERIFIED_RESOLVED";
  const alert = inc.status === "FAILED" || inc.status === "ESCALATED";
  const discussionSkipped = !inc.voice_required && current >= 3;
  return STEPS.map((label, i) => {
    let cls = i < current ? "done" : i === current ? "current" : "";
    if (resolved) cls = "done";
    if (i === 2 && discussionSkipped) cls = "skipped";
    if (alert && i === current) cls = "alert";
    return { label: i === 2 && discussionSkipped ? "Discussion (skipped)" : label, cls };
  });
}

/* Audit events → plain-language activity lines. */
function describeEvent(ev) {
  const d = ev.details || {};
  switch (ev.action) {
    case "incident_intake": return `Ticket ${d.servicenow?.number || ""} opened for ${d.project_id || "project"}`;
    case "classified": return `Classified as ${humanize(d.incident_family)} (${Math.round((d.confidence || 0) * 100)}% sure)`;
    case "escalated_to_human": return `Sent to a person — ${d.in_scope === false ? "outside known scope" : "low confidence"}`;
    case "initial_rca": return `First diagnosis ready from ${d.evidence_count} pieces of evidence`;
    case "rag_datastore_queried": return `Grounded on Data Store (${d.datastore_id}): ${d.hits || 0} business-rule match${d.hits === 1 ? "" : "es"}`;
    case "initial_rca_auto_clear": return `Diagnosis clear from ${d.evidence_count} pieces of evidence — discussion skipped`;
    case "voice_bridge_opened": return "War Room opened";
    case "war_room_requested": return "War Room reopened";
    case "voice_turn": return `${ev.actor === "sre" ? "You" : humanize(ev.actor)}: “${(d.text || "").slice(0, 90)}${(d.text || "").length > 90 ? "…" : ""}”`;
    case "audit_table_checked": return `Checked ${d.table} — ${d.rows} row${d.rows === 1 ? "" : "s"} found`;
    case "rca_email_sent": return `${d.remedy && d.remedy !== "code_fix_pr" ? humanize(d.remedy.replaceAll("_", " ")) : "Fix"} proposal sent to ${d.recipient}`;
    case "remedy_recommended": return `Suggested remedy: ${humanize(d.remedy.replaceAll("_", " "))}${d.with_audit_data ? " (checked against audit data)" : ""}`;
    case "direct_to_approval": return `Sent straight to approval (${humanize(d.remedy.replaceAll("_", " "))}); War Room skipped`;
    case "proposal_blocked": return `${humanize((d.remedy || "").replaceAll("_", " "))} blocked by pre-check, not sent for approval`;
    case "data_queried": return `Queried ${d.database}: ${d.rows} row${d.rows === 1 ? "" : "s"}`;
    case "data_query_refused": return `Data query refused by the guardrail`;
    case "remedy_changed": return `${ev.actor === "sre" ? "You" : ev.actor} changed the remedy to ${humanize((d.to || "").replaceAll("_", " "))}${d.reason ? `: ${d.reason}` : ""}`;
    case "pr_approved": return `Approved by ${ev.actor}${d.channel === "email_link" ? " (email link)" : ""}`;
    case "email_pr_rejected": return `Proposal rejected: ${d.reason}`;
    case "resolved_and_card_drafted": return "Resolved and learning drafted";
    case "stage_failed": return `Failed: ${d.error}`;
    case "reassignment_suggested": return `Suggested moving it to ${d.to_project || d.to_group}: ${(d.reason || "").slice(0, 80)}`;
    case "reassignment_rejected": return "Suggested reassignment rejected";
    case "reassigned": return `Reassigned to ${[d.to_project, d.to_group].filter(Boolean).join(" / ")} by ${ev.actor}`;
    case "ticket_closed_in_servicenow": return `Ticket ${(d.state || "closed").toLowerCase()} in ServiceNow by ${ev.actor.replace("servicenow:", "")}`;
    case "ticket_reassigned_in_servicenow": return `Ticket moved to ${d.to_group} in ServiceNow`;
    case "imported_from_servicenow": return `Synced ${d.ticket || "ticket"} (${d.state || "resolved"} in ServiceNow)`;
    default: return humanize(ev.action);
  }
}

/* =====================================================================
   Small building blocks
   ===================================================================== */

function Modal({ title, onClose, children, footer, wide }) {
  useEffect(() => {
    const onKey = (e) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  return (
    <div className="backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className={`modal ${wide ? "modal-wide" : ""}`} role="dialog" aria-modal="true" aria-label={title}>
        <div className="modal-head">
          <h2>{title}</h2>
          <button className="btn btn-ghost btn-icon" onClick={onClose} aria-label="Close">✕</button>
        </div>
        <div className="modal-body">{children}</div>
        {footer && <div className="modal-foot">{footer}</div>}
      </div>
    </div>
  );
}

function Menu({ button, children }) {
  const [open, setOpen] = useState(false);
  const ref = useRef(null);
  useEffect(() => {
    if (!open) return;
    const close = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false); };
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, [open]);
  return (
    <div className="menu-wrap" ref={ref}>
      {button(() => setOpen(!open))}
      {open && <div className="menu" onClick={(e) => e.target.closest("button") && setOpen(false)}>{children}</div>}
    </div>
  );
}

function GearIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
      <circle cx="12" cy="12" r="3" />
      <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c0 .69.4 1.31 1.02 1.58.3.13.63.2.98.2H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
    </svg>
  );
}

/* =====================================================================
   New incident form
   ===================================================================== */

function NewIncidentModal({ projects, activeProjectId, onClose, onCreated }) {
  const firstProject = activeProjectId !== "ALL" ? activeProjectId : (projects[0]?.project_id || "settlement-batch");
  const defaultsFor = (pid) => {
    const p = projects.find((x) => x.project_id === pid);
    return {
      service_name: p?.service_catalog?.[0] || "settlement-batch-service",
      job_id: pid === "analytics-snowflake" ? "AIRFLOW_DW_DAILY" : "AUTOSYS_EOD_SETTLEMENT",
    };
  };
  const [form, setForm] = useState({
    project_id: firstProject,
    title: "",
    description: "",
    skip_voice: false,
    severity: "P1",
    business_date: localToday(),
    ...defaultsFor(firstProject),
  });
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const set = (patch) => setForm((f) => ({ ...f, ...patch }));

  const submit = async (e) => {
    e.preventDefault();
    if (submitting) return;
    setError("");
    setSubmitting(true);
    try {
      const res = await postJson("/api/incidents/custom", form);
      if (!res.ok) {
        const detail = await errorText(res);
        setError(
          res.status === 403
            ? "This text looks like an instruction to the AI (for example “ignore previous instructions”), so it was blocked. Please describe the failure itself."
            : detail
        );
        return;
      }
      const inc = await res.json();
      await onCreated(inc.id);
    } catch (err) {
      setError(String(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      title="New incident"
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn btn-ghost" onClick={onClose}>Cancel</button>
          <button type="submit" form="new-incident" className="btn btn-primary" disabled={submitting}>
            {submitting ? "Creating…" : "Create incident"}
          </button>
        </>
      }
    >
      {error && <div className="error-box">{error}</div>}
      <form id="new-incident" onSubmit={submit}>
        <div className="field">
          <label htmlFor="ni-project">Project</label>
          <select id="ni-project" value={form.project_id} onChange={(e) => set({ project_id: e.target.value, ...defaultsFor(e.target.value) })}>
            {projects.map((p) => <option key={p.project_id} value={p.project_id}>{p.display_name || p.project_id}</option>)}
          </select>
        </div>
        <div className="field">
          <label htmlFor="ni-title">What happened?</label>
          <input id="ni-title" placeholder="e.g. EOD settlement job failed with exit code 127" value={form.title} onChange={(e) => set({ title: e.target.value })} required autoFocus />
        </div>
        <div className="field">
          <label htmlFor="ni-desc">Details or log lines</label>
          <textarea id="ni-desc" rows="4" placeholder="Paste the error or describe the symptom…" value={form.description} onChange={(e) => set({ description: e.target.value })} required />
        </div>
        <label className="check" style={{ marginBottom: 12 }}>
          <input type="checkbox" checked={form.skip_voice} onChange={(e) => set({ skip_voice: e.target.checked })} />
          <span>Send the fix straight for approval (skip the discussion)</span>
        </label>
        <details className="more">
          <summary>More options</summary>
          <div className="form-grid">
            <div className="field">
              <label htmlFor="ni-sev">Severity</label>
              <select id="ni-sev" value={form.severity} onChange={(e) => set({ severity: e.target.value })}>
                <option value="P1">P1 — critical</option>
                <option value="P2">P2 — high</option>
                <option value="P3">P3 — normal</option>
              </select>
            </div>
            <div className="field">
              <label htmlFor="ni-date">Business date</label>
              <input id="ni-date" type="date" value={form.business_date} onChange={(e) => set({ business_date: e.target.value })} required />
            </div>
            <div className="field">
              <label htmlFor="ni-job">Job ID</label>
              <input id="ni-job" value={form.job_id} onChange={(e) => set({ job_id: e.target.value })} required />
            </div>
            <div className="field">
              <label htmlFor="ni-svc">Service</label>
              <input id="ni-svc" value={form.service_name} onChange={(e) => set({ service_name: e.target.value })} required />
            </div>
          </div>
        </details>
      </form>
    </Modal>
  );
}

/* =====================================================================
   Dashboard
   ===================================================================== */

function formatMinutes(m) {
  if (m == null) return "—";
  if (m < 1) return "under 1 min";
  if (m < 60) return `${Math.round(m)} min`;
  const h = Math.floor(m / 60), r = Math.round(m % 60);
  return r ? `${h} h ${r} min` : `${h} h`;
}

/* Median time to resolution: what IncidentOps resolved vs. what people resolved in ServiceNow without it. */
function ResolutionTime({ activeProjectId, resolvedCount }) {
  const [m, setM] = useState(null);
  useEffect(() => {
    const q = activeProjectId && activeProjectId !== "ALL" ? `?project_id=${encodeURIComponent(activeProjectId)}` : "";
    fetch(`/api/metrics/resolution${q}`).then((r) => (r.ok ? r.json() : null)).then(setM).catch(() => setM(null));
  }, [activeProjectId, resolvedCount]);
  if (!m || !m.incidentops.count) return null;
  const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
  return (
    <div className="resolution" aria-label="Median time to resolution">
      <div className="res-item">
        <div className="res-label">With IncidentOps</div>
        <div className="res-value">{formatMinutes(m.incidentops.median_minutes)}</div>
        <div className="res-sub">median of {plural(m.incidentops.count, "incident")}</div>
      </div>
      {m.manual.count > 0 && (
        <div className="res-item">
          <div className="res-label">Resolved manually in ServiceNow</div>
          <div className="res-value">{formatMinutes(m.manual.median_minutes)}</div>
          <div className="res-sub">median of {plural(m.manual.count, "ticket")}</div>
        </div>
      )}
      {m.speedup && m.speedup > 1 && (
        <div className="res-item">
          <div className="res-label">Faster</div>
          <div className="res-value">{m.speedup}×</div>
          <div className="res-sub">median time to resolution</div>
        </div>
      )}
    </div>
  );
}

function Dashboard({ incidents, activeProjectId, projects, onOpen, onNew, onDemo, servicenowStatus, servicenowError }) {
  const [view, setView] = useState("open");      // open | resolved | all
  const [focus, setFocus] = useState(null);      // approval | discussion | person | null

  const counts = {
    approval: incidents.filter((i) => i.status === "AWAITING_EMAIL_APPROVAL" && !isBlocked(i)).length,
    discussion: incidents.filter((i) => i.status === "VOICE_BRIDGE_ACTIVE").length,
    person: incidents.filter((i) => i.status === "ESCALATED" || i.status === "FAILED" || isBlocked(i)).length,
  };
  const focusMatch = {
    approval: (i) => i.status === "AWAITING_EMAIL_APPROVAL" && !isBlocked(i),
    discussion: (i) => i.status === "VOICE_BRIDGE_ACTIVE",
    person: (i) => i.status === "ESCALATED" || i.status === "FAILED" || isBlocked(i),
  };

  const isDone = (status) => status === "VERIFIED_RESOLVED" || status === "CLOSED_EXTERNALLY" || status === "REASSIGNED";
  const rows = incidents
    .filter((i) => (view === "all" ? true : view === "resolved" ? isDone(i.status) : !isDone(i.status)))
    .filter((i) => (focus ? focusMatch[focus](i) : true))
    .sort((a, b) =>
      (ATTENTION_ORDER[a.status] ?? 5) - (ATTENTION_ORDER[b.status] ?? 5) ||
      (b.updated_at || "").localeCompare(a.updated_at || "")
    );

  const projectName = (pid) => projects.find((p) => p.project_id === pid)?.display_name || pid;
  const chips = [
    ["approval", "waiting for approval"],
    ["discussion", "in discussion"],
    ["person", "need a person"],
  ].filter(([k]) => counts[k] > 0);

  return (
    <div className="page">
      <div className="page-head">
        <h1>Incidents</h1>
        <div className="tabs" role="tablist">
          {[["open", "Open"], ["resolved", "Resolved"], ["all", "All"]].map(([k, label]) => (
            <button key={k} role="tab" aria-selected={view === k} className={view === k ? "on" : ""} onClick={() => setView(k)}>{label}</button>
          ))}
        </div>
      </div>

      {servicenowStatus && (
        <div
          className={`sn-banner ${servicenowStatus === "live" ? "live" : servicenowStatus === "mock_fallback" ? "mock" : ""}`}
          role="status"
          title={servicenowError || ""}
        >
          <span className={`pill ${servicenowStatus === "live" ? "ok" : servicenowStatus === "mock_fallback" ? "warn" : ""}`}>
            {servicenowStatus === "live" ? "ServiceNow: Live" : "ServiceNow: Mock"}
          </span>
          <span>
            {servicenowStatus === "live"
              ? "Connected to live ServiceNow PDI — new tickets sync automatically and resolutions write back."
              : servicenowStatus === "mock_fallback"
                ? "External ServiceNow PDI is offline — running in local mock mode so demos, War Room, and approvals work end-to-end."
                : "Running in local simulated ServiceNow mode for tickets and change requests."}
          </span>
        </div>
      )}

      <ResolutionTime activeProjectId={activeProjectId} resolvedCount={incidents.filter((i) => i.status === "VERIFIED_RESOLVED").length} />

      {chips.length > 0 ? (
        <div className="attention">
          {chips.map(([k, label]) => (
            <button key={k} className={focus === k ? "on" : ""} onClick={() => { setFocus(focus === k ? null : k); setView("open"); }}>
              <span className="count">{counts[k]}</span> {label}
            </button>
          ))}
        </div>
      ) : (
        <div className="attention-calm">Nothing needs your attention right now.</div>
      )}

      <div className="card">
        <table className="table">
          <thead>
            <tr>
              <th className="col-sev">Sev</th>
              <th>Incident</th>
              <th className="col-status">Status</th>
              <th className="hide-sm col-proj">Project</th>
              <th className="hide-sm col-upd">Updated</th>
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 && (
              <tr><td colSpan="5" className="empty">
                {incidents.length === 0
                  ? (
                    <div>
                      <div>No incidents{activeProjectId !== "ALL" ? " for this project" : ""} yet.</div>
                      <div className="btn-row" style={{ justifyContent: "center", marginTop: 12 }}>
                        {onDemo && <button className="btn btn-primary btn-sm" onClick={() => onDemo(false)}>Trigger Demo P1 (War Room)</button>}
                        <button className="btn btn-sm" onClick={onNew}>Report an incident</button>
                      </div>
                    </div>
                  )
                  : "No incidents match this view."}
              </td></tr>
            )}
            {rows.map((inc) => (
              <tr key={inc.id} onClick={() => onOpen(inc.id)} tabIndex={0} onKeyDown={(e) => e.key === "Enter" && onOpen(inc.id)}>
                <td><Sev value={inc.severity} /></td>
                <td>
                  <div className="inc-title">{inc.title}</div>
                  <div className="inc-sub">{inc.servicenow_number || inc.id}{inc.triage ? ` · ${humanize(inc.triage.incident_family)}` : ""}</div>
                </td>
                <td><StatusText inc={inc} /></td>
                <td className="hide-sm muted">{projectName(inc.project_id)}</td>
                <td className="hide-sm muted small">{timeAgo(inc.updated_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

/* =====================================================================
   Incident page
   ===================================================================== */

const REMEDY_LABELS = {
  code_fix_pr: "Code fix (PR)",
  force_success: "Force success",
  rerun_job: "Re-run job",
  db_config_fix: "Config fix (DB)",
  reverse_duplicate_load: "Reverse duplicate load",
  close_no_action: "Close, no change",
};
const APPROVE_LABELS = {
  // Defaults when a remedy has no approve_label in its config.
  git_pr_and_change: "Approve fix",
  actions: "Approve",
  close_no_action: "Confirm close",
};
const remedyLabel = (name) => REMEDY_LABELS[name] || humanize(name || "");

/* Lets a person switch the proposal to another remedy (e.g. "this was environmental: just force success"). */
function RemedySwitcher({ incident, onRefresh, onError, summary = "Not the right remedy? Choose another", open = false }) {
  const [options, setOptions] = useState([]);
  const [choice, setChoice] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const current = incident.action_proposal?.remedy;

  useEffect(() => {
    let alive = true;
    fetch(`/api/incidents/${incident.id}/remedies`).then((r) => r.json())
      .then((d) => { if (alive) setOptions((d.remedies || []).filter((r) => r.name !== current)); })
      .catch(() => {});
    return () => { alive = false; };
  }, [incident.id, current]);

  if (!options.length) return null;
  const submit = async () => {
    if (!choice) return;
    setBusy(true);
    try {
      const res = await postJson(`/api/incidents/${incident.id}/remedy`, { remedy: choice, reason }, true);
      if (!res.ok) onError(await errorText(res));
      setChoice(""); setReason("");
      await onRefresh();
    } finally { setBusy(false); }
  };
  return (
    <details className="more" style={{ marginTop: 14 }} open={open}>
      <summary>{summary}</summary>
      <div className="btn-row">
        <select aria-label="Remedy" style={{ width: "auto" }} value={choice} onChange={(e) => setChoice(e.target.value)}>
          <option value="">Choose a remedy…</option>
          {options.map((o) => <option key={o.name} value={o.name} title={o.description}>{remedyLabel(o.name)}</option>)}
        </select>
        <input aria-label="Why" style={{ width: 220 }} value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Why (e.g. environmental, job completed)" />
        <button className="btn" disabled={busy || !choice} onClick={submit}>Propose instead</button>
      </div>
      {choice && <p className="small muted" style={{ margin: "6px 0 0" }}>{options.find((o) => o.name === choice)?.description}</p>}
    </details>
  );
}

function NextAction({ incident, card, onOpenWarRoom, onRefresh, onPreviewEmail }) {
  const [approver, setApprover] = useState(readStore("incidentops_approver", "oncall-sre"));
  const [rejecting, setRejecting] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const proposal = incident.action_proposal;

  const run = async (fn) => {
    setBusy(true); setError("");
    try {
      const res = await fn();
      if (res && !res.ok) setError(await errorText(res));
      await onRefresh();
    } finally { setBusy(false); }
  };

  const approve = () => run(() => {
    writeStore("incidentops_approver", approver.trim());
    return postJson(`/api/incidents/${incident.id}/approve`, { approver: approver.trim() || "oncall-sre" }, true);
  });
  const reject = () => run(async () => {
    const res = await postJson(`/api/incidents/${incident.id}/reject-email`, { reason: reason.trim() || "Needs further investigation" }, true);
    if (res.ok) { setRejecting(false); setReason(""); }
    return res;
  });
  const publish = () => run(() => operatorFetch(`/api/learning-cards/${card.card_id}/publish`, { method: "POST" }));

  const lastBot = [...(incident.voice_turns || [])].reverse().find((t) => t.speaker === "bot");
  let tone = "working", body;

  switch (incident.status) {
    case "VOICE_BRIDGE_ACTIVE":
      tone = "active";
      body = (
        <>
          <h2>The assistant is waiting for you</h2>
          <p className="lead">Confirm the diagnosis, ask it to check something, or ask it to prepare the fix.</p>
          {lastBot && <p className="quote">{lastBot.text}</p>}
          {incident.recommended_remedy && (
            <p className="small muted">Suggested remedy: <strong>{remedyLabel(incident.recommended_remedy)}</strong>{incident.remedy_rationale ? ` · ${incident.remedy_rationale}` : ""}</p>
          )}
          <button className="btn btn-primary" onClick={onOpenWarRoom}>Open War Room</button>
          <RemedySwitcher incident={incident} onRefresh={onRefresh} onError={setError} summary="Already know the remedy? Propose it directly" />
        </>
      );
      break;

    case "AWAITING_EMAIL_APPROVAL":
      if (isBlocked(incident) && proposal) {
        tone = "alert";
        body = (
          <>
            <h2>{remedyLabel(proposal.remedy)} blocked by the pre-check</h2>
            <p className="lead">{proposal.title}. Nothing was sent for approval.</p>
            <div className="error-box">{proposal.sandbox_dry_run_summary}</div>
            {incident.recommended_remedy && incident.recommended_remedy !== proposal.remedy && (
              <p className="small muted">The diagnosis recommends <strong>{remedyLabel(incident.recommended_remedy)}</strong>{incident.remedy_rationale ? `: ${incident.remedy_rationale}` : ""}</p>
            )}
            <div className="btn-row">
              <button className="btn" disabled={busy} onClick={() => run(() => postJson(
                `/api/incidents/${incident.id}/reject-email`,
                { reason: "Pre-check failed; needs discussion" }, true,
              ))}>Back to War Room</button>
            </div>
            <RemedySwitcher incident={incident} onRefresh={onRefresh} onError={setError} summary="Choose another remedy" open />
          </>
        );
        break;
      }
      tone = "approval";
      body = proposal && (
        <>
          <h2>{proposal.executor === "close_no_action" ? "Close without change?" : `${remedyLabel(proposal.remedy)} ready for your approval`}</h2>
          <p className="lead">
            {proposal.title}{proposal.target_env && proposal.target_env !== "none" && <span className="muted"> on {proposal.target_env}</span>}{" "}
            {proposal.sandbox_dry_run_passed
              ? <span className="pill ok" title={proposal.sandbox_dry_run_summary}>{proposal.blocking_precheck ? "Pre-check passed ✓" : "Tested ✓"}</span>
              : <span className="pill warn" title={proposal.sandbox_dry_run_summary}>{proposal.blocking_precheck ? "Pre-check failed" : "Not tested"}</span>}
          </p>
          {incident.recommended_remedy && (
            <p className="small muted" style={{ margin: "-6px 0 12px" }}>
              {incident.recommended_remedy === proposal.remedy ? "Recommended" : `The diagnosis recommended ${remedyLabel(incident.recommended_remedy)}`}
              {incident.remedy_rationale ? `: ${incident.remedy_rationale}` : ""}
            </p>
          )}
          {!proposal.sandbox_dry_run_passed && proposal.blocking_precheck && (
            <div className="error-box">{proposal.sandbox_dry_run_summary}</div>
          )}
          <pre className="diff">{proposal.diff_summary}</pre>
          <dl className="kv" style={{ marginBottom: 16 }}>
            <dt>If it goes wrong</dt><dd>{proposal.rollback_plan}</dd>
            {proposal.pre_checks?.length > 0 && <><dt>Checked first</dt><dd>{proposal.pre_checks.join(" · ")}</dd></>}
          </dl>
          {!rejecting ? (
            <div className="btn-row">
              <input aria-label="Your name" style={{ width: 160 }} value={approver} onChange={(e) => setApprover(e.target.value)} placeholder="Your name" />
              <button className="btn btn-primary" disabled={busy} onClick={approve}>{proposal.approve_label || APPROVE_LABELS[proposal.executor] || "Approve"}</button>
              <button className="btn btn-danger" disabled={busy} onClick={() => setRejecting(true)}>Reject</button>
              <button className="btn btn-ghost" onClick={onPreviewEmail}>View email</button>
            </div>
          ) : (
            <div>
              <div className="field">
                <label htmlFor="reject-reason">Why reject? The incident goes back to discussion.</label>
                <input id="reject-reason" autoFocus value={reason} onChange={(e) => setReason(e.target.value)} placeholder="e.g. Check the upstream feed first" />
              </div>
              <div className="btn-row">
                <button className="btn btn-danger" disabled={busy} onClick={reject}>Reject proposal</button>
                <button className="btn btn-ghost" onClick={() => setRejecting(false)}>Cancel</button>
              </div>
            </div>
          )}
          {!rejecting && <RemedySwitcher incident={incident} onRefresh={onRefresh} onError={setError} />}
        </>
      );
      break;

    case "ESCALATED":
      tone = "alert";
      body = (
        <>
          <h2>This needs a person</h2>
          <p className="lead">
            The assistant wasn’t confident enough to diagnose this
            {incident.triage ? ` (${Math.round(incident.triage.confidence * 100)}% sure${incident.triage.is_in_scope ? "" : ", outside known scope"})` : ""}.
            Open the War Room to investigate together.
          </p>
          <button className="btn btn-primary" onClick={onOpenWarRoom}>Open War Room</button>
          <RemedySwitcher incident={incident} onRefresh={onRefresh} onError={setError} summary="Already know the remedy? Propose it directly" />
        </>
      );
      break;

    case "REASSIGNED":
      tone = "done";
      body = (
        <>
          <h2>Reassigned</h2>
          <p className="muted">
            {[incident.reassignment?.project_id, incident.reassignment?.assignment_group].filter(Boolean).join(" / ") || "Another team"}
            {incident.reassignment?.reason ? ` — ${incident.reassignment.reason}` : ""}
            {incident.reassignment?.decided_by ? ` (by ${incident.reassignment.decided_by})` : ""}
          </p>
          {incident.reassigned_to && <a className="btn" href={`#incident/${incident.reassigned_to}`}>Open the new incident →</a>}
        </>
      );
      break;

    case "CLOSED_EXTERNALLY":
      tone = "done";
      body = (
        <>
          <h2>Closed in ServiceNow</h2>
          <p className="muted">Someone resolved, closed or cancelled the ticket in ServiceNow, so IncidentOps stopped working on it.</p>
        </>
      );
      break;

    case "FAILED":
      tone = "alert";
      body = (
        <>
          <h2>Something went wrong</h2>
          <div className="error-box">{incident.last_error || "The workflow stopped unexpectedly."}</div>
          <button className="btn" onClick={onOpenWarRoom}>Open War Room</button>
        </>
      );
      break;

    case "VERIFIED_RESOLVED":
      tone = "done";
      body = (
        <>
          <h2>Resolved{incident.execution?.remedy && incident.execution.remedy !== "code_fix_pr" ? ` · ${remedyLabel(incident.execution.remedy)}` : ""}</h2>
          <dl className="kv" style={{ marginBottom: 14 }}>
            {incident.execution?.action_summary && <><dt>What was done</dt><dd>{incident.execution.action_summary}</dd></>}
            {incident.execution?.pr_number && <><dt>Pull request</dt><dd>{incident.execution.pr_url?.startsWith("http") ? <a href={incident.execution.pr_url} target="_blank" rel="noreferrer">{incident.execution.pr_number}</a> : <>{incident.execution.pr_number} <span className="muted small">(simulated)</span></>}</dd></>}
            {incident.execution?.servicenow_change_number && <><dt>Change</dt><dd>{incident.execution.servicenow_change_number}</dd></>}
            {incident.email_approval?.approved_by && <><dt>Approved by</dt><dd>{incident.email_approval.approved_by}</dd></>}
            <dt>Check</dt><dd>{incident.execution?.post_check_summary}</dd>
          </dl>
          {card && (card.status === "DRAFT" ? (
            <div className="btn-row">
              <button className="btn btn-primary" disabled={busy} onClick={publish}>Save as learning</button>
              <span className="muted small">So the assistant recognises this next time.</span>
            </div>
          ) : <span className="pill ok">Saved as learning</span>)}
        </>
      );
      break;

    case "EXECUTING":
      body = (<><h2>Applying the approved remedy…</h2><p className="lead">{proposal ? proposal.title : "Working on it."}</p></>);
      break;

    default:
      body = (
        <>
          <h2>Analyzing…</h2>
          <p className="lead">Gathering evidence and preparing a first diagnosis.</p>
          <button className="btn" onClick={onOpenWarRoom}>Join the War Room now</button>
          <p className="small muted" style={{ marginTop: 8 }}>The assistant will announce the diagnosis to the room as soon as it’s ready.</p>
        </>
      );
  }

  return (
    <div className={`card card-pad next tone-${tone}`}>
      {error && <div className="error-box">{error}</div>}
      {body}
    </div>
  );
}

function Diagnosis({ incident }) {
  const [showAll, setShowAll] = useState(false);
  const [top, ...others] = incident.hypotheses || [];
  if (!top) return null;
  const evidence = incident.evidence || [];
  const pct = Math.round(top.confidence * 100);
  return (
    <div className="card card-pad">
      <div className="card-title">Diagnosis</div>
      <div style={{ fontWeight: 600 }}>{top.title}</div>
      <div className="confidence">
        <div className="track"><div className="fill" style={{ width: `${pct}%` }} /></div>
        {pct}% confident{top.is_confirmed ? " · confirmed by data" : ""}
      </div>
      <p style={{ margin: "0 0 12px", color: "var(--text-2)" }}>{top.summary}</p>
      {top.unresolved_questions?.length > 0 && (
        <p className="small muted" style={{ margin: "0 0 12px" }}>Open question: {top.unresolved_questions[0]}</p>
      )}
      {!showAll ? (
        <button className="link-btn" onClick={() => setShowAll(true)}>
          Show evidence ({evidence.length}){others.length ? ` and ${others.length} other possible cause${others.length > 1 ? "s" : ""}` : ""}
        </button>
      ) : (
        <>
          {others.length > 0 && (
            <div style={{ marginBottom: 12 }}>
              <div className="small muted" style={{ marginBottom: 4 }}>Other possible causes</div>
              {others.map((h) => (
                <div key={h.id} className="small">{h.title} — {Math.round(h.confidence * 100)}%</div>
              ))}
            </div>
          )}
          <ul className="evidence">
            {evidence.map((e) => (
              <li key={e.source_id}>
                <div>{e.title}</div>
                <div className="src">{humanize(e.source_type)} · {e.source_id}{e.citation_url && e.citation_url.startsWith("gs://") ? ` · ${e.citation_url}` : ""}</div>
                <div className="small" style={{ color: "var(--text-2)", whiteSpace: "pre-wrap", marginTop: 2 }}>{e.snippet}</div>
              </li>
            ))}
          </ul>
          <button className="link-btn" style={{ marginTop: 8 }} onClick={() => setShowAll(false)}>Hide details</button>
        </>
      )}
    </div>
  );
}

function Activity({ incident }) {
  const [events, setEvents] = useState([]);
  useEffect(() => {
    let alive = true;
    fetch(`/api/incidents/${incident.id}/audit`).then((r) => r.json()).then((d) => alive && setEvents(d)).catch(() => {});
    return () => { alive = false; };
  }, [incident.id, incident.updated_at]);
  if (!events.length) return null;
  return (
    <div className="card card-pad">
      <div className="card-title">Activity</div>
      <ol className="timeline">
        {[...events].reverse().map((ev) => (
          <li key={ev.event_id}><time dateTime={ev.timestamp}>{clockTime(ev.timestamp)}</time><span>{describeEvent(ev)}</span></li>
        ))}
      </ol>
    </div>
  );
}

function SuggestedReassignment({ incident, projects, onRefresh }) {
  const r = incident.reassignment;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const target = projects.find((p) => p.project_id === r.project_id)?.display_name || r.project_id;
  const decide = async (approve) => {
    setBusy(true); setError("");
    const approver = readStore("incidentops_approver", "") || readStore("incidentops_name", "") || "operator";
    const res = await postJson(`/api/incidents/${incident.id}/reassignment/decision`, { approve, approver }, true);
    if (!res.ok) setError(await errorText(res));
    setBusy(false);
    await onRefresh();
  };
  return (
    <div className="card card-pad next tone-approval">
      <h2>Move this incident to {[target, r.assignment_group].filter(Boolean).join(" / ")}?</h2>
      <p className="muted">
        Suggested by {humanize(r.suggested_by)}{r.confidence ? ` (${Math.round(r.confidence * 100)}% sure)` : ""}: {r.reason || "no reason given"}
      </p>
      {error && <div className="error-box">{error}</div>}
      <div className="btn-row">
        <button className="btn btn-primary" disabled={busy} onClick={() => decide(true)}>Approve reassignment</button>
        <button className="btn" disabled={busy} onClick={() => decide(false)}>Reject</button>
      </div>
    </div>
  );
}

function ReassignForm({ incident, projects, onClose, onDone }) {
  const [projectId, setProjectId] = useState("");
  const [group, setGroup] = useState("");
  const [reason, setReason] = useState("");
  const [approver, setApprover] = useState(readStore("incidentops_approver", "") || readStore("incidentops_name", ""));
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const submit = async () => {
    setBusy(true); setError("");
    writeStore("incidentops_approver", approver.trim());
    const res = await postJson(`/api/incidents/${incident.id}/reassign`,
      { project_id: projectId || null, assignment_group: group.trim(), reason: reason.trim(), approver: approver.trim() }, true);
    setBusy(false);
    if (!res.ok) { setError(await errorText(res)); return; }
    const moved = await res.json();
    onDone(moved.id !== incident.id ? moved.id : null);
  };
  return (
    <Modal title="Reassign incident" onClose={onClose}
      footer={<>
        <button className="btn" onClick={onClose}>Cancel</button>
        <button className="btn btn-primary" disabled={busy || (!projectId && !group.trim())} onClick={submit}>Reassign</button>
      </>}>
      <p className="small muted" style={{ marginTop: 0 }}>
        Another project: this incident closes and a new one starts under that project (its own data, checks and fixes),
        linked to the same ServiceNow ticket. Another ServiceNow group: the ticket is handed over there with a work note.
      </p>
      {error && <div className="error-box">{error}</div>}
      <div className="form-grid">
        <div className="field"><label htmlFor="ra-p">Project</label>
          <select id="ra-p" value={projectId} onChange={(e) => setProjectId(e.target.value)}>
            <option value="">— keep {incident.project_id} —</option>
            {projects.filter((p) => p.project_id !== incident.project_id).map((p) => <option key={p.project_id} value={p.project_id}>{p.display_name}</option>)}
          </select>
        </div>
        <div className="field"><label htmlFor="ra-g">ServiceNow assignment group (optional)</label>
          <input id="ra-g" placeholder="e.g. Database Team" value={group} onChange={(e) => setGroup(e.target.value)} />
        </div>
        <div className="field"><label htmlFor="ra-r">Reason</label>
          <input id="ra-r" value={reason} onChange={(e) => setReason(e.target.value)} />
        </div>
        <div className="field"><label htmlFor="ra-a">Your name (recorded as approver)</label>
          <input id="ra-a" value={approver} onChange={(e) => setApprover(e.target.value)} />
        </div>
      </div>
    </Modal>
  );
}

function IncidentPage({ incident, learningCards, projects, onBack, onRefresh, onOpenWarRoom }) {
  const [emailOpen, setEmailOpen] = useState(false);
  const [reassignOpen, setReassignOpen] = useState(false);
  const canReassign = !["EXECUTING", "VERIFIED_RESOLVED", "REASSIGNED", "CLOSED_EXTERNALLY"].includes(incident.status);
  const card = learningCards.find((c) => c.card_id === incident.learning_card_id);
  const project = projects.find((p) => p.project_id === incident.project_id);

  const openOutboxEmail = async () => {
    // Local mock email (EMAIL_MODE=mock): the real email with its signed approve link, saved by the backend.
    const res = await operatorFetch(`/api/outbox/${incident.id}`);
    if (!res.ok) { window.alert(await errorText(res)); return; }
    const blobUrl = URL.createObjectURL(new Blob([await res.text()], { type: "text/html" }));
    window.open(blobUrl, "_blank", "noopener");
  };

  return (
    <div className="page">
      <button className="back-link" onClick={onBack}>← Incidents</button>
      <div className="inc-head">
        <div>
          <h1><Sev value={incident.severity} /> {incident.title}</h1>
          <div className="inc-meta">
            {incident.servicenow_number || incident.id} · {project?.display_name || incident.project_id} · opened {timeAgo(incident.created_at)}
          </div>
        </div>
        <StatusText inc={incident} />
      </div>

      <div className="progress" aria-label="Progress">
        {progressState(incident).map((s) => (
          <div key={s.label} className={`step ${s.cls}`}><div className="bar" /><div className="label">{s.label}</div></div>
        ))}
      </div>

      <div className="two-col">
        <div>
          {incident.reassignment?.status === "PENDING" && canReassign && (
            <><SuggestedReassignment incident={incident} projects={projects} onRefresh={onRefresh} /><div style={{ height: 16 }} /></>
          )}
          <NextAction
            incident={incident}
            card={card}
            onOpenWarRoom={onOpenWarRoom}
            onRefresh={onRefresh}
            onPreviewEmail={() => setEmailOpen(true)}
          />
          <div style={{ height: 16 }} />
          <Diagnosis incident={incident} />
          <div style={{ height: 16 }} />
          <Activity incident={incident} />
        </div>

        <aside className="card card-pad side">
          <div className="card-title">Details</div>
          <dl className="kv">
            <dt>Ticket</dt><dd>{incident.servicenow_number || "—"}</dd>
            <dt>Job</dt><dd>{incident.job_id}</dd>
            <dt>Service</dt><dd>{incident.service_name}</dd>
            <dt>Business date</dt><dd>{incident.business_date}</dd>
            <dt>Owner</dt><dd>{incident.triage?.owner_team || project?.owner_team || "—"}</dd>
            <dt>Source</dt><dd>{humanize(incident.source_system)}</dd>
            {incident.meeting_link && <><dt>Bridge</dt><dd><a href={incident.meeting_link} target="_blank" rel="noreferrer">Join call ↗</a></dd></>}
            {incident.stakeholders?.length > 0 && <><dt>People</dt><dd>{incident.stakeholders.map((s) => <div key={s.email} title={s.role}>{s.email}</div>)}</dd></>}
          </dl>
          {incident.status === "AWAITING_EMAIL_APPROVAL" && (
            <button className="btn" style={{ width: "100%", marginTop: 16 }} onClick={onOpenWarRoom}>Discuss in War Room</button>
          )}
          {canReassign && (
            <button className="btn btn-ghost" style={{ width: "100%", marginTop: 8 }} onClick={() => setReassignOpen(true)}>Reassign…</button>
          )}
          {incident.reassigned_from && <p className="small muted">Reassigned from <a href={`#incident/${incident.reassigned_from}`}>{incident.reassigned_from}</a></p>}
        </aside>
      </div>

      {reassignOpen && (
        <ReassignForm incident={incident} projects={projects} onClose={() => setReassignOpen(false)}
          onDone={async (newId) => { setReassignOpen(false); await onRefresh(); if (newId) window.location.hash = `#incident/${newId}`; }} />
      )}
      {emailOpen && incident.email_approval && (
        <Modal
          wide
          title="Approval email"
          onClose={() => setEmailOpen(false)}
          footer={
            incident.email_approval.outbox_path
              ? <button className="btn" onClick={openOutboxEmail}>Open the email with its approve link ↗</button>
              : <button className="btn" onClick={() => setEmailOpen(false)}>Close</button>
          }
        >
          <p className="small muted" style={{ marginTop: 0 }}>
            To {incident.email_approval.recipient} · {incident.email_approval.subject}
            {incident.email_approval.outbox_path && <> · saved locally (no email server)</>}
          </p>
          <div style={{ border: "1px solid var(--border)", borderRadius: 8, padding: 12 }} dangerouslySetInnerHTML={{ __html: incident.email_approval.html_body }} />
        </Modal>
      )}
    </div>
  );
}

/* =====================================================================
   War Room (side panel)
   ===================================================================== */

const LANGS = [["en-IN", "English"], ["hi-en", "Hinglish"], ["ml-en", "Malayalam / Manglish"], ["ta-en", "Tanglish"]];

function WarRoomPanel({ incident, project, onClose, onIncidentUpdated }) {
  const [input, setInput] = useState("");
  const [listening, setListening] = useState(false);
  const [nativeAudio, setNativeAudio] = useState(false);
  const [muted, setMuted] = useState(false);
  const [textOnly, setTextOnly] = useState(false);
  const [noiseGate, setNoiseGate] = useState(true);
  const [pttMode, setPttMode] = useState(false);
  const [pttHeld, setPttHeld] = useState(false);
  const [langHint, setLangHint] = useState(readStore("incidentops_lang", "en-IN"));
  const [notices, setNotices] = useState([]);
  const [waiting, setWaiting] = useState(false);
  const [rttMs, setRttMs] = useState(null);
  const [voiceLatencyMs, setVoiceLatencyMs] = useState(null);
  const [audioLevel, setAudioLevel] = useState(0);
  const [liveDraft, setLiveDraft] = useState(null); // { speaker, text, name }
  // Shared War Room: who is here, who is sharing a screen, and what they share.
  const [myName] = useState(() => {
    let n = readStore("incidentops_name", "") || readStore("incidentops_approver", "");
    if (!n || n === "oncall-sre") n = (window.prompt("Your name in the War Room:", "") || "").trim().slice(0, 32);
    if (n) writeStore("incidentops_name", n);
    return n || "SRE";
  });
  const [me, setMe] = useState(null);
  const [participants, setParticipants] = useState([]);
  const [screenSharer, setScreenSharer] = useState(null);
  const [remoteFrame, setRemoteFrame] = useState(null);
  const [sharing, setSharing] = useState(false); // false | "screen" | "camera"
  const [liveFeatures, setLiveFeatures] = useState(null);
  const shareRef = useRef(null); // { stream, timer, video, canvas }
  const previewRef = useRef(null); // my own camera, so I can aim it
  const meRef = useRef(null);
  const serverLangRef = useRef(null);

  const mutedRef = useRef(false);
  const textOnlyRef = useRef(false);
  const nativeAudioRef = useRef(false);
  const liveEnabledRef = useRef(false);
  const noiseGateRef = useRef(true);
  const pttModeRef = useRef(false);
  const pttHeldRef = useRef(false);
  const lastVoiceAtRef = useRef(0);
  const langRef = useRef(langHint);
  const wsRef = useRef(null);
  const playCtxRef = useRef(null);
  const nextPlayTimeRef = useRef(0);
  const micStreamRef = useRef(null);
  const micNodeRef = useRef(null);
  const micCtxRef = useRef(null);
  const chatRef = useRef(null);
  const turnSentAtRef = useRef(null);

  useEffect(() => { mutedRef.current = muted; }, [muted]);
  useEffect(() => { textOnlyRef.current = textOnly; }, [textOnly]);
  useEffect(() => { nativeAudioRef.current = nativeAudio; }, [nativeAudio]);
  useEffect(() => { noiseGateRef.current = noiseGate; }, [noiseGate]);
  useEffect(() => { pttModeRef.current = pttMode; }, [pttMode]);
  useEffect(() => { pttHeldRef.current = pttHeld; }, [pttHeld]);
  useEffect(() => {
    langRef.current = langHint;
    writeStore("incidentops_lang", langHint);
    // A language change that came from the room (someone else switched it) is not sent back.
    if (serverLangRef.current === langHint) { serverLangRef.current = null; return; }
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ type: "set_mode", text_only: textOnlyRef.current, language_hint: langHint }));
    }
  }, [langHint]);
  useEffect(() => {
    if (chatRef.current) chatRef.current.scrollTop = chatRef.current.scrollHeight;
  }, [incident.voice_turns?.length, notices.length, waiting, liveDraft?.text]);
  useEffect(() => {
    const onKeyDown = (e) => {
      if (e.key === "Escape") onClose();
      if (e.code === "Space" && pttModeRef.current && document.activeElement?.tagName !== "INPUT" && !e.repeat) {
        e.preventDefault();
        setPttHeld(true);
      }
    };
    const onKeyUp = (e) => {
      if (e.code === "Space" && pttModeRef.current && document.activeElement?.tagName !== "INPUT") {
        e.preventDefault();
        setPttHeld(false);
        if (wsRef.current?.readyState === WebSocket.OPEN) wsRef.current.send(JSON.stringify({ type: "activity_end" }));
      }
    };
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("keyup", onKeyUp);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("keyup", onKeyUp);
    };
  }, [onClose]);

  const turnCountRef = useRef(0);
  turnCountRef.current = incident.voice_turns?.length || 0;
  const notice = (text) => setNotices((n) => [...n, { text, at: turnCountRef.current }]);
  const closingRef = useRef(false);

  const stopPlayback = () => {
    if ("speechSynthesis" in window) window.speechSynthesis.cancel();
    if (playCtxRef.current) {
      playCtxRef.current.close().catch(() => {});
      playCtxRef.current = null;
      nextPlayTimeRef.current = 0;
    }
    setAudioLevel(0);
  };

  const stopMic = () => {
    if (micNodeRef.current) { micNodeRef.current.disconnect(); micNodeRef.current = null; }
    if (micCtxRef.current) { micCtxRef.current.close().catch(() => {}); micCtxRef.current = null; }
    if (micStreamRef.current) { micStreamRef.current.getTracks().forEach((t) => t.stop()); micStreamRef.current = null; }
    setListening(false);
    setAudioLevel(0);
  };

  const playPcmChunk = (b64, sampleRate = 24000) => {
    if (mutedRef.current || textOnlyRef.current) return;
    if ("speechSynthesis" in window) window.speechSynthesis.cancel();
    if (turnSentAtRef.current) {
      setVoiceLatencyMs(Math.round(performance.now() - turnSentAtRef.current));
      turnSentAtRef.current = null;
    }
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const int16 = new Int16Array(bytes.buffer);
    const float32 = new Float32Array(int16.length);
    let sumSq = 0;
    for (let i = 0; i < int16.length; i++) {
      const s = int16[i] / 32768;
      float32[i] = s;
      sumSq += s * s;
    }
    setAudioLevel(Math.min(1, Math.sqrt(sumSq / Math.max(1, int16.length)) * 5));
    if (!playCtxRef.current) {
      playCtxRef.current = new (window.AudioContext || window.webkitAudioContext)({ sampleRate });
      nextPlayTimeRef.current = playCtxRef.current.currentTime;
    }
    const ctx = playCtxRef.current;
    if (ctx.state === "suspended") ctx.resume().catch(() => {});
    const buf = ctx.createBuffer(1, float32.length, sampleRate);
    buf.getChannelData(0).set(float32);
    const src = ctx.createBufferSource();
    src.buffer = buf;
    src.connect(ctx.destination);
    const startAt = Math.max(ctx.currentTime, nextPlayTimeRef.current);
    src.start(startAt);
    nextPlayTimeRef.current = startAt + buf.duration;
  };

  const stopShare = (tellServer = true) => {
    const s = shareRef.current;
    shareRef.current = null;
    if (s) {
      clearInterval(s.timer);
      s.stream.getTracks().forEach((t) => t.stop());
    }
    setSharing(false);
    if (tellServer && s && wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ type: "screen_share_stop" }));
    }
  };

  // Share this screen (or a phone's back camera, pointed at a monitor or console) with the room and with Gemini
  // Live: ~1 downscaled JPEG frame per second.
  const startShare = async (kind = "screen") => {
    const camera = kind === "camera";
    if (camera ? !navigator.mediaDevices?.getUserMedia : !navigator.mediaDevices?.getDisplayMedia) {
      notice(camera ? "The camera needs a secure (https) page in a browser that supports it." : "Screen sharing isn’t supported in this browser.");
      return;
    }
    if (screenSharer && screenSharer.id !== meRef.current?.id) { notice(`${screenSharer.name} is already sharing.`); return; }
    if (shareRef.current) stopShare();
    let stream;
    try {
      stream = camera
        ? await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: "environment" }, width: { ideal: 1280 }, height: { ideal: 720 } }, audio: false })
        : await navigator.mediaDevices.getDisplayMedia({ video: { frameRate: 5 }, audio: false });
    } catch (err) {
      if (camera && err?.name !== "NotAllowedError") notice("Couldn’t open the camera.");
      return; // the person cancelled the picker or refused the camera
    }
    const video = document.createElement("video");
    video.muted = true;
    video.playsInline = true; // iOS only plays inline video
    video.srcObject = stream;
    await video.play().catch(() => {});
    const canvas = document.createElement("canvas");
    const sendFrame = () => {
      if (!video.videoWidth || wsRef.current?.readyState !== WebSocket.OPEN) return;
      const scale = Math.min(1, 1024 / video.videoWidth);
      canvas.width = Math.round(video.videoWidth * scale);
      canvas.height = Math.round(video.videoHeight * scale);
      canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
      const dataUrl = canvas.toDataURL("image/jpeg", camera ? 0.75 : 0.6); // a photo of text needs more detail
      wsRef.current.send(JSON.stringify({ type: "video_frame", data: dataUrl.slice(dataUrl.indexOf(",") + 1) }));
    };
    stream.getVideoTracks()[0].addEventListener("ended", () => stopShare());
    wsRef.current?.send(JSON.stringify({ type: "screen_share_start", kind }));
    shareRef.current = { stream, video, canvas, timer: setInterval(sendFrame, 1000) };
    setTimeout(sendFrame, 300);
    setSharing(kind);
  };

  useEffect(() => {
    if (sharing === "camera" && previewRef.current && shareRef.current) {
      previewRef.current.srcObject = shareRef.current.stream;
      previewRef.current.play().catch(() => {});
    }
  }, [sharing]);
  const canCamera = !!navigator.mediaDevices?.getUserMedia;
  const canScreen = !!navigator.mediaDevices?.getDisplayMedia; // not on phones

  const whoLabel = (t) => {
    if (t.speaker === "bot") return "Assistant";
    if (t.speaker_name) return t.speaker_name === myName ? "You" : t.speaker_name;
    return t.speaker === "sre" ? "You" : humanize(t.speaker);
  };

  const speakFallback = (text) => {
    // When Gemini Live is active on the server, never run browser TTS so two voices cannot talk together.
    if (mutedRef.current || textOnlyRef.current || nativeAudioRef.current || liveEnabledRef.current || !text) return;
    if (!("speechSynthesis" in window)) return;
    window.speechSynthesis.cancel();
    const utter = new SpeechSynthesisUtterance(text);
    utter.lang = langRef.current === "ml-en" ? "ml-IN" : "en-IN";
    const voices = window.speechSynthesis.getVoices() || [];
    const voice = voices.find((v) => /neerja|heera|veena|zira|samantha|aria|jenny|female|google.*india/i.test(v.name));
    if (voice) utter.voice = voice;
    window.speechSynthesis.speak(utter);
  };

  useEffect(() => {
    const proto = window.location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${window.location.host}/ws/voice/${incident.id}?lang=${encodeURIComponent(langRef.current)}&name=${encodeURIComponent(myName)}`);
    const pingTimer = setInterval(() => {
      if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "ping", client_ts: performance.now() }));
    }, 5000);
    ws.onopen = () => {
      ws.send(JSON.stringify({ type: "ping", client_ts: performance.now() }));
    };
    ws.onmessage = (evt) => {
      const msg = JSON.parse(evt.data);
      if (msg.type === "pong" && typeof msg.client_ts === "number") {
        setRttMs(Math.max(1, Math.round(performance.now() - msg.client_ts)));
      } else if (msg.type === "session_ready") {
        // The server may have re-written the opening briefing in this session's language.
        if (msg.incident) onIncidentUpdated(msg.incident);
        setMe(msg.you || null);
        meRef.current = msg.you || null;
        setParticipants(msg.participants || []);
        setScreenSharer(msg.screen_sharer || null);
        setLiveFeatures(msg.live_features || null);
        if (msg.language_hint && msg.language_hint !== langRef.current) {
          serverLangRef.current = msg.language_hint;
          setLangHint(msg.language_hint);
        }
        const isNative = Boolean(msg.native_audio);
        liveEnabledRef.current = Boolean(msg.live_enabled ?? isNative);
        setNativeAudio(isNative);
        nativeAudioRef.current = isNative;
        if (isNative) turnSentAtRef.current = performance.now();
        if (!isNative && !liveEnabledRef.current && msg.incident?.voice_turns?.length) {
          speakFallback(msg.incident.voice_turns[msg.incident.voice_turns.length - 1].text);
        }
      } else if (msg.type === "tts_cancelled") {
        stopPlayback();
      } else if (msg.type === "audio_chunk" && msg.data) {
        playPcmChunk(msg.data, msg.sample_rate || 24000);
      } else if (msg.type === "turn_complete") {
        setWaiting(false);
        setLiveDraft(null);
        setAudioLevel(0);
      } else if (msg.type === "live_transcript_delta") {
        if (msg.speaker === "bot") setWaiting(false);
        setLiveDraft({ speaker: msg.speaker, text: msg.text, name: msg.name });
      } else if (msg.type === "presence") {
        setParticipants(msg.participants || []);
        setScreenSharer(msg.screen_sharer || null);
        if (msg.joined && msg.joined !== meRef.current?.name) notice(`${msg.joined} joined the War Room.`);
        if (msg.left) notice(`${msg.left} left the War Room.`);
      } else if (msg.type === "announcement") {
        notice(`📣 ${msg.text}`);
      } else if (msg.type === "screen_share_started") {
        setScreenSharer({ ...msg.participant, kind: msg.kind || "screen" });
        if (msg.participant?.id !== meRef.current?.id) notice(`${msg.participant.name} is sharing their ${msg.kind === "camera" ? "camera" : "screen"}.`);
      } else if (msg.type === "screen_share_stopped") {
        setScreenSharer(null);
        setRemoteFrame(null);
      } else if (msg.type === "screen_frame" && msg.data) {
        setRemoteFrame({ name: msg.name, kind: msg.kind || "screen", src: `data:image/jpeg;base64,${msg.data}` });
      } else if (msg.type === "mode_updated") {
        if (msg.language_hint && msg.language_hint !== langRef.current) {
          serverLangRef.current = msg.language_hint;
          setLangHint(msg.language_hint);
          if (msg.by && msg.participant_id !== meRef.current?.id) notice(`${msg.by} switched the room language.`);
        }
      } else if (msg.type === "incident_updated" && msg.incident) {
        onIncidentUpdated(msg.incident);
      } else if (msg.type === "bot_response" && msg.incident) {
        setWaiting(false);
        if (turnSentAtRef.current) {
          setVoiceLatencyMs(Math.round(performance.now() - turnSentAtRef.current));
          turnSentAtRef.current = null;
        }
        onIncidentUpdated(msg.incident);
        speakFallback(msg.bot_reply?.text);
      } else if (msg.type === "error") {
        setWaiting(false);
        notice(msg.message);
      } else if (msg.type === "live_unavailable") {
        setWaiting(false);
        stopMic();
        setNativeAudio(false);
        nativeAudioRef.current = false;
        notice(
          liveEnabledRef.current
            ? "Live voice paused (idle) — speak or type to resume."
            : (msg.message || "Live voice isn’t available — replies will be text (and browser speech).")
        );
      } else if (msg.type === "live_stalled") {
        notice(msg.message || "The assistant went quiet; reconnecting…");
      } else if (msg.type === "live_reconnected") {
        setNativeAudio(true);
        nativeAudioRef.current = true;
        notice(msg.message || "Live voice reconnected.");
      }
    };
    ws.onclose = () => {
      clearInterval(pingTimer);
      setWaiting(false);
      stopMic();
      if (!closingRef.current) notice("Lost connection to the server. Close and reopen the War Room to continue.");
    };
    wsRef.current = ws;
    return () => { clearInterval(pingTimer); closingRef.current = true; stopPlayback(); stopMic(); stopShare(false); ws.close(); };
  }, [incident.id]);

  const send = async (override) => {
    const text = (override ?? input).trim();
    if (!text) return;
    stopPlayback();
    setInput("");
    setWaiting(true);
    turnSentAtRef.current = performance.now();
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ type: "barge_in" }));
      wsRef.current.send(JSON.stringify({ type: "voice_text", speaker: "sre", text, language_hint: langHint }));
    } else {
      const res = await postJson(`/api/incidents/${incident.id}/voice-turn`, { speaker: "sre", text, language_hint: langHint });
      setWaiting(false);
      if (!res.ok) { notice(await errorText(res)); return; }
      const data = await res.json();
      if (data.incident) onIncidentUpdated(data.incident);
    }
  };

  const forwardPcmBuffer = (buffer, rms) => {
    if (wsRef.current?.readyState !== WebSocket.OPEN || textOnlyRef.current) return;
    if (pttModeRef.current && !pttHeldRef.current) return;
    setAudioLevel(Math.min(1, rms * 8));
    const now = performance.now();
    if (noiseGateRef.current && rms < 0.012) {
      // Below the noise gate: for a moment after speech, send silence rather than nothing. Gemini ends a spoken
      // turn only once it hears the pause; with no audio at all it keeps waiting for the rest of the sentence.
      if (!lastVoiceAtRef.current || now - lastVoiceAtRef.current > SILENCE_TAIL_MS) return;
      buffer = new ArrayBuffer(buffer.byteLength);
    } else {
      lastVoiceAtRef.current = now;
      if (!turnSentAtRef.current) turnSentAtRef.current = now;
    }
    const bytes = new Uint8Array(buffer);
    let bin = "";
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    wsRef.current.send(JSON.stringify({ type: "audio_in", data: btoa(bin) }));
  };

  const toggleMic = async () => {
    if (textOnly) return;
    if (listening) { stopMic(); return; }
    stopPlayback();
    if (nativeAudio && navigator.mediaDevices?.getUserMedia && wsRef.current?.readyState === WebSocket.OPEN) {
      try {
        const stream = await navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: noiseGateRef.current, autoGainControl: true },
        });
        micStreamRef.current = stream;
        const ctx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 16000 });
        micCtxRef.current = ctx;
        const src = ctx.createMediaStreamSource(stream);
        if (ctx.audioWorklet) {
          await ctx.audioWorklet.addModule("/pcm-worklet.js");
          const worklet = new AudioWorkletNode(ctx, "pcm-processor");
          worklet.port.onmessage = (e) => forwardPcmBuffer(e.data.pcm, e.data.rms);
          const muteGain = ctx.createGain();
          muteGain.gain.value = 0;
          src.connect(worklet);
          worklet.connect(muteGain);
          muteGain.connect(ctx.destination);
          micNodeRef.current = worklet;
        } else {
          const proc = ctx.createScriptProcessor(2048, 1, 1);
          proc.onaudioprocess = (e) => {
            const f32 = e.inputBuffer.getChannelData(0);
            const i16 = new Int16Array(f32.length);
            let sumSq = 0;
            for (let i = 0; i < f32.length; i++) {
              sumSq += f32[i] * f32[i];
              i16[i] = Math.max(-32768, Math.min(32767, f32[i] * 32768));
            }
            forwardPcmBuffer(i16.buffer, Math.sqrt(sumSq / f32.length));
          };
          const muteGain = ctx.createGain();
          muteGain.gain.value = 0;
          src.connect(proc);
          proc.connect(muteGain);
          muteGain.connect(ctx.destination);
          micNodeRef.current = proc;
        }
        setListening(true);
        return;
      } catch (err) {
        console.warn("Native mic unavailable, falling back to browser speech recognition:", err);
      }
    }
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR) { notice("Voice input isn’t supported in this browser — please type instead."); return; }
    const rec = new SR();
    rec.lang = langHint === "ml-en" ? "ml-IN" : langHint === "ta-en" ? "ta-IN" : "en-IN";
    setListening(true);
    rec.onresult = (e) => send(e.results[0][0].transcript);
    rec.onend = () => setListening(false);
    rec.start();
  };

  const toggleTextOnly = () => {
    const next = !textOnly;
    setTextOnly(next);
    if (next) { stopPlayback(); stopMic(); }
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ type: "set_mode", text_only: next, language_hint: langHint }));
    }
  };

  const auditTable = project?.remediation?.audit_table || "the audit table";
  const canAct = !["VERIFIED_RESOLVED", "EXECUTING"].includes(incident.status);
  const diagnosing = ["IN_PROGRESS", "TRIAGING", "ANALYZING"].includes(incident.status);
  const suggestions = canAct && !diagnosing ? [
    `Check ${auditTable}`,
    "Show rollback plan on screen",
    ...(incident.status === "AWAITING_EMAIL_APPROVAL" ? [] : ["Send the fix for approval"]),
  ] : [];

  // Show the most recent data the assistant presented via Agent Screen Share.
  const canvas = incident.shared_canvas;
  const canvasCard = canvas && canvas.active_panel === "db_audit" ? (
    <div className="result-card">
      <div className="rc-title">{canvas.title || `Checked ${auditTable}`}</div>
      {canvas.payload.summary ? (
        <div className="small">{canvas.payload.summary}</div>
      ) : (
        <div>
          {canvas.payload.target_table || canvas.payload.warehouse_name}:{" "}
          <span className="bad">{canvas.payload.mapping_status || canvas.payload.status}</span>
          {canvas.payload.error_code ? ` (${canvas.payload.error_code})` : ""}
        </div>
      )}
      {canvas.payload.detail && <div className="small muted" style={{ marginTop: 2 }}>{canvas.payload.detail}</div>}
    </div>
  ) : canvas && canvas.active_panel === "diff_preview" ? (
    <div className="result-card">
      <div className="rc-title">{canvas.title || "Proposed fix — waiting for approval"}</div>
      <pre className="diff" style={{ margin: 0 }}>{canvas.payload.diff}</pre>
    </div>
  ) : canvas && canvas.active_panel === "logs" ? (
    <div className="result-card">
      <div className="rc-title">{canvas.title || "Execution Logs"}</div>
      <pre className="diff" style={{ margin: 0 }}>{canvas.payload.snippet}</pre>
    </div>
  ) : canvas && canvas.active_panel === "query_result" ? (
    <div className="result-card">
      <div className="rc-title">{canvas.title} <span className="muted small">· {canvas.payload.row_count} row{canvas.payload.row_count === 1 ? "" : "s"} · {canvas.payload.database}</span></div>
      {canvas.payload.rows?.length > 0 ? (
        <div className="qr-wrap">
          <table className="qr">
            <thead><tr>{canvas.payload.columns.map((c) => <th key={c}>{c}</th>)}</tr></thead>
            <tbody>
              {canvas.payload.rows.map((r, i) => (
                <tr key={i}>{canvas.payload.columns.map((c) => <td key={c}>{r[c] === null ? "—" : String(r[c])}</td>)}</tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : <div className="small muted">No rows.</div>}
      <details className="small"><summary>SQL (read-only)</summary><pre className="diff" style={{ margin: 0 }}>{canvas.payload.sql}</pre></details>
    </div>
  ) : canvas && canvas.active_panel === "rollback" ? (
    <div className="result-card">
      <div className="rc-title">{canvas.title || "Pre-Checks & Rollback Plan"}</div>
      <div><strong>Rollback:</strong> {canvas.payload.rollback_plan}</div>
      {canvas.payload.pre_checks?.length > 0 && (
        <div className="small muted" style={{ marginTop: 4 }}><strong>Pre-checks:</strong> {canvas.payload.pre_checks.join(" · ")}</div>
      )}
    </div>
  ) : null;

  const turns = incident.voice_turns || [];
  const barHeights = [0.4, 0.8, 1, 0.65].map((scale) => `${Math.max(3, Math.round((listening || audioLevel > 0 ? Math.max(0.2, audioLevel) : 0.08) * 14 * scale))}px`);

  return (
    <aside className="panel" role="dialog" aria-label="War Room">
      <div className="panel-head">
        <div>
          <h2>
            War Room
            {!textOnly && (
              <span className="speaking" aria-label="Audio level">
                {barHeights.map((h, i) => <i key={i} style={{ height: h }} />)}
              </span>
            )}
          </h2>
          <div className="panel-sub">{incident.servicenow_number || incident.id} · {statusOf(incident).label}</div>
        </div>
        <div className="btn-row">
          <Menu button={(toggle) => <button className="btn btn-ghost btn-icon" onClick={toggle} aria-label="War Room settings">⋯</button>}>
            <div className="menu-label">Language</div>
            <div className="menu-panel">
              <select value={langHint} onChange={(e) => setLangHint(e.target.value)} aria-label="Language">
                {LANGS.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
              </select>
            </div>
            <hr />
            <button onClick={() => { const n = !muted; setMuted(n); if (n) stopPlayback(); }}>{muted ? "Unmute voice" : "Mute voice"}</button>
            <button onClick={toggleTextOnly}>{textOnly ? "Turn voice back on" : "Text only (no audio)"}</button>
            <button onClick={() => setNoiseGate(!noiseGate)}>Noise gate: {noiseGate ? "ON" : "OFF"}</button>
            <button onClick={() => setPttMode(!pttMode)}>Mic mode: {pttMode ? "Push-to-Talk (Space)" : "Hands-Free VAD"}</button>
            {incident.meeting_link && <button onClick={() => window.open(incident.meeting_link, "_blank", "noopener")}>Join the call bridge ↗</button>}
          </Menu>
          <button className="btn btn-ghost btn-icon" onClick={onClose} aria-label="Close War Room">✕</button>
        </div>
      </div>

      <div className="live-meter">
        <span>WS RTT: <strong>{rttMs !== null ? `${rttMs}ms` : "—"}</strong> · Response: <strong>{voiceLatencyMs !== null ? `${voiceLatencyMs}ms` : "—"}</strong></span>
        <span
          title={liveFeatures ? `Affective dialog: ${liveFeatures.affective_dialog ? "on" : "off"} · Proactive audio: ${liveFeatures.proactive_audio ? "on" : "off"}${liveFeatures.fallback_used ? " (model declined the optional features)" : ""}` : ""}
        >
          {textOnly ? "Text Only" : muted ? "Muted" : nativeAudio ? "Gemini 3.8 Aoede" : liveEnabledRef.current ? "Gemini 3.8 Standby" : "Browser TTS"} · {noiseGate ? "Gate ON" : "Gate OFF"}
        </span>
      </div>

      <div className="room-bar" aria-label="People in the War Room">
        {participants.map((p) => (
          <span key={p.id} className={`person ${screenSharer?.id === p.id ? "sharing" : ""}`} title={p.text_only ? "Text only" : "Voice"}>
            {p.name}{p.id === me?.id ? " (you)" : ""}{screenSharer?.id === p.id ? (screenSharer.kind === "camera" ? " · 📷" : " · 🖥") : ""}
          </span>
        ))}
        <span className="person bot">Assistant</span>
      </div>

      {(remoteFrame && screenSharer && screenSharer.id !== me?.id) && (
        <div className="screen-view">
          <div className="small muted">{remoteFrame.name}’s {remoteFrame.kind === "camera" ? "camera" : "screen"} (the assistant sees it too)</div>
          <img src={remoteFrame.src} alt={`${remoteFrame.name}'s shared ${remoteFrame.kind === "camera" ? "camera" : "screen"}`} />
        </div>
      )}
      {sharing && (
        <div className="screen-view mine">
          {sharing === "camera" && <video ref={previewRef} className="camera-preview" muted playsInline autoPlay aria-label="Your camera" />}
          <span className="small">
            {sharing === "camera"
              ? "Point your camera at the error. Hold it steady; the room and the assistant see about one frame a second."
              : "You are sharing your screen with the room and the assistant."}
          </span>
          <button className="btn btn-ghost" onClick={() => stopShare()}>Stop sharing</button>
        </div>
      )}

      <div className="chat" ref={chatRef}>
        {turns.map((t, idx) => (
          <React.Fragment key={idx}>
            <div className={`msg ${t.speaker === "bot" ? "bot" : "me"}`}>
              <div className="msg-who">{whoLabel(t)}</div>
              {t.text}
            </div>
            {notices.filter((n) => n.at === idx + 1).map((n, i) => <div key={`n${idx}-${i}`} className="msg sys">{n.text}</div>)}
          </React.Fragment>
        ))}
        {liveDraft?.text && (
          <div className={`msg ${liveDraft.speaker === "bot" ? "bot" : "me"}`} style={{ opacity: 0.75 }}>
            <div className="msg-who">{liveDraft.speaker === "bot" ? "Assistant (live…)" : `${!liveDraft.name || liveDraft.name === myName ? "You" : liveDraft.name} (live…)`}</div>
            {liveDraft.text}
          </div>
        )}
        {notices.filter((n) => n.at === 0 || n.at > turns.length).map((n, i) => <div key={`n-${i}`} className="msg sys">{n.text}</div>)}
        {canvasCard}
        {waiting && <div className="msg sys">Assistant is thinking…</div>}
      </div>

      {suggestions.length > 0 && (
        <div className="suggestions">
          {suggestions.map((s) => <button key={s} onClick={() => send(s)} disabled={waiting}>{s}</button>)}
        </div>
      )}
      <form className="composer" onSubmit={(e) => { e.preventDefault(); send(); }}>
        <input
          aria-label="Message"
          placeholder={canAct ? (pttMode && listening ? "Hold Space or PTT to speak…" : "Ask or tell the assistant…") : "This incident is closed"}
          value={input}
          disabled={!canAct}
          onChange={(e) => setInput(e.target.value)}
        />
        {!textOnly && (
          <>
            <button type="button" className={`btn btn-icon ${listening ? "mic-on" : ""}`} onClick={toggleMic} disabled={!canAct} aria-label={listening ? "Stop microphone" : "Speak"} title={listening ? "Stop" : "Speak"}>
              🎙
            </button>
            {canScreen && (
              <button
                type="button"
                className={`btn btn-icon ${sharing === "screen" ? "mic-on" : ""}`}
                onClick={() => (sharing === "screen" ? stopShare() : startShare("screen"))}
                disabled={!canAct || (screenSharer && screenSharer.id !== me?.id)}
                aria-label={sharing === "screen" ? "Stop sharing your screen" : "Share your screen"}
                title={sharing === "screen" ? "Stop sharing" : screenSharer && screenSharer.id !== me?.id ? `${screenSharer.name} is sharing` : "Share your screen with the room and the assistant"}
              >
                🖥
              </button>
            )}
            {canCamera && (
              <button
                type="button"
                className={`btn btn-icon ${sharing === "camera" ? "mic-on" : ""}`}
                onClick={() => (sharing === "camera" ? stopShare() : startShare("camera"))}
                disabled={!canAct || (screenSharer && screenSharer.id !== me?.id)}
                aria-label={sharing === "camera" ? "Stop sharing your camera" : "Share your camera"}
                title={sharing === "camera" ? "Stop sharing" : screenSharer && screenSharer.id !== me?.id ? `${screenSharer.name} is sharing` : "Point your phone camera at a monitor or console; the room and the assistant see it"}
              >
                📷
              </button>
            )}
            {pttMode && listening && (
              <button
                type="button"
                className={`ptt-btn ${pttHeld ? "active" : ""}`}
                onMouseDown={() => setPttHeld(true)}
                onMouseUp={() => { setPttHeld(false); wsRef.current?.send(JSON.stringify({ type: "activity_end" })); }}
                onTouchStart={() => setPttHeld(true)}
                onTouchEnd={() => { setPttHeld(false); wsRef.current?.send(JSON.stringify({ type: "activity_end" })); }}
              >
                {pttHeld ? "Talking…" : "Hold"}
              </button>
            )}
          </>
        )}
        <button type="submit" className="btn btn-primary" disabled={!canAct || !input.trim()}>Send</button>
      </form>
    </aside>
  );
}

/* =====================================================================
   Admin
   ===================================================================== */

function AdminPage({ projects, onSaved, onBack }) {
  const blank = {
    project_id: "", display_name: "", owner_team: "", meeting_provider: "google_meet", meeting_url: "",
    service_catalog: "", job_patterns: "", db_driver: "sqlite", allowed_tables: "", rag_datastore: "", stakeholders: "",
  };
  const [selectedId, setSelectedId] = useState("");
  const [form, setForm] = useState(blank);
  const [msg, setMsg] = useState("");
  const [error, setError] = useState("");
  const set = (patch) => setForm((f) => ({ ...f, ...patch }));

  const load = (proj) => {
    setSelectedId(proj.project_id);
    setForm({
      project_id: proj.project_id,
      display_name: proj.display_name,
      owner_team: proj.owner_team,
      meeting_provider: proj.meeting_provider || "google_meet",
      meeting_url: proj.meeting_url || "",
      service_catalog: (proj.service_catalog || []).join(", "),
      job_patterns: (proj.job_patterns || []).join(", "),
      db_driver: proj.databases?.[0]?.driver || "sqlite",
      allowed_tables: (proj.databases?.[0]?.allowed_tables || []).join(", "),
      rag_datastore: proj.grounding?.rag?.datastore_id || "",
      stakeholders: (proj.stakeholders || []).map((s) => `${s.role}:${s.email}`).join(", "),
    });
    setMsg(""); setError("");
  };

  useEffect(() => { if (projects.length && !selectedId) load(projects[0]); }, [projects]);

  // The project's databases as IncidentOps sees them: is each connection configured and answering?
  const [sources, setSources] = useState(null);
  useEffect(() => {
    setSources(null);
    if (!selectedId || selectedId === "__new__") return;
    let live = true;
    fetch(`/api/projects/${encodeURIComponent(selectedId)}/datasources`)
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => { if (live) setSources(d); })
      .catch(() => {});
    return () => { live = false; };
  }, [selectedId]);

  const startNew = () => {
    setSelectedId("__new__");
    setForm({ ...blank, project_id: "new-project", display_name: "New project", owner_team: "platform-sre", job_patterns: "JOB_*" });
    setMsg(""); setError("");
  };

  const list = (s) => s.split(",").map((x) => x.trim()).filter(Boolean);

  const save = async (e) => {
    e.preventDefault();
    setMsg(""); setError("");
    const existing = projects.find((p) => p.project_id === form.project_id);
    const payload = {
      ...(existing || {}),
      project_id: form.project_id.trim(),
      display_name: form.display_name.trim(),
      owner_team: form.owner_team.trim(),
      meeting_provider: form.meeting_provider,
      meeting_url: form.meeting_url.trim(),
      service_catalog: list(form.service_catalog),
      job_patterns: list(form.job_patterns),
      stakeholders: list(form.stakeholders).map((pair) => {
        const [role, email] = pair.split(":");
        return { role: (role || "sre").trim(), email: (email || "").trim() };
      }),
      databases: [{
        ...(existing?.databases?.[0] || {}),
        id: existing?.databases?.[0]?.id || `${form.project_id.trim()}_ro`,
        driver: form.db_driver,
        dsn_env: existing?.databases?.[0]?.dsn_env || (form.db_driver === "sqlite" ? "DB_PATH" : `${form.db_driver.toUpperCase()}_DSN`),
        read_only: true,
        allowed_tables: list(form.allowed_tables),
        schema_glossary: existing?.databases?.[0]?.schema_glossary || {},
      }, ...(existing?.databases || []).slice(1)], // other databases are edited in the project YAML; keep them
      grounding: {
        ...(existing?.grounding || {}),
        rag: { ...(existing?.grounding?.rag || {}), enabled: Boolean(form.rag_datastore.trim()), datastore_id: form.rag_datastore.trim(), top_k: 3 },
      },
    };
    const res = await postJson("/api/projects", payload, true);
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      setError(Array.isArray(detail.detail) ? detail.detail.map((d) => d.msg).join("; ") : (detail.detail || res.statusText));
      return;
    }
    setMsg("Saved.");
    setSelectedId(payload.project_id);
    await onSaved(payload.project_id);
  };

  const F = ({ id, label, hint, children }) => (
    <div className="field"><label htmlFor={id}>{label}</label>{children}{hint && <span className="hint">{hint}</span>}</div>
  );

  return (
    <div className="page">
      <button className="back-link" onClick={onBack}>← Incidents</button>
      <div className="page-head"><h1>Projects</h1></div>
      <div className="admin-grid">
        <div className="card card-pad proj-list">
          {projects.map((p) => (
            <button key={p.project_id} className={selectedId === p.project_id ? "on" : ""} onClick={() => load(p)}>
              <div className="pid">{p.display_name}</div>
              <div className="pname">{p.project_id}</div>
            </button>
          ))}
          <button className={selectedId === "__new__" ? "on" : ""} onClick={startNew} style={{ color: "var(--accent)" }}>+ New project</button>
        </div>

        <form className="card card-pad" onSubmit={save}>
          {msg && <div className="notice">{msg}</div>}
          {error && <div className="error-box">{error}</div>}
          <div className="form-grid">
            {F({ id: "a-id", label: "Project ID", hint: "Lowercase letters, numbers, - or _", children:
              <input id="a-id" value={form.project_id} onChange={(e) => set({ project_id: e.target.value })} required disabled={selectedId !== "__new__"} /> })}
            {F({ id: "a-name", label: "Name", children: <input id="a-name" value={form.display_name} onChange={(e) => set({ display_name: e.target.value })} required /> })}
            {F({ id: "a-team", label: "Owning team", children: <input id="a-team" value={form.owner_team} onChange={(e) => set({ owner_team: e.target.value })} /> })}
            {F({ id: "a-people", label: "People to notify", hint: "role:email, separated by commas", children:
              <input id="a-people" value={form.stakeholders} onChange={(e) => set({ stakeholders: e.target.value })} /> })}
            {F({ id: "a-svc", label: "Services", hint: "Comma-separated", children: <input id="a-svc" value={form.service_catalog} onChange={(e) => set({ service_catalog: e.target.value })} /> })}
            {F({ id: "a-jobs", label: "Job name patterns", hint: "e.g. AUTOSYS_EOD_*", children: <input id="a-jobs" value={form.job_patterns} onChange={(e) => set({ job_patterns: e.target.value })} /> })}
          </div>
          {sources && (
            <div className="datasources">
              <div className="ds-head">Databases the agents use</div>
              {sources.databases.map((db) => (
                <div key={db.id} className="ds-row">
                  <span className={`pill ${db.reachable ? "ok" : db.configured ? "warn" : ""}`}>
                    {db.reachable ? "Connected" : db.configured ? "Unreachable" : "Not connected"}
                  </span>
                  <div>
                    <strong>{db.id}</strong> <span className="muted small">{db.driver} · read login {db.read_login}{db.write_login ? ` · fix login ${db.write_login}` : ""}</span>
                    {db.description && <div className="small">{db.description}</div>}
                    <div className="small muted">{db.tables.join(", ")}</div>
                    {db.detail && !db.reachable && <div className="small muted">{db.detail}</div>}
                  </div>
                </div>
              ))}
              {sources.data_checks.length > 0 && (
                <div className="small muted" style={{ marginTop: 6 }}>
                  Automatic data checks: {sources.data_checks.map((c) => c.name).join(", ")}
                </div>
              )}
            </div>
          )}
          <details className="more">
            <summary>Call bridge, data and knowledge sources</summary>
            <div className="form-grid">
              {F({ id: "a-mp", label: "Call provider", children:
                <select id="a-mp" value={form.meeting_provider} onChange={(e) => set({ meeting_provider: e.target.value })}>
                  <option value="google_meet">Google Meet</option>
                  <option value="teams">Microsoft Teams</option>
                </select> })}
              {F({ id: "a-mu", label: "Standing call link", children: <input id="a-mu" placeholder="https://meet.google.com/…" value={form.meeting_url} onChange={(e) => set({ meeting_url: e.target.value })} /> })}
              {F({ id: "a-db", label: "Database type (read-only)", children:
                <select id="a-db" value={form.db_driver} onChange={(e) => set({ db_driver: e.target.value })}>
                  <option value="sqlite">SQLite (local demo)</option>
                  <option value="postgres">PostgreSQL</option>
                  <option value="snowflake">Snowflake</option>
                  <option value="oracle">Oracle</option>
                  <option value="bigquery">BigQuery</option>
                </select> })}
              {F({ id: "a-tables", label: "Tables the assistant may read", children: <input id="a-tables" value={form.allowed_tables} onChange={(e) => set({ allowed_tables: e.target.value })} /> })}
              {F({ id: "a-rag", label: "Runbook search index", children: <input id="a-rag" value={form.rag_datastore} onChange={(e) => set({ rag_datastore: e.target.value })} /> })}
            </div>
          </details>
          <button type="submit" className="btn btn-primary">Save project</button>
        </form>
      </div>
    </div>
  );
}

/* =====================================================================
   App shell
   ===================================================================== */

function App() {
  const [projects, setProjects] = useState([]);
  const [servicenowStatus, setServicenowStatus] = useState(null);
  const [servicenowError, setServicenowError] = useState(null);
  const [activeProjectId, setActiveProjectId] = useState(readStore("incidentops_project", "ALL"));
  const [incidents, setIncidents] = useState([]);
  const [learningCards, setLearningCards] = useState([]);
  const [route, setRoute] = useState({ page: "dashboard", id: null });
  const [warRoomOpen, setWarRoomOpen] = useState(false);
  const [newOpen, setNewOpen] = useState(false);

  const syncFromHash = () => {
    const hash = window.location.hash;
    if (hash.startsWith("#incident/")) setRoute({ page: "incident", id: hash.slice("#incident/".length) });
    else if (hash === "#admin") setRoute({ page: "admin", id: null });
    else setRoute({ page: "dashboard", id: null });
    setWarRoomOpen(false);
  };

  const fetchAll = async () => {
    try {
      const [projData, incs, cards] = await Promise.all([
        fetch("/api/projects").then((r) => r.json()),
        fetch("/api/incidents").then((r) => r.json()),
        fetch("/api/learning-cards").then((r) => r.json()),
      ]);
      setProjects(projData.projects || []);
      setServicenowStatus(
        projData.servicenow_status ||
        (projData.servicenow_live ? (projData.servicenow_error ? "mock_fallback" : "live") : "mock")
      );
      setServicenowError(projData.servicenow_error || null);
      setIncidents(incs);
      setLearningCards(cards);
    } catch (err) {
      console.warn("Refresh failed", err);
    }
  };

  useEffect(() => {
    syncFromHash();
    fetchAll();
    window.addEventListener("hashchange", syncFromHash);
    const timer = setInterval(fetchAll, 4000);
    return () => { window.removeEventListener("hashchange", syncFromHash); clearInterval(timer); };
  }, []);

  useEffect(() => { writeStore("incidentops_project", activeProjectId); }, [activeProjectId]);

  const go = (hash) => { window.location.hash = hash; };
  const openIncident = (id) => go(`#incident/${id}`);

  const triggerDemo = async (skipVoice) => {
    const projParam = activeProjectId !== "ALL" ? `&project_id=${encodeURIComponent(activeProjectId)}` : "";
    const res = await fetch(`/api/demo/trigger?skip_voice=${skipVoice}${projParam}`, { method: "POST" });
    if (!res.ok) { window.alert(await errorText(res)); return; }
    const inc = await res.json();
    await fetchAll();
    openIncident(inc.id);
  };

  const visible = activeProjectId === "ALL" ? incidents : incidents.filter((i) => i.project_id === activeProjectId);
  const selected = incidents.find((i) => i.id === route.id) || null;
  const selectedProject = selected ? projects.find((p) => p.project_id === selected.project_id) : null;

  const openWarRoom = async () => {
    if (!selected) return;
    // While the diagnosis is still running, just join the room: moving the incident would interrupt the analysis.
    const analysing = ["IN_PROGRESS", "TRIAGING", "ANALYZING"].includes(selected.status);
    if (selected.status !== "VOICE_BRIDGE_ACTIVE" && !analysing) {
      const res = await fetch(`/api/incidents/${selected.id}/open-war-room`, { method: "POST" });
      if (!res.ok) { window.alert(await errorText(res)); return; }
      await fetchAll();
    }
    setWarRoomOpen(true);
  };

  return (
    <div>
      <header className="topbar">
        <div className="brand" onClick={() => go("")} role="link" tabIndex={0} onKeyDown={(e) => e.key === "Enter" && go("")}>
          <span className="brand-mark">IO</span> <span className="brand-text">IncidentOps</span>
        </div>
        <div className="topbar-spacer" />
        <select aria-label="Project" value={activeProjectId} onChange={(e) => { setActiveProjectId(e.target.value); if (route.page === "incident") go(""); }}>
          <option value="ALL">All projects</option>
          {projects.map((p) => <option key={p.project_id} value={p.project_id}>{p.display_name || p.project_id}</option>)}
        </select>
        <Menu button={(toggle) => <button className="btn btn-primary" onClick={toggle}>New incident ▾</button>}>
          <button onClick={() => setNewOpen(true)}>Report an incident…</button>
          <hr />
          <div className="menu-label" title={servicenowStatus === "live" ? "Creates a real ServiceNow ticket (PDI mode)" : servicenowError || "Simulated ServiceNow ticket"}>
            Demo · {servicenowStatus === "live" ? "creates live ServiceNow ticket" : "mock ServiceNow ticket"}
          </div>
          <button onClick={() => triggerDemo(false)}>P1 failure with War Room<div className="menu-sub">Assistant waits for you to discuss</div></button>
          <button onClick={() => triggerDemo(true)}>P2 failure, straight to approval<div className="menu-sub">Diagnosis is clear, no discussion</div></button>
        </Menu>
        <button className="btn btn-ghost btn-icon" title="Projects" aria-label="Projects" onClick={() => go("#admin")}><GearIcon /></button>
      </header>

      {route.page === "dashboard" && (
        <Dashboard
          incidents={visible}
          activeProjectId={activeProjectId}
          projects={projects}
          onOpen={openIncident}
          onNew={() => setNewOpen(true)}
          onDemo={triggerDemo}
          servicenowStatus={servicenowStatus}
          servicenowError={servicenowError}
        />
      )}

      {route.page === "admin" && (
        <AdminPage projects={projects} onBack={() => go("")} onSaved={fetchAll} />
      )}

      {route.page === "incident" && (selected ? (
        <IncidentPage
          incident={selected}
          learningCards={learningCards}
          projects={projects}
          onBack={() => go("")}
          onRefresh={fetchAll}
          onOpenWarRoom={openWarRoom}
        />
      ) : (
        <div className="page"><button className="back-link" onClick={() => go("")}>← Incidents</button><p className="muted">Loading incident…</p></div>
      ))}

      {warRoomOpen && selected && (
        <WarRoomPanel
          incident={selected}
          project={selectedProject}
          onClose={() => setWarRoomOpen(false)}
          onIncidentUpdated={(updated) => setIncidents((prev) => prev.map((it) => (it.id === updated.id ? updated : it)))}
        />
      )}

      {newOpen && (
        <NewIncidentModal
          projects={projects}
          activeProjectId={activeProjectId}
          onClose={() => setNewOpen(false)}
          onCreated={async (id) => { setNewOpen(false); await fetchAll(); openIncident(id); }}
        />
      )}
    </div>
  );
}

ReactDOM.createRoot(document.getElementById("root")).render(<App />);
