"use strict";
const $ = (id) => document.getElementById(id);
let datasetId = null, pollTimer = null, loggedIn = false;

const API_BASE = (window.VIBEML_CONFIG && window.VIBEML_CONFIG.apiBase) || "";
async function api(path, options = {}) {
  const res = await fetch(API_BASE + path, { credentials: "include", headers: { "Content-Type": "application/json" }, ...options });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}
function showError(err) { $("error").textContent = err.message || String(err); }
function showBalance(cents) {
  $("balance").hidden = false;
  $("balance").textContent = `Balance $${(cents / 100).toFixed(2)}`;
}

// Intake-only mode (e.g. GitHub Pages, backend asleep): there is no API
// behind this origin, so skip session/jobs/ledger calls entirely instead
// of surfacing 404s as page errors. Uploads go to the intake Worker.
const INTAKE_ONLY = !API_BASE && !!(window.VIBEML_CONFIG && window.VIBEML_CONFIG.intakeUrl);

async function refreshMe() {
  if (INTAKE_ONLY) { loggedIn = true; return; }
  // Beta: no login is ever asked. First visit silently creates a free guest
  // account (session cookie); returning visits reuse it via /api/me.
  let user;
  try {
    ({ user } = await api("/api/me"));
  } catch {
    ({ user } = await api("/api/auth/guest", { method: "POST" }));
  }
  loggedIn = true;
  showBalance(user.balance_cents);
  loadJobs(); loadLedger();
}

$("publish").addEventListener("change", () => { $("hf-fields").hidden = $("publish").value !== "user"; });

$("agent-apply").addEventListener("click", () => {
  const epochs = Number($("agent-apply").dataset.epochs);
  if (epochs) $("epochs").value = epochs;
  $("plan-out").textContent = `Agent params applied: epochs=${epochs}. Estimate cost, then Start training.`;
});

$("upload").addEventListener("click", async () => {
  showError("");
  const file = $("file").files[0];
  if (!file) return showError(new Error("choose a dataset file (.jsonl / .json / .csv / .tsv) first"));
  const intakeUrl = window.VIBEML_CONFIG && window.VIBEML_CONFIG.intakeUrl;
  if (intakeUrl) {
    // Intake-only mode (e.g. GitHub Pages with the backend asleep): hand the
    // file to the intake Worker, which stores it and notifies the operator.
    const form = new FormData();
    form.append("file", file);
    form.append("goal", $("goal").value);
    try {
      const res = await fetch(intakeUrl, { method: "POST", body: form });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || "intake upload failed");
      $("dataset-out").textContent = JSON.stringify(data, null, 2);
    } catch (err) { showError(err); }
    return;
  }
  const text = await file.text();
  const payload = {
    filename: file.name, content_text: text, goal: $("goal").value,
    base_model: $("base-model").value, epochs: Number($("epochs").value), gpu: $("gpu").value,
  };
  try {
    const data = await api("/api/datasets", { method: "POST", body: JSON.stringify(payload) });
    datasetId = data.dataset_id;
    $("dataset-out").textContent = JSON.stringify(data, null, 2);
    if (data.llm_suggestion) {
      $("agent-suggestion-text").textContent = data.llm_suggestion;
      $("agent-suggestion").hidden = false;
      const match = data.llm_suggestion.match(/(\d+)\s*epochs/i);
      $("agent-apply").hidden = !match;
      if (match) $("agent-apply").dataset.epochs = match[1];
    }
    const stepPlan = $("step-plan");
    stepPlan.hidden = false;
    stepPlan.scrollIntoView({ behavior: "smooth", block: "start" });
    showBalance(data.balance_cents); loadLedger();
  } catch (err) { showError(err); }
});

$("plan-btn").addEventListener("click", async () => {
  if (!datasetId) return showError(new Error("upload a dataset first"));
  try {
    const data = await api(`/api/datasets/${datasetId}/plan`, {
      method: "POST", body: JSON.stringify({ model_name: $("model-name").value, base_model: $("base-model").value, epochs: Number($("epochs").value), lr: Number($("lr").value), gpu: $("gpu").value }),
    });
    $("plan-out").textContent = JSON.stringify(data.plan, null, 2);
  } catch (err) { showError(err); }
});

