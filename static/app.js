const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const AUTO_BEST_MODEL_ID = "auto:best";
const MODEL_CHECK_TTL_MS = 7 * 24 * 60 * 60 * 1000;
const MODEL_FAILURE_TTL_MS = 60 * 1000;
const MAX_BEST_CANDIDATES = 8;
const COUNCIL_MAX_TOKENS = {
  answer: 260,
  review: 240,
  synthesis: 380,
  ratify: 32,
};
const COUNCIL_CONCURRENCY = 4;
// Jaccard overlap of content words between KEY digests; conservative so the
// review round is skipped only when independent answers clearly coincide.
const COUNCIL_AGREEMENT_THRESHOLD = 0.55;
const AVAILABILITY_CHECK_MAX_TOKENS = 16;
const COUNCIL_RATE_LIMIT_WAIT_SECONDS = 65;
// Current Best defaults favour shared free models with generous rate limits.
const RECOMMENDED_MODEL_PATTERNS = [
  { provider: "groq", pattern: /llama-3\.3-70b/i },
  { provider: "gemini", pattern: /^gemini-2\.5-flash$/i },
  { provider: "groq", pattern: /gpt-oss-120b/i },
  { provider: "gemini", pattern: /^gemini-2\.0-flash$/i },
  { provider: "groq", pattern: /llama-3\.1-8b-instant/i },
];
const MODELS_CACHE_TTL_MS = 24 * 60 * 60 * 1000;
const workspace = $("#chat-app");
const userId = workspace?.dataset.userId || "anonymous";
const modelState = {
  models: [],
  limits: {},
  limitsFetchedAt: 0,
  conversation: [],
  checks: readPreference("model-checks", {}),
  councilFailure: null,
  councilRunning: false,
  councilCheckRunning: false,
  councilCooldownTimer: null,
};

function preferenceKey(name) {
  return `aihub:${userId}:${name}`;
}

function readPreference(name, fallback) {
  try {
    const stored = localStorage.getItem(preferenceKey(name));
    return stored === null ? fallback : JSON.parse(stored);
  } catch (error) {
    console.warn(`Could not read ${name} preference`, error);
    return fallback;
  }
}

function savePreference(name, value) {
  try {
    localStorage.setItem(preferenceKey(name), JSON.stringify(value));
  } catch (error) {
    console.warn(`Could not save ${name} preference`, error);
  }
}

function modelLabel(model) {
  return `${model.provider_name} / ${model.display_name} [${model.billing_status}]`;
}

function isAppOwnerAccount() {
  return $("body")?.dataset.appOwner === "true";
}

function isAppProvidedPaidModel(model) {
  return model?.source === "shared" &&
    model.billing_status !== "free" &&
    !isAppOwnerAccount();
}

function modelSupportsImages(model) {
  const modalities = (model.input_modalities || []).map(value => String(value).toLowerCase());
  if (modalities.includes("image") || modalities.includes("images")) return true;
  const id = String(model.model_id || "").toLowerCase();
  if (model.provider_id === "gemini" && modalities.includes("generatecontent")) return true;
  if (model.provider_id === "anthropic" && /claude-(3|4)/.test(id)) return true;
  return /gpt-(4o|4\.1|4-turbo|5)|vision/.test(id);
}

function conversationHasImage(messages = modelState.conversation) {
  return messages.some(message =>
    Array.isArray(message.content) && message.content.some(block => block.type === "image_url"),
  );
}

function isTextChatModel(model) {
  if (!model || model.source === "automatic") return false;
  const excluded = /embed|transcri|text-to-speech|\btts\b|decision|image-generation/i;
  if (excluded.test(model.model_id || "")) return false;
  const input = (model.input_modalities || []).map(value => String(value).toLowerCase());
  const output = (model.output_modalities || []).map(value => String(value).toLowerCase());
  const acceptsText = input.length === 0 || input.includes("text") ||
    (model.provider_id === "gemini" && input.includes("generatecontent"));
  const returnsText = output.length === 0 || output.includes("text");
  return acceptsText && returnsText;
}

function recentModelCheck(model) {
  const check = modelState.checks[model.id];
  if (!check || typeof check.available !== "boolean" || !Number.isFinite(Number(check.checked_at))) {
    return null;
  }
  if (check.available && Date.now() - Number(check.checked_at) > MODEL_CHECK_TTL_MS) return null;
  if (!check.available && modelCooldownRemaining(model) === 0) return null;
  return check;
}

// Provider-reported quota for a model (from /api/limits), aged to "now".
function modelLimit(model) {
  const limit = modelState.limits[model.id];
  if (!limit) return null;
  const elapsed = (Date.now() - modelState.limitsFetchedAt) / 1000;
  const age = seconds => Math.max(Math.ceil((seconds || 0) - elapsed), 0);
  return { ...limit, cooldown: age(limit.cooldown_seconds), elapsed };
}

function compactNumber(value) {
  if (!Number.isFinite(value)) return "?";
  return value >= 10000 ? `${Math.round(value / 1000)}k` : value >= 1000 ? `${(value / 1000).toFixed(1)}k` : String(value);
}

function durationText(seconds) {
  if (seconds < 90) return `${Math.max(Math.ceil(seconds), 1)}s`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min`;
  return `${(seconds / 3600).toFixed(1)} h`;
}

// "998/1000 requests · 5.4k/6k tokens left" or why the model is resting.
function quotaText(model) {
  const limit = modelLimit(model);
  if (!limit) return "";
  if (limit.cooldown > 0) {
    return limit.daily_exhausted
      ? `daily quota used, resets in ${durationText(limit.cooldown)}`
      : `rate-limited, ready in ${durationText(limit.cooldown)}`;
  }
  const parts = [];
  for (const [bucket, label] of [["requests", "requests"], ["tokens", "tokens"]]) {
    const data = limit[bucket];
    if (!data || data.remaining == null) continue;
    const refilled = data.reset_in_seconds && limit.elapsed >= data.reset_in_seconds;
    const remaining = refilled && data.limit != null ? data.limit : data.remaining;
    parts.push(`${compactNumber(remaining)}${data.limit != null ? `/${compactNumber(data.limit)}` : ""} ${label}`);
  }
  return parts.length ? `${parts.join(" · ")} left` : "";
}

function modelCooldownRemaining(model) {
  const limitCooldown = (modelLimit(model)?.cooldown || 0) * 1000;
  const check = modelState.checks[model.id];
  if (!check || check.available) return limitCooldown;
  const storedCooldown = Number(check.cooldown_until);
  const checkedAt = Number(check.checked_at);
  const cooldownUntil = Number.isFinite(storedCooldown) && storedCooldown > 0
    ? storedCooldown
    : Number.isFinite(checkedAt) ? checkedAt + MODEL_FAILURE_TTL_MS : 0;
  return Math.max(cooldownUntil - Date.now(), limitCooldown, 0);
}

function saveModelCheck(model, latencyMs, available, retryAfterSeconds = null) {
  const checkedAt = Date.now();
  const retryDelay = Number(retryAfterSeconds);
  const cooldownMs = Number.isFinite(retryDelay) && retryDelay > 0
    ? Math.min(Math.ceil(retryDelay) * 1000, 24 * 60 * 60 * 1000)
    : MODEL_FAILURE_TTL_MS;
  modelState.checks[model.id] = {
    latency_ms: Math.round(latencyMs),
    checked_at: checkedAt,
    available,
    cooldown_until: available ? null : checkedAt + cooldownMs,
  };
  savePreference("model-checks", modelState.checks);
}

function scheduleCouncilCooldownRefresh() {
  if (modelState.councilCooldownTimer) clearTimeout(modelState.councilCooldownTimer);
  const cooldowns = modelState.models
    .map(model => modelCooldownRemaining(model))
    .filter(remaining => remaining > 0);
  if (!cooldowns.length) {
    modelState.councilCooldownTimer = null;
    return;
  }
  const nextCooldown = Math.min(...cooldowns);
  modelState.councilCooldownTimer = setTimeout(() => {
    renderCouncilParticipants();
  }, nextCooldown + 25);
}

function rankedModels(models) {
  return [...models].sort((left, right) => {
    const leftCheck = recentModelCheck(left);
    const rightCheck = recentModelCheck(right);
    // Models resting after a rate limit go last, even if they passed a check.
    const rank = (model, check) => modelLimit(model)?.cooldown > 0 ? 2 : !check ? 1 : check.available ? 0 : 2;
    if (rank(left, leftCheck) !== rank(right, rightCheck)) return rank(left, leftCheck) - rank(right, rightCheck);
    if (leftCheck?.available && rightCheck?.available &&
        leftCheck.latency_ms !== rightCheck.latency_ms) {
      return leftCheck.latency_ms - rightCheck.latency_ms;
    }
    if ((left.billing_status === "free") !== (right.billing_status === "free")) {
      return left.billing_status === "free" ? -1 : 1;
    }
    return modelLabel(left).localeCompare(modelLabel(right));
  });
}

function verifiedCouncilModels() {
  return rankedModels(modelState.models.filter(model =>
    isTextChatModel(model) && recentModelCheck(model)?.available,
  ));
}

async function api(path, options = {}) {
  const send = () => fetch(path, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      "X-CSRF-Token": $('meta[name="csrf-token"]')?.content || "",
      ...(options.headers || {}),
    },
  });
  let response = await send();
  // Render's proxy answers 502/503/504 (HTML, not our JSON) while the free
  // instance wakes up or restarts. Reads are safe to repeat after a pause.
  const method = (options.method || "GET").toUpperCase();
  for (let attempt = 0; attempt < 2 && method === "GET" && [502, 503, 504].includes(response.status) &&
       !(response.headers.get("Content-Type") || "").includes("json"); attempt += 1) {
    await new Promise(resolve => setTimeout(resolve, 2500 * (attempt + 1)));
    response = await send();
  }
  if (!response.ok) throw await apiError(response);
  try {
    return await response.json();
  } catch {
    return {};
  }
}

async function apiError(response) {
  let data = {};
  try {
    data = await response.json();
  } catch {
    data = {};
  }
  {
    const fallback = {
      413: "That request is too large. Remove attachments or shorten the conversation.",
      429: "Too many requests. Wait a moment and try again.",
      502: "The server is waking up or restarting (Render free tier). Wait a few seconds and try again.",
      503: "The server is starting up. Try again in a moment.",
    };
    const error = new Error(data.error || fallback[response.status] || `Request failed (${response.status})`);
    error.data = data;
    return error;
  }
}

// Streams a reply from /api/chat/stream (newline-delimited JSON events),
// calling onDelta with the text so far. A provider failure mid-reply keeps the
// partial text and reports it as `interrupted`.
async function streamChat(body, onDelta) {
  const response = await fetch("/api/chat/stream", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-CSRF-Token": $('meta[name="csrf-token"]')?.content || "",
    },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw await apiError(response);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let content = "";
  let usage = null;
  let interrupted = null;
  const handle = line => {
    if (!line.trim()) return;
    let event;
    try {
      event = JSON.parse(line);
    } catch {
      return;
    }
    if (event.type === "delta") {
      content += event.text;
      onDelta(content);
    } else if (event.type === "done") {
      usage = event.usage;
    } else if (event.type === "error") {
      interrupted = event.error;
    }
  };
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split("\n");
    buffer = lines.pop();
    lines.forEach(handle);
  }
  handle(buffer + decoder.decode());
  if (!content && interrupted) {
    const error = new Error(interrupted);
    error.data = { kind: "provider_error" };
    throw error;
  }
  return { content, usage, interrupted };
}

function openProviderDialog() {
  $("#provider-dialog").showModal();
}

function closeProviderDialog() {
  $("#provider-dialog").close();
  $("#provider-form").reset();
  $("#provider-form-status").textContent = "";
}

function providerFormData() {
  const form = $("#provider-form");
  const data = Object.fromEntries(new FormData(form).entries());
  data.models = [];
  data.streaming_support = form.elements.streaming_support.checked;
  data.billing_acknowledged = form.elements.billing_acknowledged.checked;
  data.context_window = data.context_window ? Number(data.context_window) : null;
  data.input_modalities = $$('select[name="input_modalities"] option:checked', form).map(option => option.value);
  data.output_modalities = $$('select[name="output_modalities"] option:checked', form).map(option => option.value);
  data.custom_headers = data.custom_headers ? JSON.parse(data.custom_headers) : {};
  return data;
}

async function testProviderBeforeSave() {
  const status = $("#provider-form-status");
  try {
    status.textContent = "Testing connection...";
    const data = providerFormData();
    const result = await api("/api/providers/discover", { method: "POST", body: JSON.stringify(data) });
    data.models = result.models;
    status.textContent = `Connection successful. ${result.models.length} models found.`;
  } catch (error) {
    status.textContent = `Test failed: ${error.message}`;
  }
}

async function saveProvider(event) {
  event.preventDefault();
  const status = $("#provider-form-status");
  try {
    const data = providerFormData();
    const discovery = await api("/api/providers/discover", { method: "POST", body: JSON.stringify(data) });
    data.models = discovery.models;
    await api("/api/providers", { method: "POST", body: JSON.stringify(data) });
    closeProviderDialog();
    location.reload();
  } catch (error) {
    status.textContent = `Save failed: ${error.message}`;
  }
}

function renderModelOptions() {
  const select = $("#model-select");
  if (!select) return;
  const previous = select.value || readPreference("model-selection", AUTO_BEST_MODEL_ID);
  const filter = $("#model-filter")?.value || "all";
  let visibleModels = modelState.models.filter(isTextChatModel);
  if (filter === "shared") visibleModels = visibleModels.filter(model => model.source === "shared");
  if (filter === "custom") visibleModels = visibleModels.filter(model => model.source === "custom");
  if (filter === "free") visibleModels = visibleModels.filter(model => model.billing_status === "free");
  if (filter === "paid") visibleModels = visibleModels.filter(model => model.billing_status === "paid");

  select.replaceChildren(new Option("✦ Current Best — fastest checked model", AUTO_BEST_MODEL_ID));
  const groups = new Map();
  for (const model of visibleModels) {
    const key = model.source === "custom" ? `${model.provider_name} (yours)` : model.provider_name;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(model);
  }
  for (const [name, models] of [...groups].sort(([a], [b]) => a.localeCompare(b))) {
    const group = document.createElement("optgroup");
    group.label = `${name} · ${models.length}`;
    for (const model of models.sort((a, b) => a.display_name.localeCompare(b.display_name))) {
      const suffix = model.billing_status === "free" ? "" : ` · ${model.billing_status}`;
      const option = new Option(`${model.display_name}${suffix}`, model.id);
      option.dataset.billing = model.billing_status;
      option.dataset.source = model.source;
      group.append(option);
    }
    select.append(group);
  }
  if (!visibleModels.length) {
    const empty = new Option(
      modelState.models.length ? "No models match this filter" : "No models available yet — see Models panel",
      "",
    );
    empty.disabled = true;
    select.add(empty);
  }
  if ([...select.options].some(option => option.value === previous)) {
    select.value = previous;
  } else {
    select.value = AUTO_BEST_MODEL_ID;
  }
  savePreference("model-selection", select.value);
}

function renderCandidateSelect(select, preferenceName, defaults) {
  if (!select) return;
  const candidates = rankedModels(modelState.models.filter(isTextChatModel));
  const availableIds = new Set(candidates.map(model => model.id));
  const selectedIds = preferredModelIds(preferenceName, candidates, defaults, availableIds);
  select.replaceChildren();
  for (const model of candidates) {
    const option = new Option(modelLabel(model), model.id);
    option.selected = selectedIds.includes(model.id);
    select.add(option);
  }
  savePreference(preferenceName, selectedIds);
}

function preferredModelIds(preferenceName, candidates, defaults, availableIds) {
  let selectedIds = readPreference(preferenceName, null);
  // A saved choice whose models have all disappeared falls back to the defaults.
  if (Array.isArray(selectedIds) && selectedIds.length && !selectedIds.some(id => availableIds.has(id))) {
    selectedIds = null;
  }
  if (!Array.isArray(selectedIds)) {
    selectedIds = defaults;
    if (!selectedIds.length) {
      selectedIds = candidates
        .filter(model => model.billing_status === "free")
        .slice(0, 3)
        .map(model => model.id);
    }
  }
  return selectedIds.filter(id => availableIds.has(id)).slice(0, MAX_BEST_CANDIDATES);
}

function recommendedModelIds() {
  const free = modelState.models.filter(model => isTextChatModel(model) && model.billing_status === "free");
  const picked = [];
  for (const { provider, pattern } of RECOMMENDED_MODEL_PATTERNS) {
    const match = free.find(model => model.provider_id === provider && pattern.test(model.model_id));
    if (match && !picked.includes(match.id)) picked.push(match.id);
    if (picked.length === 3) return picked;
  }
  for (const model of free) {
    if (picked.length === 3) break;
    if (["groq", "gemini"].includes(model.provider_id) && !picked.includes(model.id)) picked.push(model.id);
  }
  return picked;
}

function renderBestCandidates() {
  renderCandidateSelect($("#best-candidates"), "best-candidates", recommendedModelIds());
  updateBestStatus();
}

function renderCouncilParticipants() {
  const candidates = rankedModels(modelState.models.filter(isTextChatModel));
  const availableIds = new Set(verifiedCouncilModels().map(model => model.id));
  const selectedIds = preferredModelIds("council-participants", candidates, [], availableIds);
  const options = $("#council-model-options");
  if (!options) return;
  options.replaceChildren();
  for (const model of candidates) {
    const check = recentModelCheck(model);
    const verified = check?.available === true;
    const cooldown = modelCooldownRemaining(model);
    const row = document.createElement("div");
    row.className = "council-model-option";
    row.dataset.search = `${model.provider_name} ${model.display_name} ${model.billing_status}`.toLowerCase();
    const label = document.createElement("label");
    label.className = "council-model-choice";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.value = model.id;
    checkbox.checked = verified && selectedIds.includes(model.id);
    checkbox.disabled = !verified;
    checkbox.dataset.councilModel = "";
    const name = document.createElement("span");
    name.className = "council-model-name";
    name.textContent = model.display_name;
    const details = document.createElement("small");
    details.className = "council-model-details";
    const quota = quotaText(model);
    details.textContent = `${model.provider_name} · ${model.billing_status} · ${
      cooldown ? `retry in ${durationText(cooldown / 1000)}` : verified ? "recently successful" : "not tested"
    }${quota && !cooldown ? ` · ${quota}` : ""}`;
    label.append(checkbox, name, details);
    row.append(label);
    if (!verified) {
      const testButton = document.createElement("button");
      testButton.type = "button";
      testButton.className = "secondary council-model-test";
      testButton.dataset.councilModelTest = model.id;
      testButton.textContent = cooldown ? `Retry in ${durationText(cooldown / 1000)}` : "Test";
      testButton.disabled = cooldown > 0 || modelState.councilCheckRunning || modelState.councilRunning;
      row.append(testButton);
    }
    options.append(row);
  }
  savePreference("council-participants", selectedIds);
  filterCouncilModels();
  updateCouncilSelectionDisplay();
  updateParticipantCount();
  scheduleCouncilCooldownRefresh();
}

function selectedCouncilModels() {
  return $$("#council-model-options input:checked")
    .map(input => modelState.models.find(model => model.id === input.value))
    .filter(Boolean);
}

function updateCouncilSelectionDisplay() {
  const participants = selectedCouncilModels();
  const summary = $("#council-picker-summary");
  const selectedList = $("#council-selected-models");
  if (summary) {
    summary.textContent = participants.length
      ? `${participants.length} model${participants.length === 1 ? "" : "s"} selected`
      : "Choose Council models";
  }
  if (selectedList) {
    selectedList.replaceChildren();
    for (const model of participants) {
      const chip = document.createElement("span");
      chip.className = "selected-model-chip";
      chip.textContent = `${model.provider_name} · ${model.display_name}`;
      selectedList.append(chip);
    }
  }
}

function filterCouncilModels() {
  const query = ($("#council-model-search")?.value || "").trim().toLowerCase();
  $$("#council-model-options .council-model-option").forEach(option => {
    option.hidden = query && !option.dataset.search.includes(query);
  });
}

function applyModelList(result) {
    const loaded = (result.models || []).filter(model => model.source !== "automatic");
    // App-provided paid/unknown models are owner-only; listing them for other
    // accounts only leads to a payment page, so they are not offered at all.
    modelState.models = loaded.filter(model => !isAppProvidedPaidModel(model));
    modelState.hiddenModelCount = loaded.length - modelState.models.length;
    renderModelOptions();
    renderBestCandidates();
    renderCouncilParticipants();
    renderLimitsPanel();
    const status = $("#model-status");
    if (status) {
      const hidden = modelState.hiddenModelCount
        ? `${modelState.hiddenModelCount} paid app models are reserved for the site owner; add your own provider key to use paid models.`
        : "";
      const none = modelState.models.length ? "" :
        "No models are available. The site has no shared provider keys configured yet; you can add your own key under My providers.";
      status.textContent = [
        ...(result.provider_errors || []).map(error => `${error.provider}: ${error.message}`),
        hidden,
        none,
      ].filter(Boolean).join(" ");
    }
}

async function loadModels() {
  if (!$("#model-select")) return;
  const cached = readPreference("models-cache", null);
  if (cached?.result && Date.now() - cached.savedAt < MODELS_CACHE_TTL_MS) applyModelList(cached.result);
  try {
    const result = await api("/api/models");
    applyModelList(result);
    savePreference("models-cache", { savedAt: Date.now(), result });
  } catch (error) {
    const status = $("#model-status");
    if (status) status.textContent = `Could not load models: ${error.message}`;
    if (!modelState.models.length) {
      const select = $("#model-select");
      const option = new Option("Models unavailable. Reload to retry", "", true, true);
      option.disabled = true;
      select.replaceChildren(option);
      const candidates = $("#best-candidates");
      if (candidates) {
        const empty = new Option("No models loaded", "");
        empty.disabled = true;
        candidates.replaceChildren(empty);
      }
    }
  }
}

let usageRefreshTimer = null;
function loadUsage() {
  clearTimeout(usageRefreshTimer);
  usageRefreshTimer = setTimeout(refreshUsage, 1500);
}

async function refreshLimits() {
  try {
    const result = await api("/api/limits");
    modelState.limits = result.models || {};
    modelState.limitsFetchedAt = Date.now();
  } catch {
    return;
  }
  renderLimitsPanel();
  if (!modelState.councilRunning && !modelState.councilCheckRunning) renderCouncilParticipants();
}

function renderLimitsPanel() {
  const list = $("#model-limits");
  if (!list) return;
  const rows = modelState.models
    .filter(model => modelState.limits[model.id])
    .map(model => ({ model, text: quotaText(model), resting: modelCooldownRemaining(model) > 0 }))
    .filter(row => row.text)
    .sort((a, b) => Number(b.resting) - Number(a.resting) || modelLabel(a.model).localeCompare(modelLabel(b.model)));
  list.replaceChildren(...rows.map(({ model, text, resting }) => {
    const item = document.createElement("li");
    item.className = resting ? "resting" : "";
    const name = document.createElement("strong");
    name.textContent = model.display_name;
    const detail = document.createElement("span");
    detail.textContent = `${model.provider_name} · ${text}`;
    item.append(name, detail);
    return item;
  }));
  const empty = $("#model-limits-empty");
  if (empty) empty.hidden = rows.length > 0;
}

async function refreshUsage() {
  const summary = $("#usage-summary");
  if (!summary) return;
  refreshLimits();
  try {
    const usage = await api("/api/usage");
    const account = usage.shared.limits.account;
    const site = usage.shared.limits.site;
    const tokens = usage.shared.last_24_hours;
    summary.textContent =
      `Shared text and media requests (last 24h): ${account.used}/${account.limit} used; ${account.remaining} left for you. ` +
      `Site-wide pool remaining: ${site.remaining} of ${site.limit} requests. ` +
      `Shared tokens reported (last 24h): ${tokens.total_tokens.toLocaleString()} ` +
      `(${tokens.input_tokens.toLocaleString()} in / ${tokens.output_tokens.toLocaleString()} out). ` +
      `Providers do not expose a common remaining-token quota. ` +
      `Estimated shared cost (all time): $${usage.shared.estimated_cost.toFixed(4)}. ` +
      `Your providers (all time): ${usage.personal.requests} requests, ` +
      `${(usage.personal.input_tokens + usage.personal.output_tokens).toLocaleString()} reported tokens, ` +
      `${usage.personal.errors} errors.`;
  } catch (error) {
    summary.textContent = `Usage unavailable: ${error.message}`;
  }
}

function selectedModels(select) {
  if (!select) return [];
  const selectedIds = [...select.selectedOptions].map(option => option.value);
  return selectedIds
    .map(id => modelState.models.find(model => model.id === id))
    .filter(Boolean);
}

function selectedBestCandidates() {
  const allowPaid = $("#allow-paid-fallback")?.checked || false;
  return rankedModels(selectedModels($("#best-candidates"))
    .filter(isTextChatModel)
    .filter(model => allowPaid || model.billing_status === "free"))
    .slice(0, MAX_BEST_CANDIDATES);
}

function updateBestStatus(message) {
  const status = $("#best-status");
  if (!status) return;
  if (message) {
    status.textContent = message;
    return;
  }
  const candidates = selectedBestCandidates();
  const checked = candidates.filter(model => recentModelCheck(model)?.available);
  if (!checked.length) {
    status.textContent = candidates.length
      ? "Run a check to compare response speed. Until then, Current Best uses the first available candidate."
      : "Select one or more text models to create your Current Best pool.";
    return;
  }
  const fastest = checked[0];
  status.textContent = `Fastest checked: ${fastest.display_name} · ${recentModelCheck(fastest).latency_ms} ms`;
}

function updateParticipantCount() {
  const participants = selectedCouncilModels();
  const verifiedHelp = $("#council-verified-help");
  const count = $("#participant-count");
  const start = $("#run-council");
  const note = $("#council-cost-note");
  if (count) count.textContent = `(${participants.length} selected)`;
  if (note) {
    note.textContent = participants.length < 2
      ? "Test and select at least two models before starting. Paid/unknown models require confirmation."
      : `${participants.length + 1}–${participants.length * 3} model requests: rounds run in parallel, and review/ratification are skipped when the models already agree. Paid/unknown models require confirmation.`;
  }
  if (verifiedHelp) {
    const verifiedCount = verifiedCouncilModels().length;
    const textModelCount = modelState.models.filter(isTextChatModel).length;
    verifiedHelp.textContent = textModelCount
      ? `${verifiedCount} of ${textModelCount} text models recently succeeded. Test a model to verify and auto-select it; each test sends one provider request.`
      : "No text-chat models were returned by your configured providers. Check provider setup, then reload models.";
  }
  if (start) {
    start.disabled = modelState.councilRunning || modelState.councilCheckRunning;
  }
}

function availabilityFailure(error) {
  return [
    "provider_rate_limit",
    "provider_error",
    "personal_provider_error",
    "personal_provider_rate_limit",
  ].includes(error.data?.kind);
}

async function requestModelCompletion(model, messages, billingAcknowledged = false, maxTokens = null, onDelta = null) {
  const started = performance.now();
  try {
    const body = {
      model: model.id,
      messages,
      billing_acknowledged: billingAcknowledged,
    };
    if (Number.isInteger(maxTokens)) body.max_tokens = maxTokens;
    const result = onDelta
      ? await streamChat(body, onDelta)
      : await api("/api/chat", {
        method: "POST",
        body: JSON.stringify(body),
      });
    saveModelCheck(model, performance.now() - started, true);
    updateBestStatus();
    if (!modelState.councilRunning) renderCouncilParticipants();
    return result;
  } catch (error) {
    if (availabilityFailure(error)) {
      saveModelCheck(
        model,
        performance.now() - started,
        false,
        error.data?.retry_after_seconds,
      );
      updateBestStatus();
      if (!modelState.councilRunning) renderCouncilParticipants();
    }
    throw error;
  }
}

function confirmModelBilling(model, action) {
  if (isAppProvidedPaidModel(model)) {
    window.location.assign("/payment-required");
    return false;
  }
  if (model.billing_status === "free") return true;
  return confirm(
    `${action}: ${modelLabel(model)} is classified ${model.billing_status}. ` +
    "Your provider may charge your account. Continue?",
  );
}

// Minimal, safe Markdown: builds DOM nodes with textContent only (no innerHTML),
// covering fenced code, headings, lists, quotes, bold, italics and inline code.
function renderInlineMarkdown(parent, text) {
  const pattern = /(`[^`\n]+`|\*\*[^*\n]+\*\*|__[^_\n]+__|\*[^*\s][^*\n]*\*)/g;
  let last = 0;
  for (const match of text.matchAll(pattern)) {
    if (match.index > last) parent.append(text.slice(last, match.index));
    const token = match[0];
    let node;
    if (token.startsWith("`")) {
      node = document.createElement("code");
      node.textContent = token.slice(1, -1);
    } else if (token.startsWith("**") || token.startsWith("__")) {
      node = document.createElement("strong");
      node.textContent = token.slice(2, -2);
    } else {
      node = document.createElement("em");
      node.textContent = token.slice(1, -1);
    }
    parent.append(node);
    last = match.index + token.length;
  }
  if (last < text.length) parent.append(text.slice(last));
}