$("confirm-btn").addEventListener("click", async () => {
  if (!datasetId) return showError(new Error("upload a dataset first"));
  const publish = $("publish").value;
  const payload = {
    dataset_id: datasetId, model_name: $("model-name").value, base_model: $("base-model").value,
    epochs: Number($("epochs").value), lr: Number($("lr").value), gpu: $("gpu").value, publish_hf: publish,
    hf_token: publish === "user" ? $("hf-token").value : undefined,
    hf_repo: publish === "user" ? $("hf-repo").value : undefined,
  };
  try {
    const data = await api("/api/jobs", { method: "POST", body: JSON.stringify(payload) });
    $("plan-out").textContent = JSON.stringify(data, null, 2);
    $("hf-token").value = "";
    loadJobs(); loadLedger(); refreshMe();
  } catch (err) { showError(err); }
});

const jobsById = {};
function agentAdvice(job) {
  const m = job.metrics;
  if (!m || m.eval_loss_improvement == null) return null;
  const imp = Number(m.eval_loss_improvement);
  const epochs = job.epochs || 3;
  const lr = job.lr || 0.0002;
  if (imp <= 0) return {
    text: `Agent: this run did not beat the baseline (improvement ${imp.toFixed(4)}). Retry with half the learning rate and one fewer epoch.`,
    epochs: Math.max(1, epochs - 1), lr: lr / 2,
  };
  if (imp >= 0.05) return {
    text: `Agent: strong gain (${imp.toFixed(4)}). Ship this model — or add one epoch to squeeze more.`,
    epochs: Math.min(10, epochs + 1), lr,
  };
  return {
    text: `Agent: small gain (${imp.toFixed(4)}). One extra epoch at the same learning rate may help.`,
    epochs: Math.min(10, epochs + 1), lr,
  };
}
window.applyAdvice = (jobId) => {
  const advice = agentAdvice(jobsById[jobId]);
  if (!advice) return;
  $("epochs").value = advice.epochs;
  $("lr").value = advice.lr;
  $("plan-out").textContent = `Agent params applied: epochs=${advice.epochs}, lr=${advice.lr}. Estimate cost, then Start training.`;
  const stepPlan = $("step-plan");
  stepPlan.hidden = false;
  stepPlan.scrollIntoView({ behavior: "smooth", block: "start" });
};
async function loadJobs() {
  if (!loggedIn || INTAKE_ONLY) return;
  const { jobs } = await api("/api/jobs");
  jobs.forEach((j) => { jobsById[j.id] = j; });
  $("jobs").innerHTML = jobs.map((j) => {
    const advice = agentAdvice(j);
    return `
    <div class="job"><b>${j.model_name}</b> <span class="badge">${j.status}</span>
      GPU ${j.gpu} · est ${j.estimated_minutes} min / ${j.estimated_cost_cents}c
      ${j.total_cost_cents != null ? `· charged ${j.total_cost_cents}c (${j.actual_gpu_minutes} GPU min)` : ""}
      <div class="muted">markers: start=${j.markers.train_start} epochs=${j.markers.epochs.length} eval=${j.markers.eval_gate || "-"} success=${j.markers.success}</div>
      ${j.metrics ? `<pre class="out">${JSON.stringify(j.metrics, null, 2)}</pre>` : ""}
      ${advice ? `<div class="muted">${advice.text} <button class="btn btn-secondary btn-sm" onclick="applyAdvice('${j.id}')">Apply &amp; retrain</button></div>` : ""}
      ${j.status === "succeeded" ? `<button onclick="downloadAll('${j.id}')">Download artifacts</button>` : ""}
      ${j.error ? `<div class="err">${j.error}</div>` : ""}
    </div>`;
  }).join("") || '<p class="muted">No jobs yet.</p>';
  clearTimeout(pollTimer);
  if (jobs.some((j) => ["queued", "running"].includes(j.status))) pollTimer = setTimeout(loadJobs, 3000);
}
async function downloadAll(jobId) {
  const { artifacts } = await api(`/api/jobs/${jobId}/artifacts`);
  for (const name of artifacts) window.open(`/api/jobs/${jobId}/download/${encodeURIComponent(name)}`, "_blank");
}
async function loadLedger() {
  if (!loggedIn || INTAKE_ONLY) return;
  const { ledger } = await api("/api/credits");
  document.querySelector("#ledger tbody").innerHTML = ledger.map((e) =>
    `<tr><td>${e.kind}</td><td>${e.amount_cents}c</td><td>${e.gpu_minutes ?? ""}</td><td>${e.llm_tokens ?? ""}</td><td>${e.note || ""}</td></tr>`).join("");
}
if (location.hash.includes("auth_error=")) {
  showError(new Error("Google sign-in failed (" + decodeURIComponent(location.hash.split("auth_error=")[1]) + "). Try again or use email."));
  history.replaceState(null, "", location.pathname);
}
refreshMe().catch(showError);