function renderMarkdown(text) {
  const root = document.createElement("div");
  root.className = "md";
  const lines = String(text || "").replace(/\r\n?/g, "\n").split("\n");
  let paragraph = [];
  let list = null;
  const flushParagraph = () => {
    if (!paragraph.length) return;
    const p = document.createElement("p");
    renderInlineMarkdown(p, paragraph.join("\n"));
    root.append(p);
    paragraph = [];
  };
  const closeList = () => { list = null; };
  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index];
    const fence = line.match(/^\s*```\s*([\w+#.-]*)/);
    if (fence) {
      flushParagraph();
      closeList();
      const code = [];
      index += 1;
      while (index < lines.length && !/^\s*```/.test(lines[index])) {
        code.push(lines[index]);
        index += 1;
      }
      const pre = document.createElement("pre");
      if (fence[1]) pre.dataset.lang = fence[1];
      const codeNode = document.createElement("code");
      codeNode.textContent = code.join("\n");
      pre.append(codeNode);
      root.append(pre);
      continue;
    }
    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    const bullet = line.match(/^\s*[-*•]\s+(.*)$/);
    const numbered = line.match(/^\s*\d+[.)]\s+(.*)$/);
    const quote = line.match(/^>\s?(.*)$/);
    if (!line.trim()) {
      flushParagraph();
      closeList();
    } else if (heading) {
      flushParagraph();
      closeList();
      const node = document.createElement(heading[1].length <= 2 ? "h3" : "h4");
      renderInlineMarkdown(node, heading[2]);
      root.append(node);
    } else if (bullet || numbered) {
      flushParagraph();
      const tag = bullet ? "UL" : "OL";
      if (!list || list.tagName !== tag) {
        list = document.createElement(tag.toLowerCase());
        root.append(list);
      }
      const item = document.createElement("li");
      renderInlineMarkdown(item, (bullet || numbered)[1]);
      list.append(item);
    } else if (quote) {
      flushParagraph();
      closeList();
      const node = document.createElement("blockquote");
      renderInlineMarkdown(node, quote[1]);
      root.append(node);
    } else {
      closeList();
      paragraph.push(line);
    }
  }
  flushParagraph();
  return root;
}

function fillChatMessage(item, role, text, detail) {
  item.replaceChildren();
  if (role === "assistant") {
    item.append(renderMarkdown(text));
  } else {
    const content = document.createElement("p");
    content.textContent = text;
    item.append(content);
  }
  if (detail) {
    const caption = document.createElement("small");
    caption.className = "message-detail";
    caption.textContent = detail;
    item.append(caption);
  }
  if (role === "assistant" && text) {
    const actions = document.createElement("div");
    actions.className = "message-actions";
    const copy = document.createElement("button");
    copy.type = "button";
    copy.textContent = "Copy";
    copy.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(text);
        copy.textContent = "Copied";
      } catch {
        copy.textContent = "Copy failed";
      }
      setTimeout(() => { copy.textContent = "Copy"; }, 1600);
    });
    actions.append(copy);
    item.append(actions);
  }
}

function scrollChatToEnd(smooth = true) {
  const messages = $("#chat-messages");
  if (messages) messages.scrollTo({ top: messages.scrollHeight, behavior: smooth ? "smooth" : "auto" });
}

function appendChatMessage(role, text, detail, { persist = true } = {}) {
  const messages = $("#chat-messages");
  const item = document.createElement("article");
  item.className = `chat-message ${role}`;
  fillChatMessage(item, role, text, detail);
  messages.append(item);
  scrollChatToEnd();
  if (persist) recordChatEntry({ role, text, detail: detail || "" });
  return item;
}

// A reply that fills in while it streams. Markdown is re-rendered at most once
// per animation frame so long answers stay smooth.
function createLiveReply() {
  const messages = $("#chat-messages");
  const item = document.createElement("article");
  item.className = "chat-message assistant streaming";
  let pending = null;
  let frame = 0;
  return {
    update(text) {
      if (!item.isConnected) {
        messages.querySelector(".chat-message.typing")?.remove();
        messages.append(item);
      }
      pending = text;
      if (frame) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        const nearBottom = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 160;
        item.replaceChildren(renderMarkdown(pending));
        if (nearBottom) scrollChatToEnd(false);
      });
    },
    finish(text, detail) {
      cancelAnimationFrame(frame);
      item.classList.remove("streaming");
      if (!item.isConnected) messages.append(item);
      fillChatMessage(item, "assistant", text, detail);
      scrollChatToEnd();
      recordChatEntry({ role: "assistant", text, detail: detail || "" });
    },
    discard() {
      cancelAnimationFrame(frame);
      item.remove();
    },
  };
}

// ---------------------------------------------------------------- saved chats
// Conversations are stored in this browser (IndexedDB), per signed-in account,
// so people can return to earlier chats. Nothing is uploaded to the server.
const chatStore = (() => {
  const DB_NAME = "model-hub";
  const STORE = "chats";
  let dbPromise = null;
  const open = () => {
    if (!("indexedDB" in window)) return Promise.reject(new Error("IndexedDB unavailable"));
    dbPromise ||= new Promise((resolve, reject) => {
      // Never leave the UI waiting on a storage layer that does not answer.
      const timer = setTimeout(() => reject(new Error("Browser storage did not respond")), 4000);
      const request = indexedDB.open(DB_NAME, 1);
      request.onupgradeneeded = () => {
        const store = request.result.createObjectStore(STORE, { keyPath: "id" });
        store.createIndex("userId", "userId");
      };
      request.onsuccess = () => {
        clearTimeout(timer);
        const db = request.result;
        db.onversionchange = () => { db.close(); dbPromise = null; };
        resolve(db);
      };
      request.onerror = () => { clearTimeout(timer); reject(request.error); };
      request.onblocked = () => { clearTimeout(timer); reject(new Error("Saved chats are open in an older tab")); };
    }).catch(error => {
      dbPromise = null;
      throw error;
    });
    return dbPromise;
  };
  const run = async (mode, action) => {
    const db = await open();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(STORE, mode);
      const result = action(tx.objectStore(STORE));
      tx.oncomplete = () => resolve(result?.result);
      tx.onerror = () => reject(tx.error);
      tx.onabort = () => reject(tx.error || new Error("Browser storage transaction aborted"));
    });
  };
  return {
    save: chat => run("readwrite", store => store.put(chat)),
    get: id => run("readonly", store => store.get(id)),
    discard: id => run("readwrite", store => store.delete(id)),
    async list(owner) {
      const chats = await run("readonly", store => store.index("userId").getAll(owner));
      return (chats || []).sort((a, b) => b.updatedAt - a.updatedAt);
    },
    async clear(owner) {
      for (const chat of await this.list(owner)) await this.discard(chat.id);
    },
  };
})();

function newChatId() {
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

function clearChatView() {
  $$("#chat-messages .chat-message").forEach(item => item.remove());
}

function startNewChat() {
  modelState.chat = { id: newChatId(), userId, title: "", createdAt: Date.now(), updatedAt: Date.now(), entries: [] };
  modelState.conversation = [];
  clearChatView();
  const title = $("#chat-title");
  if (title) title.textContent = "New chat";
  renderChatHistory();
}

let chatSaveTimer = null;
function recordChatEntry(entry) {
  if (!modelState.chat) startNewChat();
  const chat = modelState.chat;
  chat.entries.push(entry);
  if (!chat.title && entry.role === "user" && entry.text) {
    chat.title = entry.text.replace(/\s+/g, " ").trim().slice(0, 70);
    const title = $("#chat-title");
    if (title) title.textContent = chat.title;
  }
  persistCurrentChat();
}

function persistCurrentChat() {
  clearTimeout(chatSaveTimer);
  chatSaveTimer = setTimeout(async () => {
    const chat = modelState.chat;
    if (!chat || !chat.entries.length) return;
    chat.updatedAt = Date.now();
    chat.conversation = modelState.conversation;
    try {
      await chatStore.save(structuredClone(chat));
      savePreference("last-chat", chat.id);
      renderChatHistory();
    } catch (error) {
      console.warn("Could not save chat", error);
    }
  }, 250);
}

async function openSavedChat(id) {
  const chat = await chatStore.get(id).catch(() => null);
  if (!chat || chat.userId !== userId) return false;
  modelState.chat = chat;
  modelState.conversation = chat.conversation || [];
  clearChatView();
  for (const entry of chat.entries) {
    if (entry.kind === "image") appendGeneratedImage(entry.src, entry.prompt, entry.modelName, { persist: false });
    else appendChatMessage(entry.role, entry.text, entry.detail, { persist: false });
  }
  const title = $("#chat-title");
  if (title) title.textContent = chat.title || "Untitled chat";
  savePreference("last-chat", chat.id);
  activateWorkspaceMode("chat");
  setHistoryOpen(false);
  scrollChatToEnd(false);
  renderChatHistory();
  return true;
}

function relativeTime(timestamp) {
  const minutes = Math.round((Date.now() - timestamp) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} h ago`;
  const days = Math.round(hours / 24);
  return days < 7 ? `${days} d ago` : new Date(timestamp).toLocaleDateString();
}

function historyNote(text) {
  const note = document.createElement("p");
  note.className = "helper-text";
  note.textContent = text;
  return note;
}

async function renderChatHistory() {
  const list = $("#chat-history-list");
  if (!list) return;
  let chats = [];
  try {
    chats = await chatStore.list(userId);
  } catch {
    list.replaceChildren(historyNote("This browser cannot store chats (private browsing?)."));
    return;
  }
  list.replaceChildren();
  if (!chats.length) {
    list.append(historyNote("No saved chats yet. Conversations are kept in this browser only."));
    return;
  }
  for (const chat of chats) {
    const row = document.createElement("div");
    row.className = `history-item${chat.id === modelState.chat?.id ? " active" : ""}`;
    const openButton = document.createElement("button");
    openButton.type = "button";
    openButton.className = "history-open";
    const title = document.createElement("strong");
    title.textContent = chat.title || "Untitled chat";
    const meta = document.createElement("span");
    meta.textContent = `${relativeTime(chat.updatedAt)} · ${chat.entries.length} messages`;
    openButton.append(title, meta);
    openButton.addEventListener("click", () => openSavedChat(chat.id));
    const deleteButton = document.createElement("button");
    deleteButton.type = "button";
    deleteButton.className = "icon-button history-delete";
    deleteButton.setAttribute("aria-label", `Delete chat: ${chat.title || "Untitled chat"}`);
    deleteButton.textContent = "✕";
    deleteButton.addEventListener("click", async () => {
      await chatStore.discard(chat.id);
      if (chat.id === modelState.chat?.id) startNewChat();
      renderChatHistory();
    });
    row.append(openButton, deleteButton);
    list.append(row);
  }
}

function setHistoryOpen(open) {
  const panel = $("#history-panel");
  if (!panel) return;
  panel.classList.toggle("open", open);
  const scrim = $("#history-scrim");
  if (scrim) scrim.hidden = !open;
  $$("[data-toggle-history]").forEach(button => button.setAttribute("aria-expanded", String(open)));
  if (open) renderChatHistory();
}

async function completeWithCurrentBest(messages, onDelta = null) {
  const needsVision = conversationHasImage(messages);
  const candidates = selectedBestCandidates().filter(model =>
    !needsVision || modelSupportsImages(model),
  );
  if (!candidates.length) {
    throw new Error(needsVision
      ? "Your conversation includes an image. Select a vision-capable Current Best model to review it."
      : "Select at least one Current Best candidate in the sidebar.");
  }
  const errors = [];
  for (const model of candidates) {
    const billingAcknowledged = model.billing_status === "free"
      ? false
      : confirmModelBilling(model, "Current Best is trying a fallback");
    if (model.billing_status !== "free" && !billingAcknowledged) {
      errors.push(`${model.display_name}: paid/unknown fallback declined`);
      continue;
    }
    try {
      const result = await requestModelCompletion(model, messages, billingAcknowledged, null, onDelta);
      return { result, model };
    } catch (error) {
      if (error.data?.kind === "shared_quota") throw error;
      if (!availabilityFailure(error)) throw error;
      errors.push(`${model.display_name}: ${error.message}`);
    }
  }
  throw new Error(errors.length
    ? `No Current Best candidate answered. ${errors.join(" ")}`
    : "No available candidate passed the billing confirmation.");
}

async function checkBestCandidates() {
  const button = $("#check-best-models");
  const status = $("#best-status");
  const candidates = selectedModels($("#best-candidates")).filter(isTextChatModel);
  if (!candidates.length) {
    updateBestStatus("Select one or more text models to check.");
    return;
  }
  if (candidates.length > MAX_BEST_CANDIDATES) {
    updateBestStatus(`Check at most ${MAX_BEST_CANDIDATES} models at a time.`);
    return;
  }
  button.disabled = true;
  let succeeded = 0;
  let skipped = 0;
  try {
    for (let index = 0; index < candidates.length; index += 1) {
      const model = candidates[index];
      status.textContent = `Checking ${index + 1}/${candidates.length}: ${model.display_name}…`;
      const billingAcknowledged = model.billing_status === "free"
        ? false
        : confirmModelBilling(model, "Speed check");
      if (model.billing_status !== "free" && !billingAcknowledged) {
        skipped += 1;
        continue;
      }
      try {
        await requestModelCompletion(
          model,
          [{ role: "user", content: "Reply only with OK. This is a brief availability and speed check." }],
          billingAcknowledged,
          AVAILABILITY_CHECK_MAX_TOKENS,
        );
        succeeded += 1;
      } catch (error) {
        status.textContent = `${model.display_name}: ${error.message}`;
      }
    }
    updateBestStatus(
      `${succeeded} model${succeeded === 1 ? "" : "s"} checked successfully` +
      `${skipped ? `; ${skipped} paid/unknown check${skipped === 1 ? "" : "s"} skipped` : ""}.`,
    );
    renderCouncilParticipants();
    loadUsage();
  } finally {
    button.disabled = false;
  }
}

// Chat context compression. The full conversation stays in the page, but each
// request carries only the most recent turns within a character budget, older
// turns as a condensed digest, and only the newest image, so the cost of a
// message no longer grows with the length of the chat.
const CHAT_CONTEXT_CHAR_BUDGET = 24000;
const CHAT_MIN_RECENT_MESSAGES = 6;
const CHAT_DIGEST_CHAR_LIMIT = 6000;
const CHAT_IMAGE_SIZE_ESTIMATE = 1500;

function chatMessageText(message) {
  if (typeof message.content === "string") return message.content;
  return (message.content || []).filter(block => block.type === "text").map(block => block.text).join(" ");
}

function chatMessageSize(message) {
  if (typeof message.content === "string") return message.content.length;
  return (message.content || []).reduce((size, block) =>
    size + (block.type === "text" ? String(block.text || "").length : CHAT_IMAGE_SIZE_ESTIMATE), 0);
}

function compactChatHistory(messages) {
  let latestImage = -1;
  messages.forEach((message, index) => {
    if (Array.isArray(message.content) && message.content.some(block => block.type === "image_url")) {
      latestImage = index;
    }
  });
  const cleaned = messages.map((message, index) =>
    Array.isArray(message.content) && index !== latestImage
      ? { role: message.role, content: `${chatMessageText(message)} [earlier image omitted]` }
      : message,
  );
  let used = 0;
  let start = cleaned.length;
  while (start > 0) {
    const size = chatMessageSize(cleaned[start - 1]);
    if (cleaned.length - start >= CHAT_MIN_RECENT_MESSAGES && used + size > CHAT_CONTEXT_CHAR_BUDGET) break;
    used += size;
    start -= 1;
  }
  if (start === 0) return cleaned;
  if (cleaned[start]?.role === "assistant" && start < cleaned.length - 1) start += 1;
  let digest = cleaned.slice(0, start)
    .map(message => `${message.role === "assistant" ? "Assistant" : "User"}: ${shortenCouncilText(chatMessageText(message), 40)}`)
    .join("\n");
  if (digest.length > CHAT_DIGEST_CHAR_LIMIT) digest = `…${digest.slice(-CHAT_DIGEST_CHAR_LIMIT)}`;
  const recent = cleaned.slice(start);
  return [
    { role: "user", content: `Condensed summary of our earlier conversation, for context:\n${digest}` },
    { role: "assistant", content: "Understood. I'll use that context." },
    ...recent,
  ];
}

// Adaptive Council: answer → review (skipped when answers already agree) →
// one synthesis by the most central peer → short ratification votes (skipped
// when every peer already agreed). Later rounds see model-written KEY digests
// instead of truncated transcripts, so each prompt stays small and complete.
const COUNCIL_ROUNDS = [
  { key: "answer", title: "01 · Independent answers" },
  { key: "review", title: "02 · Peer review & revision" },
  { key: "synthesis", title: "03 · Synthesis" },
  { key: "ratify", title: "04 · Ratification" },
];
const COUNCIL_STOPWORDS = new Set((
  "about after also and are because been but can could does for from had has have how into its may " +
  "might more most must not only other over should than that the their them then there these they " +
  "this those through very was were what when where which while who will with would you your"
).split(" "));

function shortenCouncilText(content, maxWords) {
  const words = String(content || "").trim().split(/\s+/).filter(Boolean);
  return words.length > maxWords ? `${words.slice(0, maxWords).join(" ")}…` : words.join(" ");
}

function councilTerms(text) {
  const words = String(text || "").toLowerCase().match(/[\p{L}\p{N}]+/gu) || [];
  return new Set(words.filter(word => word.length > 2 && !COUNCIL_STOPWORDS.has(word)));
}

function councilSimilarity(leftText, rightText) {
  const left = councilTerms(leftText);
  const right = councilTerms(rightText);
  if (!left.size || !right.size) return 0;
  let shared = 0;
  for (const term of left) if (right.has(term)) shared += 1;
  return shared / (left.size + right.size - shared);
}

function parseCouncilReply(content) {
  const text = String(content || "").trim();
  const keyMatch = text.match(/^[\s*_#>-]*KEY[\s*_]*:\s*(.+)$/im);
  const agreeMatch = text.match(/^[\s*_#>-]*AGREE[\s*_]*:\s*\**\s*(yes|no)\b/im);
  const body = text.replace(/^[\s*_#>-]*(KEY|AGREE)[\s*_]*:.*$/gim, "").trim() || text;
  return {
    body,
    key: shortenCouncilText(keyMatch ? keyMatch[1].replace(/\*+/g, "") : body, keyMatch ? 40 : 30),
    agree: agreeMatch ? agreeMatch[1].toLowerCase() === "yes" : null,
  };
}

function parseCouncilRatification(content) {
  const text = String(content || "").trim();
  if (/^\W*ENDORSE\b/i.test(text)) return { body: text, endorse: true, note: "" };
  const objection = text.match(/OBJECT\W*([\s\S]*)/i);
  if (objection) return { body: text, endorse: false, note: shortenCouncilText(objection[1], 30) };
  return { body: text, endorse: null, note: "" };
}

function councilEntry(transcript, roundKey, modelId) {
  return transcript[roundKey].find(entry => entry.model.id === modelId);
}

function councilPosition(transcript, modelId) {
  return councilEntry(transcript, "review", modelId) || councilEntry(transcript, "answer", modelId);
}

function councilPeerLabel(index) {
  return `Peer ${String.fromCharCode(65 + index)}`;
}

function councilAnswersAgree(transcript, active) {
  if (active.length < 2) return true;
  const keys = active.map(model => councilEntry(transcript, "answer", model.id)?.key);
  if (keys.some(key => !key)) return false;
  for (let left = 0; left < keys.length; left += 1) {
    for (let right = left + 1; right < keys.length; right += 1) {
      if (councilSimilarity(keys[left], keys[right]) < COUNCIL_AGREEMENT_THRESHOLD) return false;
    }
  }
  return true;
}

function councilReviewsAgree(transcript, active) {
  return active.every(model => councilEntry(transcript, "review", model.id)?.agree === true);
}

// The synthesiser is the medoid: the peer whose final position is closest to
// everyone else's, so no outside judge or extra selection call is needed.
function councilMedoid(transcript, active) {
  let best = active[0];
  let bestScore = -1;
  for (const model of active) {
    const key = councilPosition(transcript, model.id)?.key;
    if (!key) continue;
    const others = active
      .filter(other => other.id !== model.id)
      .map(other => councilPosition(transcript, other.id)?.key)
      .filter(Boolean);
    const score = others.length
      ? others.reduce((sum, otherKey) => sum + councilSimilarity(key, otherKey), 0) / others.length
      : 0;
    if (score > bestScore) {
      best = model;
      bestScore = score;
    }
  }
  return best;
}

function councilRatifiers(transcript, active) {
  const synthesis = transcript.synthesis[0];
  if (!synthesis || transcript.meta.reviewSkipped || councilReviewsAgree(transcript, active)) return [];
  return active.filter(model => model.id !== synthesis.model.id);
}

// Which participants still owe a turn in this round. Decisions that skip work
// are recorded in transcript.meta so a paused Council resumes consistently.
function councilRoundPlan(roundKey, transcript, active) {
  const meta = transcript.meta;
  if (roundKey === "answer") return active;
  if (roundKey === "review") {
    if (meta.reviewSkipped === undefined) meta.reviewSkipped = councilAnswersAgree(transcript, active);
    return meta.reviewSkipped ? [] : active;
  }
  if (roundKey === "synthesis") {
    if (transcript.synthesis.length) return [];
    let synthesiser = active.find(model => model.id === meta.synthesizerId);
    if (!synthesiser) {
      synthesiser = councilMedoid(transcript, active);
      meta.synthesizerId = synthesiser.id;
    }
    return [synthesiser];
  }
  return councilRatifiers(transcript, active);
}

function councilPlannedTotal(transcript, active) {
  const count = active.length;
  const review = transcript.meta.reviewSkipped === true ? 0 : count;
  const reviewsDone = active.every(model => councilEntry(transcript, "review", model.id));
  const ratify = transcript.meta.reviewSkipped === true ||
    (reviewsDone && councilReviewsAgree(transcript, active)) ? 0 : Math.max(count - 1, 0);
  return count + review + 1 + ratify;
}

function councilCompletedCount(transcript, active) {
  const activeIds = new Set(active.map(model => model.id));
  return ["answer", "review", "ratify"].reduce((sum, key) =>
    sum + transcript[key].filter(entry => activeIds.has(entry.model.id)).length,
  transcript.synthesis.length);
}

function councilMessages(roundKey, prompt, participant, transcript, active) {
  const peers = active.filter(model => model.id !== participant.id);
  const header = `You are one of ${active.length} peers on an AI Council with no external judge. Be concise and concrete.`;
  let question = prompt;
  let context = "";
  let task;
  if (roundKey === "answer") {
    task = 'Answer in at most 120 words. End with one line: "KEY: <your core claims in at most 25 words>".';
  } else if (roundKey === "review") {
    const own = councilEntry(transcript, "answer", participant.id);
    const peerKeys = peers.map((model, index) =>
      `${councilPeerLabel(index)}: ${councilEntry(transcript, "answer", model.id)?.key || "(no answer)"}`,
    ).join("\n");
    context = `Your earlier answer:\n${own?.body || "(none)"}\n\nPeers' key claims:\n${peerKeys}`;
    task = "In one sentence, name the most important error or gap in the peers' claims or your own. " +
      "Then give your revised final answer in at most 100 words. End with two lines: " +
      '"KEY: <revised core claims, at most 25 words>" and "AGREE: yes" if your position now matches ' +
      'the peers in substance, otherwise "AGREE: no".';
  } else if (roundKey === "synthesis") {
    const positions = active.map((model, index) => {
      const position = councilPosition(transcript, model.id);
      const stance = position?.agree === false ? " (still disagrees)" : "";
      return `${councilPeerLabel(index)}${stance}:\n${position?.body || "(no answer)"}`;
    }).join("\n\n");
    context = `Peers' final positions:\n${positions}`;
    task = "Write the Council's final answer in at most 160 words. Merge the strongest supported points, " +
      "resolve conflicts on the evidence, and briefly state any remaining uncertainty. " +
      "Do not mention peers or the Council process.";
  } else {
    question = shortenCouncilText(prompt, 60);
    context = `Your position: ${councilPosition(transcript, participant.id)?.key || "(none)"}\n\n` +
      `Proposed final answer:\n${transcript.synthesis[0]?.body || ""}`;
    task = 'If the proposed final answer is acceptable, reply exactly "ENDORSE". If it contains an error ' +
      'or omits something essential, reply "OBJECT: <reason in at most 20 words>". Nothing else.';
  }
  return [{
    role: "user",
    content: `${header}\n\nQuestion:\n${question}\n\n${context ? `${context}\n\n` : ""}Task: ${task}`,
  }];
}

function councilOutcome(transcript, active) {
  const synthesis = transcript.synthesis[0];
  if (!synthesis) return null;
  const ratifiers = councilRatifiers(transcript, active);
  const ballots = ratifiers.map(model => councilEntry(transcript, "ratify", model.id)).filter(Boolean);
  return {
    synthesis,
    ratifierCount: ratifiers.length,
    complete: ballots.length === ratifiers.length,
    endorsements: ballots.filter(ballot => ballot.endorse === true).length,
    objections: ballots.filter(ballot => ballot.endorse === false),
    abstentions: ballots.filter(ballot => ballot.endorse === null).length,
  };
}

function councilOutcomeLabel(outcome, transcript) {
  if (outcome.ratifierCount === 0) {
    return transcript.meta.reviewSkipped
      ? "Unanimous · answers agreed from the start, review and ratification skipped"
      : "Unanimous · every peer agreed after review, ratification skipped";
  }
  if (!outcome.objections.length && !outcome.abstentions) {
    return outcome.ratifierCount === 1
      ? "Endorsed by the other peer"
      : `Endorsed by all ${outcome.ratifierCount} other peers`;
  }
  const parts = [`${outcome.endorsements}/${outcome.ratifierCount} endorsed`];
  if (outcome.objections.length) {
    parts.push(`${outcome.objections.length} objection${outcome.objections.length === 1 ? "" : "s"}`);
  }
  if (outcome.abstentions) parts.push(`${outcome.abstentions} unclear`);
  return parts.join(" · ");
}

function councilBubble(className, speakerText, labelText, bodyText, noteText = "") {
  const bubble = document.createElement("article");
  bubble.className = `council-chat-bubble ${className}`;
  const header = document.createElement("div");
  header.className = "council-chat-header";
  const speaker = document.createElement("strong");
  speaker.textContent = speakerText;
  const label = document.createElement("small");
  label.textContent = labelText;
  header.append(speaker, label);
  const content = document.createElement("p");
  content.className = "council-chat-content";
  content.textContent = bodyText;
  bubble.append(header, content);
  if (noteText) {
    const note = document.createElement("p");
    note.className = "helper-text";
    note.textContent = noteText;
    bubble.append(note);
  }
  return bubble;
}

function renderCouncilResults(transcript, active, promptText) {
  const root = $("#council-results");
  const councilView = $("#council-view");
  const followLatest = councilView.scrollHeight - councilView.scrollTop - councilView.clientHeight < 120;
  root.replaceChildren();
  const outcome = councilOutcome(transcript, active);
  const finished = outcome?.complete;
  if (finished) {
    const section = document.createElement("section");
    section.className = "round-card council-consensus";
    const status = document.createElement("p");
    status.className = "eyebrow council-consensus-winner";
    status.textContent = councilOutcomeLabel(outcome, transcript);
    const heading = document.createElement("h3");
    heading.textContent = "Final Council answer";
    const result = document.createElement("p");
    result.className = "council-consensus-result";
    result.textContent = outcome.synthesis.body;
    const tally = document.createElement("p");
    tally.className = "council-consensus-tally";
    tally.textContent = `Synthesised by ${outcome.synthesis.model.provider_name} · ` +
      `${outcome.synthesis.model.display_name}, the peer whose position was closest to the others.` +
      outcome.objections.map(ballot => `\nObjection from ${ballot.model.display_name}: ${ballot.note}`).join("");
    section.append(status, heading, result, tally);
    root.append(section);
  }
  const timeline = document.createElement("section");
  timeline.className = "council-chat-timeline";
  if (promptText) {
    timeline.append(councilBubble("council-chat-bubble-user", "You", "Council question", promptText));
  }
  for (const round of COUNCIL_ROUNDS) {
    const entries = transcript[round.key];
    if (round.key === "review" && transcript.meta.reviewSkipped && transcript.answer.length) {
      const skipped = document.createElement("p");
      skipped.className = "council-chat-divider";
      skipped.textContent = `${round.title} · skipped, the independent answers already agreed`;
      timeline.append(skipped);
      continue;
    }
    if (!entries.length) continue;
    const divider = document.createElement("p");
    divider.className = "council-chat-divider";
    divider.textContent = round.title;
    timeline.append(divider);
    for (const entry of entries) {
      const participantIndex = Math.max(
        modelState.models.findIndex(model => model.id === entry.model.id),
        0,
      );
      let body = entry.body;
      let note = entry.key && round.key !== "synthesis" ? `Key: ${entry.key}` : "";
      if (round.key === "ratify") {
        body = entry.endorse === true ? "Endorsed the proposed answer"
          : entry.endorse === false ? `Objected: ${entry.note}`
            : "Unclear reply (counted as neither endorsement nor objection)";
        note = "";
      }
      if (round.key === "review" && entry.agree !== null) {
        note += `${note ? " · " : ""}${entry.agree ? "Agrees with peers" : "Still disagrees"}`;
      }
      timeline.append(councilBubble(
        `council-chat-bubble-${participantIndex % 5}`,
        `${entry.model.provider_name} · ${entry.model.display_name}`,
        round.title,
        body,
        note,
      ));
    }
  }
  if (finished) {
    const decisionDivider = document.createElement("p");
    decisionDivider.className = "council-chat-divider";
    decisionDivider.textContent = "Council decision";
    timeline.append(decisionDivider, councilBubble(
      "council-chat-bubble-final",
      "Council · Final answer",
      councilOutcomeLabel(outcome, transcript),
      outcome.synthesis.body,
    ));
  }
  if (timeline.childElementCount) root.append(timeline);
  if (followLatest) councilView.scrollTop = councilView.scrollHeight;
}

function updateCouncilProgress(round, transcript, active, statusText) {
  const completed = councilCompletedCount(transcript, active);
  const total = Math.max(councilPlannedTotal(transcript, active), completed);
  $("#council-progress-label").textContent = round.title;
  $("#council-progress-count").textContent = `${completed}/${total} responses`;
  $("#council-progress-bar").style.width = `${total ? Math.round((completed / total) * 100) : 0}%`;
  $("#council-status").textContent = statusText;
}

async function runWithConcurrency(items, limit, worker) {
  const queue = [...items];
  const runners = Array.from({ length: Math.min(limit, queue.length) }, async () => {
    while (queue.length) await worker(queue.shift());
  });
  await Promise.all(runners);
}

function replacementOptionsHelp() {
  let help = $("#replacement-options-help");
  if (!help) {
    help = document.createElement("p");
    help.id = "replacement-options-help";
    help.className = "helper-text";
    $("#replacement-message").parentElement.append(help);
  }
  return help;
}

function populateReplacementTestCandidates(failure) {
  const select = $("#replacement-candidate");
  const usedIds = new Set(failure.participants
    .map(model => model.id)
    .concat(failure.failedModel.id));
  const candidates = modelState.models
    .filter(isTextChatModel)
    .filter(model => !usedIds.has(model.id))
    .filter(model => !recentModelCheck(model)?.available)
    .filter(model => modelCooldownRemaining(model) === 0)
    .sort((left, right) => modelLabel(left).localeCompare(modelLabel(right)));
  select.replaceChildren();
  const placeholder = new Option(
    candidates.length ? "Choose a model to test…" : "No untested models available",
    "",
  );
  placeholder.disabled = true;
  placeholder.selected = true;
  select.add(placeholder);
  for (const model of candidates) select.add(new Option(modelLabel(model), model.id));
  select.disabled = candidates.length === 0 || modelState.councilCheckRunning;
  $("#test-replacement-model").disabled = candidates.length === 0 || modelState.councilCheckRunning;
  $("#replacement-test-status").textContent = candidates.length
    ? "Testing sends one short availability request. Paid/unknown models require confirmation."
    : "No untested alternatives are available. Add/enable a text model or wait for a cooldown, then reload the workspace.";
}

function populateReplacementOptions(failure) {
  const select = $("#replacement-model");
  const usedIds = new Set(failure.participants
    .filter(model => model.id !== failure.failedModel.id)
    .map(model => model.id));
  const options = verifiedCouncilModels().filter(model =>
    !usedIds.has(model.id) && model.id !== failure.failedModel.id,
  );
  select.replaceChildren();
  const placeholder = new Option(
    options.length ? "Choose an available replacement…" : "No other verified models available",
    "",
  );
  placeholder.disabled = true;
  placeholder.selected = true;
  select.add(placeholder);
  for (const model of options) select.add(new Option(modelLabel(model), model.id));
  select.disabled = options.length === 0;
  replacementOptionsHelp().textContent = options.length
    ? "Choose a recently successful text model that isn’t already in this Council."
    : "Choose an untested model below and run one short test. If it passes, it will be selected here; otherwise continue without the failed model.";
  $("#replace-and-continue").disabled = options.length === 0;
  const testTools = $("#replacement-test-tools");
  if (testTools) {
    testTools.hidden = options.length > 0;
    if (!options.length) populateReplacementTestCandidates(failure);
  }
}

function showCouncilFailure(failure) {
  modelState.councilFailure = failure;
  $("#council-replacement").hidden = false;
  const canReplace = failure.errorKind !== "shared_quota";
  $('label[for="replacement-model"]').hidden = !canReplace;
  $("#replacement-model").hidden = !canReplace;
  $("#replace-and-continue").hidden = !canReplace;
  replacementOptionsHelp().hidden = !canReplace;
  const canContinue = failure.participants.some(model =>
    model.id !== failure.failedModel.id &&
    !failure.skipModelIds.includes(model.id) &&
    (failure.errorKind !== "shared_quota" || model.source !== "shared"),
  );
  $("#continue-without-failed").hidden = false;
  $("#continue-without-failed").disabled = !canContinue;
  $("#replacement-heading").textContent =
    `${failure.failedModel.provider_name} / ${failure.failedModel.display_name} failed during ${failure.round.title}.`;
  $("#replacement-message").textContent = canReplace
    ? `${failure.error}. Completed answers are kept. You can continue without this model, or replace it and continue; ` +
      "only the replacement's missing turns will be requested."
    : `${failure.error} Completed answers are kept. Replacing or restarting would not clear the shared request limit. ` +
      "Continue without this model if the remaining participants use personal providers, or keep the partial results.";
  if (canReplace) populateReplacementOptions(failure);
}

function newCouncilTranscript() {
  return { ...Object.fromEntries(COUNCIL_ROUNDS.map(round => [round.key, []])), meta: {} };
}

async function confirmCouncilParticipants(participants, approvedIds = new Set()) {
  const approved = new Set(approvedIds);
  for (const model of participants) {
    if (model.billing_status === "free" || approved.has(model.id)) continue;
    if (!confirmModelBilling(model, "Council may send this participant up to 3 short requests")) {
      return null;
    }
    approved.add(model.id);
  }
  return approved;
}

// Runs every round in order. Turns already in the transcript are never
// repeated, so resuming after a failure (or with a replacement model) only
// requests what is missing; a replacement catches up on earlier rounds first.
async function runCouncil(prompt, participants, existingApprovals = new Set(), resume = null) {
  const transcript = resume?.transcript || newCouncilTranscript();
  transcript.meta ||= {};
  const skippedModelIds = new Set(resume?.skipModelIds || []);
  const active = participants.filter(model => !skippedModelIds.has(model.id));
  const approved = await confirmCouncilParticipants(active, existingApprovals);
  if (!approved) {
    const progress = $("#council-progress");
    progress.hidden = false;
    $("#council-status").textContent = "Council cancelled before starting; no provider requests were sent.";
    progress.scrollIntoView({ block: "nearest" });
    return;
  }
  const progress = $("#council-progress");
  const startButton = $("#run-council");
  const councilSetup = $("#council-setup");
  if (councilSetup) councilSetup.open = false;
  modelState.councilRunning = true;
  startButton.disabled = true;
  $("#council-replacement").hidden = true;
  modelState.councilFailure = null;
  progress.hidden = false;
  $("#council-progress-bar").style.width = "0%";
  renderCouncilResults(transcript, active, prompt);
  updateParticipantCount();
  const requestTurn = async (round, participant) => {
    let result;
    for (let attempt = 0; ; attempt += 1) {
      try {
        result = await requestModelCompletion(
          participant,
          councilMessages(round.key, prompt, participant, transcript, active),
          approved.has(participant.id),
          COUNCIL_MAX_TOKENS[round.key],
        );
        break;
      } catch (error) {
        // A per-minute limit clears quickly: wait it out instead of pausing
        // the whole Council. (The server already absorbs waits up to ~20s.)
        const wait = Number(error.data?.retry_after_seconds);
        const limited = ["provider_rate_limit", "personal_provider_rate_limit"].includes(error.data?.kind);
        if (!limited || attempt >= 2 || !(wait > 0 && wait <= COUNCIL_RATE_LIMIT_WAIT_SECONDS)) throw error;
        updateCouncilProgress(
          round, transcript, active,
          `${participant.display_name} hit its rate limit; retrying in ${Math.ceil(wait)}s`,
        );
        await new Promise(resolve => setTimeout(resolve, Math.ceil(wait) * 1000 + 250));
      }
    }
    const content = String(result.content || "").trim();
    if (!content) {
      saveModelCheck(participant, 0, false);
      throw new Error("The model returned an empty response.");
    }
    const parsed = round.key === "ratify" ? parseCouncilRatification(content) : parseCouncilReply(content);
    transcript[round.key].push({ model: participant, content, ...parsed });
    renderCouncilResults(transcript, active, prompt);
    updateCouncilProgress(round, transcript, active, `${participant.display_name} completed`);
  };
  try {
    for (const round of COUNCIL_ROUNDS) {
      const pending = councilRoundPlan(round.key, transcript, active)
        .filter(model => !councilEntry(transcript, round.key, model.id));
      if (!pending.length) continue;
      updateCouncilProgress(
        round, transcript, active,
        `Waiting for ${pending.map(model => model.display_name).join(", ")}`,
      );
      const failures = [];
      await runWithConcurrency(pending, COUNCIL_CONCURRENCY, async participant => {
        try {
          await requestTurn(round, participant);
        } catch (error) {
          failures.push({ error, participant });
        }
      });
      if (failures.length) {
        const [{ error, participant }] = failures;
        showCouncilFailure({
          prompt,
          participants,
          transcript,
          failedModel: participant,
          round,
          error: error.message,
          errorKind: error.data?.kind,
          approvedIds: approved,
          skipModelIds: [...skippedModelIds],
        });
        renderCouncilParticipants();
        $("#council-status").textContent =
          "Council paused. Existing answers are preserved; completed turns will not be repeated.";
        $("#council-view").scrollTop = $("#council-view").scrollHeight;
        loadUsage();
        return;
      }
    }
    const saved = active.length * 6 - councilCompletedCount(transcript, active);
    $("#council-status").textContent =
      `Council complete in ${councilCompletedCount(transcript, active)} requests` +
      `${saved > 0 ? ` (${saved} fewer than a fixed six-round debate)` : ""}. No external judge was used.`;
    $("#council-progress-bar").style.width = "100%";
    loadUsage();
  } finally {
    modelState.councilRunning = false;
    startButton.disabled = selectedCouncilModels().length < 2;
  }
}

async function replaceCouncilFailureAndContinue() {
  const failure = modelState.councilFailure;
  const replacement = modelState.models.find(model => model.id === $("#replacement-model").value);
  if (!failure || !replacement) return;
  if (!confirm(
    "Previously completed turns will be kept. The replacement will only be asked for its missing Council turns. " +
    "Your provider may still apply quotas or charges. Continue?",
  )) return;
  const participants = failure.participants.map(model =>
    model.id === failure.failedModel.id ? replacement : model,
  );
  const approvals = new Set(failure.approvedIds);
  if (replacement.billing_status !== "free" &&
      !confirmModelBilling(replacement, "Council replacement")) return;
  if (replacement.billing_status !== "free") approvals.add(replacement.id);
  await runCouncil(failure.prompt, participants, approvals, {
    transcript: failure.transcript,
    skipModelIds: failure.skipModelIds,
  });
}

async function testReplacementCandidate() {
  const failure = modelState.councilFailure;
  const model = modelState.models.find(candidate =>
    candidate.id === $("#replacement-candidate").value,
  );
  const status = $("#replacement-test-status");
  const button = $("#test-replacement-model");
  if (!failure || !model || modelState.councilRunning || modelState.councilCheckRunning) return;
  const billingAcknowledged = model.billing_status === "free"
    ? false
    : confirmModelBilling(model, "Replacement model test");
  if (model.billing_status !== "free" && !billingAcknowledged) {
    status.textContent = "Test cancelled; no request was sent.";
    return;
  }
  modelState.councilCheckRunning = true;
  button.disabled = true;
  status.textContent = `Testing ${model.display_name} with one short availability request…`;
  updateParticipantCount();
  let resultMessage = "";
  try {
    await requestModelCompletion(
      model,
      [{ role: "user", content: "Reply only with OK. Brief availability verification for Council replacement." }],
      billingAcknowledged,
      16,
    );
    populateReplacementOptions(failure);
    const replacement = $("#replacement-model");
    if ([...replacement.options].some(option => option.value === model.id)) {
      replacement.value = model.id;
      replacementOptionsHelp().textContent =
        `${model.display_name} passed the test and is selected. Choose Replace and continue to use it.`;
    }
    resultMessage = `${model.display_name} passed and is ready to replace the failed model.`;
  } catch (error) {
    populateReplacementOptions(failure);
    resultMessage = `${model.display_name} test failed: ${error.message}`;
  } finally {
    modelState.councilCheckRunning = false;
    updateParticipantCount();
    populateReplacementTestCandidates(failure);
    if (resultMessage) status.textContent = resultMessage;
    loadUsage();
  }
}

async function continueCouncilWithoutFailure() {
  const failure = modelState.councilFailure;
  if (!failure) return;
  const skippedModelIds = new Set(failure.skipModelIds);
  skippedModelIds.add(failure.failedModel.id);
  if (failure.errorKind === "shared_quota") {
    failure.participants
      .filter(model => model.source === "shared")
      .forEach(model => skippedModelIds.add(model.id));
  }
  await runCouncil(failure.prompt, failure.participants, new Set(failure.approvedIds), {
    transcript: failure.transcript,
    skipModelIds: [...skippedModelIds],
  });
}

async function loadMediaModels(type) {
  const select = $("#media-model-select");
  if (!select) return;
  select.replaceChildren(new Option("Loading models…", ""));
  try {
    const result = await api("/api/media/models");
    const models = (result.models || []).filter(model => model.type === type);
    select.replaceChildren();
    for (const model of models) {
      const option = new Option(
        `${model.provider_name} / ${model.display_name} [${model.billing_status}]`,
        model.id,
      );
      option.dataset.billing = model.billing_status;
      option.dataset.source = model.source;
      select.add(option);
    }
    if (!models.length) {
      select.add(new Option(`No ${type} models available on the shared plan`, ""));
      const status = $("#media-status");
      status.replaceChildren(
        `No ${type} models are available to your account yet. Add your own key (Cloudflare Workers AI and Gemini have free tiers) under `,
        Object.assign(document.createElement("a"), { href: "/providers", textContent: "My providers" }),
        ", then come back here.",
      );
    }
    updateMediaBillingNote();
  } catch (error) {
    select.replaceChildren(new Option("Could not load media models", ""));
    $("#media-status").textContent = `Could not load media models: ${error.message}`;
  }
}

function updateMediaBillingNote() {
  const option = $("#media-model-select")?.selectedOptions[0];
  const billing = option?.dataset.billing;
  const model = { source: option?.dataset.source, billing_status: billing };
  $("#media-billing-note").textContent = isAppProvidedPaidModel(model)
    ? "This paid or unknown-priced model uses an app-owned key and is reserved for the app owner."
    : billing && billing !== "free"
      ? `This model is classified ${billing}; generation may incur charges and requires confirmation.`
      : billing === "free"
        ? "Classified free; provider quotas and terms still apply."
        : "";
}

function appendGeneratedImage(imageSource, prompt, modelName, { persist = true } = {}) {
  const messages = $("#chat-messages");
  const message = document.createElement("article");
  message.className = "chat-message assistant generated-media-message";
  const detail = document.createElement("small");
  detail.className = "message-detail";
  detail.textContent = `Generated image · ${modelName}`;
  const image = document.createElement("img");
  image.className = "generated-image";
  image.alt = prompt ? `Generated image for: ${prompt}` : "Generated image";
  image.src = imageSource;
  image.loading = "lazy";
  const fullSize = document.createElement("a");
  fullSize.className = "generated-image-link";
  fullSize.href = image.src;
  fullSize.target = "_blank";
  fullSize.rel = "noopener";
  fullSize.setAttribute("aria-label", "Open generated image at full size in a new tab");
  fullSize.append(image);
  message.append(detail, fullSize);
  messages.append(message);
  scrollChatToEnd(false);
  if (persist) recordChatEntry({ kind: "image", role: "assistant", src: imageSource, prompt, modelName });
}

function renderMediaResult(result) {
  const output = $("#media-output");
  output.replaceChildren();
  if (result.media_type === "image" && result.data) {
    const prompt = result.prompt || "";
    const modelName = result.model_name || "Image model";
    const imageSource = `data:${result.mime_type || "image/png"};base64,${result.data}`;
    modelState.conversation.push({
      role: "user",
      content: [
        {
          type: "text",
          text: `Generated image for this prompt: ${prompt || "No prompt recorded"}. Use the image as context for follow-up questions.`,
        },
        { type: "image_url", image_url: { url: imageSource } },
      ],
    });
    appendChatMessage("user", prompt || "Generate an image");
    appendGeneratedImage(imageSource, prompt, modelName);
    activateWorkspaceMode("chat");
  } else if (result.media_type === "video") {
    const video = document.createElement("video");
    video.controls = true;
    video.preload = "metadata";
    video.src = result.url || `data:${result.mime_type || "video/mp4"};base64,${result.data}`;
    output.append(video);
  }
}

async function pollMediaJob(jobId, metadata = {}) {
  const status = $("#media-status");
  const checkButton = $("#check-media-job");
  checkButton.hidden = true;
  for (let attempt = 0; attempt < 120; attempt += 1) {
    await new Promise(resolve => setTimeout(resolve, 3000));
    try {
      const result = await api(`/api/media/jobs/${encodeURIComponent(jobId)}`);
      if (result.status === "completed") {
        renderMediaResult({
          ...result,
          prompt: metadata.prompt || result.prompt || "",
          model_name: metadata.modelName || result.model_name || "",
        });
        status.textContent = "Generation complete.";
        loadUsage();
        return;
      }
      if (result.status === "failed") {
        status.textContent = `Generation failed: ${result.error || "Video generation failed."}`;
        return;
      }
    } catch (error) {
      status.textContent = `Status check failed: ${error.message}`;
      checkButton.dataset.jobId = jobId;
      checkButton.hidden = false;
      return;
    }
  }
  status.textContent = "Still processing. Check again in a moment.";
  checkButton.dataset.jobId = jobId;
  checkButton.dataset.prompt = metadata.prompt || "";
  checkButton.dataset.modelName = metadata.modelName || "";
  checkButton.hidden = false;
}

function activateWorkspaceMode(mode) {
  const view = mode === "image" || mode === "video" ? "media" : mode;
  $$("[data-mode]").forEach(button => {
    const active = button.dataset.mode === mode;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  });
  $$("[data-mode-view]").forEach(item => {
    item.hidden = item.dataset.modeView !== view;
  });
  if (view === "media") {
    $("#media-status").textContent = "";
    $("#media-output").replaceChildren();
    loadMediaModels(mode);
  }
}

document.addEventListener("DOMContentLoaded", () => {
  $$("[data-open-provider-dialog]").forEach(button => button.addEventListener("click", openProviderDialog));
  $$("[data-close-provider-dialog]").forEach(button => button.addEventListener("click", closeProviderDialog));
  const form = $("#provider-form");
  if (form) {
    form.addEventListener("submit", saveProvider);
    $("#test-provider-before-save").addEventListener("click", testProviderBeforeSave);
  }

  $$("[data-test-provider]").forEach(button => button.addEventListener("click", async () => {
    try {
      const result = await api(`/api/providers/${button.dataset.testProvider}/test`, { method: "POST" });
      alert(result.ok ? "Connection successful" : `Connection failed: ${result.error}`);
    } catch (error) { alert(error.message); }
  }));
  $$("[data-refresh-provider]").forEach(button => button.addEventListener("click", async () => {
    try {
      const result = await api(`/api/providers/${button.dataset.refreshProvider}/models/refresh`, { method: "POST" });
      alert(`${result.models.length} models found`);
      location.reload();
    } catch (error) { alert(error.message); }
  }));
  $$("[data-enable-provider]").forEach(button => button.addEventListener("click", async () => {
    const needsAcknowledgement = button.dataset.billingStatus !== "free";
    if (needsAcknowledgement && !confirm(`This provider is classified as ${button.dataset.billingStatus}. Your API key may incur charges. Enable it?`)) return;
    try {
      await api(`/api/providers/${button.dataset.enableProvider}/enable`, {
        method: "POST",
        body: JSON.stringify({ billing_acknowledged: needsAcknowledgement }),
      });
      location.reload();
    }
    catch (error) { alert(error.message); }
  }));
  $$("[data-disable-provider]").forEach(button => button.addEventListener("click", async () => {
    await api(`/api/providers/${button.dataset.disableProvider}/disable`, { method: "POST" });
    location.reload();
  }));
  $$("[data-delete-provider]").forEach(button => button.addEventListener("click", async () => {
    if (!confirm("Delete this provider and its usage records?")) return;
    await api(`/api/providers/${button.dataset.deleteProvider}`, { method: "DELETE" });
    location.reload();
  }));
  const modelFilter = $("#model-filter");
  if (modelFilter) modelFilter.addEventListener("change", renderModelOptions);
  loadModels();
  loadUsage();
  // Re-render quota countdowns locally; no extra requests.
  if ($("#model-limits")) setInterval(() => { if (!document.hidden) renderLimitsPanel(); }, 15000);
  const modelSelect = $("#model-select");
  if (modelSelect) modelSelect.addEventListener("change", () => {
    savePreference("model-selection", modelSelect.value);
  });
  const allowPaidFallback = $("#allow-paid-fallback");
  if (allowPaidFallback) {
    allowPaidFallback.checked = readPreference("allow-paid-fallback", true);
    allowPaidFallback.addEventListener("change", () => {
      savePreference("allow-paid-fallback", allowPaidFallback.checked);
      updateBestStatus();
    });
  }
  const bestCandidates = $("#best-candidates");
  if (bestCandidates) bestCandidates.addEventListener("change", () => {
    const selectedOptions = [...bestCandidates.selectedOptions];
    if (selectedOptions.length > MAX_BEST_CANDIDATES) {
      selectedOptions.slice(MAX_BEST_CANDIDATES).forEach(option => { option.selected = false; });
      updateBestStatus(`Choose at most ${MAX_BEST_CANDIDATES} candidates at a time.`);
    }
    savePreference("best-candidates", [...bestCandidates.selectedOptions].map(option => option.value));
    updateBestStatus();
  });
  const councilOptions = $("#council-model-options");
  if (councilOptions) councilOptions.addEventListener("change", event => {
    const checkbox = event.target.closest("input[data-council-model]");
    if (!checkbox) return;
    const selected = $$("#council-model-options input:checked");
    const status = $("#council-picker-status");
    if (selected.length > MAX_BEST_CANDIDATES) {
      checkbox.checked = false;
      if (status) status.textContent = `Choose at most ${MAX_BEST_CANDIDATES} Council participants.`;
    } else if (status) {
      status.textContent = "";
    }
    savePreference("council-participants", selectedCouncilModels().map(model => model.id));
    updateCouncilSelectionDisplay();
    updateParticipantCount();
  });
  if (councilOptions) councilOptions.addEventListener("click", async event => {
    const button = event.target.closest("button[data-council-model-test]");
    if (!button || modelState.councilRunning || modelState.councilCheckRunning) return;
    const model = modelState.models.find(candidate => candidate.id === button.dataset.councilModelTest);
    if (!model) return;
    const billingAcknowledged = model.billing_status === "free"
      ? false
      : confirmModelBilling(model, "Council availability check");
    if (model.billing_status !== "free" && !billingAcknowledged) return;

    modelState.councilCheckRunning = true;
    button.disabled = true;
    $("#council-picker-status").textContent = `Testing ${model.display_name}…`;
    updateParticipantCount();
    try {
      await requestModelCompletion(
        model,
        [{ role: "user", content: "Reply only with OK. This is a brief availability check for Council." }],
        billingAcknowledged,
      );
      const savedSelection = readPreference("council-participants", []);
      const selectedIds = Array.isArray(savedSelection) ? savedSelection : [];
      if (selectedIds.length < MAX_BEST_CANDIDATES && !selectedIds.includes(model.id)) {
        selectedIds.push(model.id);
        savePreference("council-participants", selectedIds);
      }
      $("#council-picker-status").textContent = selectedIds.includes(model.id)
        ? `${model.display_name} passed the check and was added to Council.`
        : `${model.display_name} passed; the eight-model limit is full, so select it after removing another participant.`;
    } catch (error) {
      const rateLimited = [
        "provider_rate_limit",
        "personal_provider_rate_limit",
      ].includes(error.data?.kind);
      const retryAfter = Number(error.data?.retry_after_seconds);
      const retrySeconds = Number.isFinite(retryAfter) && retryAfter > 0
        ? Math.ceil(retryAfter)
        : MODEL_FAILURE_TTL_MS / 1000;
      $("#council-picker-status").textContent = rateLimited
        ? `${model.display_name} was rate-limited; retry in about ${retrySeconds}s. Other models remain eligible.`
        : `${model.display_name} check failed: ${error.message}`;
    } finally {
      modelState.councilCheckRunning = false;
      renderCouncilParticipants();
      if (modelState.councilFailure && modelState.councilFailure.errorKind !== "shared_quota") {
        populateReplacementOptions(modelState.councilFailure);
      }
      loadUsage();
    }
  });
  $("#council-model-search")?.addEventListener("input", filterCouncilModels);
  const checkBestButton = $("#check-best-models");
  if (checkBestButton) checkBestButton.addEventListener("click", checkBestCandidates);
  const councilForm = $("#council-form");
  if (councilForm) councilForm.addEventListener("submit", async event => {
    event.preventDefault();
    const participants = selectedCouncilModels();
    if (participants.length < 2) {
      const progress = $("#council-progress");
      progress.hidden = false;
      $("#council-status").textContent = `Test and select at least two Council models before starting (${participants.length} selected).`;
      progress.scrollIntoView({ block: "nearest" });
      return;
    }
    const promptText = $("#council-prompt").value.trim();
    if (!promptText) return;
    try {
      await runCouncil(promptText, participants);
    } catch (error) {
      const progress = $("#council-progress");
      progress.hidden = false;
      $("#council-status").textContent = `Council could not start: ${error.message}`;
      progress.scrollIntoView({ block: "nearest" });
    }
  });
  $("#replace-and-continue")?.addEventListener("click", replaceCouncilFailureAndContinue);
  $("#test-replacement-model")?.addEventListener("click", testReplacementCandidate);
  $("#continue-without-failed")?.addEventListener("click", continueCouncilWithoutFailure);
  $("#keep-partial-results")?.addEventListener("click", () => {
    $("#council-replacement").hidden = true;
    $("#council-status").textContent = "Stopped with partial results. All completed answers were preserved.";
    loadUsage();
  });
  const mediaProviderSelect = $("#media-provider-select");
  if (mediaProviderSelect) {
    const updateCloudflareField = () => {
      const field = $("#cloudflare-account-field");
      const visible = mediaProviderSelect.value === "cloudflare";
      field.hidden = !visible;
      field.querySelector("input").required = visible;
    };
    mediaProviderSelect.addEventListener("change", updateCloudflareField);
    updateCloudflareField();
  }
  const mediaCredentialForm = $("#media-credential-form");
  if (mediaCredentialForm) mediaCredentialForm.addEventListener("submit", async event => {
    event.preventDefault();
    const status = $("#media-key-form-status");
    try {
      const data = Object.fromEntries(new FormData(mediaCredentialForm).entries());
      await api("/api/media/credentials", { method: "POST", body: JSON.stringify(data) });
      mediaCredentialForm.reset();
      status.textContent = "Encrypted key saved.";
      if (mediaProviderSelect) mediaProviderSelect.dispatchEvent(new Event("change"));
      setTimeout(() => location.reload(), 500);
    } catch (error) {
      status.textContent = `Could not save key: ${error.message}`;
    }
  });
  $$("[data-delete-media-credential]").forEach(button => button.addEventListener("click", async () => {
    if (!confirm("Delete this encrypted media key? Pending jobs using it will also be removed.")) return;
    try {
      await api(`/api/media/credentials/${button.dataset.deleteMediaCredential}`, { method: "DELETE" });
      location.reload();
    } catch (error) {
      alert(error.message);
    }
  }));
  const mediaModelSelect = $("#media-model-select");
  if (mediaModelSelect) mediaModelSelect.addEventListener("change", updateMediaBillingNote);
  const checkMediaJobButton = $("#check-media-job");
  if (checkMediaJobButton) checkMediaJobButton.addEventListener("click", () => pollMediaJob(
    checkMediaJobButton.dataset.jobId,
    {
      prompt: checkMediaJobButton.dataset.prompt || "",
      modelName: checkMediaJobButton.dataset.modelName || "",
    },
  ));
  $$("[data-mode]").forEach(button => button.addEventListener("click", () => {
    activateWorkspaceMode(button.dataset.mode);
  }));
  const mediaForm = $("#media-form");
  if (mediaForm) mediaForm.addEventListener("submit", async event => {
    event.preventDefault();
    const status = $("#media-status");
    const option = mediaModelSelect.selectedOptions[0];
    if (!mediaModelSelect.value) {
      status.textContent = "Choose a configured model in My Providers.";
      return;
    }
    const billing = option?.dataset.billing;
    const acknowledged = billing !== "free";
    if (isAppProvidedPaidModel({ source: option?.dataset.source, billing_status: billing })) {
      window.location.assign("/payment-required");
      return;
    }
    if (acknowledged && !confirm(`This model is classified ${billing}. Your provider may charge your account. Continue?`)) return;
    const prompt = $("#media-prompt").value.trim();
    const modelName = option.textContent.trim();
    status.textContent = "Submitting generation request…";
    $("#media-output").replaceChildren();
    $("#check-media-job").hidden = true;
    try {
      let result = await api("/api/media/generate", {
        method: "POST",
        body: JSON.stringify({
          model: mediaModelSelect.value,
          prompt,
          billing_acknowledged: acknowledged,
        }),
      });
      if (result.status === "pending") {
        status.textContent = "Video generation is processing…";
        await pollMediaJob(result.job_id, { prompt, modelName });
        return;
      }
      renderMediaResult({ ...result, prompt, model_name: modelName });
      status.textContent = "Generation complete.";
      loadUsage();
    } catch (error) {
      status.textContent = `Generation failed: ${error.message}`;
    }
  });
  const chatForm = $("#chat-form");
  const chatInput = $("#chat-input");
  if (chatForm && chatInput) chatInput.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      chatForm.requestSubmit();
    }
  });
  const setChatBusy = busy => {
    modelState.chatBusy = busy;
    chatForm?.classList.toggle("is-busy", busy);
    const button = chatForm?.querySelector('button[type="submit"]');
    if (button) {
      button.disabled = busy;
      button.setAttribute("aria-label", busy ? "Waiting for the reply" : "Send");
    }
    const messages = $("#chat-messages");
    messages?.querySelector(".chat-message.typing")?.remove();
    if (busy && messages) {
      const typing = document.createElement("article");
      typing.className = "chat-message assistant typing";
      typing.setAttribute("aria-label", "The model is writing a reply");
      const dots = document.createElement("span");
      dots.className = "typing-dots";
      dots.append(document.createElement("i"), document.createElement("i"), document.createElement("i"));
      typing.append(dots);
      messages.append(typing);
      messages.scrollTo({ top: messages.scrollHeight, behavior: "smooth" });
    }
  };
  if (chatForm) chatForm.addEventListener("submit", async event => {
    event.preventDefault();
    if (modelState.chatBusy) return;
    const input = $("#chat-input");
    const selectedId = $("#model-select").value;
    const text = input.value.trim();
    if (!text) return;
    const selectedModel = modelState.models.find(model => model.id === selectedId);
    if (selectedId !== AUTO_BEST_MODEL_ID && !selectedModel) {
      appendChatMessage("assistant", "Choose an available model before sending.");
      return;
    }
    if (selectedModel && selectedModel.billing_status !== "free" &&
        !confirmModelBilling(selectedModel, "Chat")) return;
    const needsVision = conversationHasImage();
    if (needsVision && selectedId !== AUTO_BEST_MODEL_ID && !modelSupportsImages(selectedModel)) {
      appendChatMessage(
        "assistant",
        `${selectedModel.display_name} is not marked as image-capable. Your conversation is preserved; switch to a vision-capable model to review the generated image.`,
      );
      return;
    }
    if (needsVision && selectedId === AUTO_BEST_MODEL_ID &&
        !selectedBestCandidates().some(modelSupportsImages)) {
      appendChatMessage(
        "assistant",
        "Your Current Best pool has no model marked as image-capable. Add a vision-capable model to the pool to review the generated image.",
      );
      return;
    }
    appendChatMessage("user", text);
    input.value = "";
    setChatBusy(true);
    try {
      const messages = [...modelState.conversation, { role: "user", content: text }];
      const payload = compactChatHistory(messages);
      const live = createLiveReply();
      const onDelta = partial => live.update(partial);
      modelState.liveReply = live;
      let result;
      let usedModel;
      if (selectedId === AUTO_BEST_MODEL_ID) {
        const completed = await completeWithCurrentBest(payload, onDelta);
        result = completed.result;
        usedModel = completed.model;
      } else {
        usedModel = selectedModel;
        try {
          result = await requestModelCompletion(
            selectedModel,
            payload,
            selectedModel.billing_status !== "free",
            null,
            onDelta,
          );
        } catch (error) {
          if (!["shared_quota", "provider_rate_limit"].includes(error.data?.kind)) throw error;
          const alternatives = error.data.fallback_models || [];
          const quotaError = error.data.kind === "shared_quota";
          const reason = quotaError
            ? "Your shared-model daily request limit is exhausted."
            : "The selected shared provider is rate-limited.";
          if (!alternatives.length) {
            throw new Error(quotaError
              ? `${reason} Select another available model or wait for the limit to reset.`
              : `${reason} Select another model or try again later.`);
          }
          const choices = alternatives.map((item, index) =>
            `${index + 1}. ${item.provider_name} / ${item.display_name} (${item.billing_status})`,
          ).join("\n");
          const answer = prompt(`${reason} Use one of your personal providers?\n${choices}\n\nEnter a number, or Cancel.`);
          if (answer === null) return;
          const selected = Number(answer) - 1;
          if (!Number.isInteger(selected) || selected < 0 || selected >= alternatives.length) return;
          usedModel = modelState.models.find(model => model.id === alternatives[selected].id) || alternatives[selected];
          const acknowledged = confirmModelBilling(usedModel, "Personal provider fallback");
          if (usedModel.billing_status !== "free" && !acknowledged) return;
          result = await requestModelCompletion(usedModel, payload, acknowledged, null, onDelta);
        }
      }
      const answer = result.content || "The model returned an empty response.";
      modelState.conversation = [
        ...messages,
        { role: "assistant", content: answer },
      ];
      const detail = result.interrupted
        ? `${modelLabel(usedModel)} · stopped early: ${result.interrupted}`
        : modelLabel(usedModel);
      live.finish(answer, detail);
      loadUsage();
    } catch (error) {
      modelState.liveReply?.discard();
      appendChatMessage("assistant", `Error: ${error.message}`, "", { persist: false });
      loadUsage();
    } finally {
      modelState.liveReply = null;
      setChatBusy(false);
    }
  });
});

// Saved-chat controls and restoring the last conversation on load.
document.addEventListener("DOMContentLoaded", async () => {
  if (!$("#chat-messages")) return;
  $$("[data-new-chat]").forEach(button => button.addEventListener("click", () => {
    startNewChat();
    activateWorkspaceMode("chat");
    setHistoryOpen(false);
    $("#chat-input")?.focus();
  }));
  $$("[data-toggle-history]").forEach(button => button.addEventListener("click", () => {
    setHistoryOpen(!$("#history-panel")?.classList.contains("open"));
  }));
  $("#history-scrim")?.addEventListener("click", () => setHistoryOpen(false));
  document.addEventListener("keydown", event => {
    if (event.key === "Escape") setHistoryOpen(false);
  });
  $("#clear-chat-history")?.addEventListener("click", async () => {
    if (!confirm("Delete all saved chats in this browser? This cannot be undone.")) return;
    await chatStore.clear(userId).catch(() => {});
    startNewChat();
  });
  const lastChat = readPreference("last-chat", null);
  if (!(lastChat && await openSavedChat(lastChat))) startNewChat();
});
