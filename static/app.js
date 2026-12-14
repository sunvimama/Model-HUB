const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const AUTO_BEST_MODEL_ID = "auto:best";
const MODEL_CHECK_TTL_MS = 7 * 24 * 60 * 60 * 1000;
const MODEL_FAILURE_TTL_MS = 60 * 1000;
const MAX_BEST_CANDIDATES = 8;
const COUNCIL_MAX_TOKENS = {
  independent: 160,
  cross_exam: 96,
  rebuttals: 128,
  final_positions: 128,
  consensus_proposals: 160,
  consensus_votes: 16,
};
const RECOMMENDED_MODELS = [
  "nvidia/nemotron-3-ultra-550b-a55b:free",
  "google/gemma-4-31b-it:free",
  "meta/muse-ember-1.1:free",
];
const workspace = $("#chat-app");
const userId = workspace?.dataset.userId || "anonymous";
const modelState = {
  models: [],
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

function modelCooldownRemaining(model) {
  const check = modelState.checks[model.id];
  if (!check || check.available) return 0;
  const storedCooldown = Number(check.cooldown_until);
  const checkedAt = Number(check.checked_at);
  const cooldownUntil = Number.isFinite(storedCooldown) && storedCooldown > 0
    ? storedCooldown
    : Number.isFinite(checkedAt) ? checkedAt + MODEL_FAILURE_TTL_MS : 0;
  return Math.max(cooldownUntil - Date.now(), 0);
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
    const rank = check => !check ? 1 : check.available ? 0 : 2;
    if (rank(leftCheck) !== rank(rightCheck)) return rank(leftCheck) - rank(rightCheck);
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
  const response = await fetch(path, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      "X-CSRF-Token": $('meta[name="csrf-token"]')?.content || "",
      ...(options.headers || {}),
    },
  });
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error || "Request failed");
    error.data = data;
    if (data.kind === "app_paid_model_restricted") {
      window.location.assign(data.redirect_url || "/payment-required");
    }
    throw error;
  }
  return data;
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
  let visibleModels = modelState.models;
  if (filter === "shared") visibleModels = visibleModels.filter(model => model.source === "shared");
  if (filter === "custom") visibleModels = visibleModels.filter(model => model.source === "custom");
  if (filter === "free") visibleModels = visibleModels.filter(model => model.billing_status === "free");
  if (filter === "paid") visibleModels = visibleModels.filter(model => model.billing_status === "paid");

  select.replaceChildren(new Option("Current Best — fastest checked model", AUTO_BEST_MODEL_ID));
  for (const model of visibleModels) {
    const option = new Option(modelLabel(model), model.id);
    option.dataset.billing = model.billing_status;
    option.dataset.source = model.source;
    select.add(option);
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

function renderBestCandidates() {
  renderCandidateSelect($("#best-candidates"), "best-candidates", RECOMMENDED_MODELS.map(
    modelId => modelState.models.find(model => model.model_id === modelId)?.id,
  ).filter(Boolean));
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
    details.textContent = `${model.provider_name} · ${model.billing_status} · ${
      verified ? "recently successful" : cooldown ? `retry in ${Math.ceil(cooldown / 1000)}s` : "not tested"
    }`;
    label.append(checkbox, name, details);
    row.append(label);
    if (!verified) {
      const testButton = document.createElement("button");
      testButton.type = "button";
      testButton.className = "secondary council-model-test";
      testButton.dataset.councilModelTest = model.id;
      testButton.textContent = cooldown ? `Retry in ${Math.ceil(cooldown / 1000)}s` : "Test";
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

async function loadModels() {
  if (!$("#model-select")) return;
  try {
    const result = await api("/api/models");
    modelState.models = (result.models || []).filter(model => model.source !== "automatic");
    renderModelOptions();
    renderBestCandidates();
    renderCouncilParticipants();
    const status = $("#model-status");
    if (status) {
      status.textContent = result.provider_errors?.map(error => `${error.provider}: ${error.message}`).join(" ") || "";
    }
  } catch (error) {
    const status = $("#model-status");
    if (status) status.textContent = `Could not load models: ${error.message}`;
  }
}

async function loadUsage() {
  const summary = $("#usage-summary");
  if (!summary) return;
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
      : `Up to ${participants.length * COUNCIL_ROUNDS.length} model requests (${participants.length} participants × ${COUNCIL_ROUNDS.length} rounds). Paid/unknown models require confirmation.`;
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

async function requestModelCompletion(model, messages, billingAcknowledged = false, maxTokens = null) {
  const started = performance.now();
  try {
    const body = {
      model: model.id,
      messages,
      billing_acknowledged: billingAcknowledged,
    };
    if (Number.isInteger(maxTokens)) body.max_tokens = maxTokens;
    const result = await api("/api/chat", {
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

function appendChatMessage(role, text, detail) {
  const messages = $("#chat-messages");
  const item = document.createElement("article");
  item.className = `chat-message ${role}`;
  const content = document.createElement("p");
  content.textContent = text;
  item.append(content);
  if (detail) {
    const caption = document.createElement("small");
    caption.className = "message-detail";
    caption.textContent = detail;
    item.append(caption);
  }
  messages.append(item);
  messages.scrollTop = messages.scrollHeight;
}

async function completeWithCurrentBest(messages) {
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
      const result = await requestModelCompletion(model, messages, billingAcknowledged);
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

const COUNCIL_ROUNDS = [
  { key: "independent", title: "01 · Independent answers" },
  { key: "cross_exam", title: "02 · Cross-examination" },
  { key: "rebuttals", title: "03 · Rebuttals" },
  { key: "final_positions", title: "04 · Final positions" },
  { key: "consensus_proposals", title: "05 · Combined-answer proposals" },
  { key: "consensus_votes", title: "06 · Peer vote" },
];

function shortenCouncilText(content, maxWords) {
  const words = String(content || "").trim().split(/\s+/).filter(Boolean);
  return words.length > maxWords ? `${words.slice(0, maxWords).join(" ")}…` : words.join(" ");
}

function formatCouncilEntries(entries, maxWords = 70) {
  return entries
    .map(entry => `### ${entry.model.provider_name} / ${entry.model.display_name}\n${shortenCouncilText(entry.content, maxWords)}`)
    .join("\n\n");
}

function councilMessages(round, prompt, participant, transcript) {
  const ownAnswer = transcript.independent.find(entry => entry.model.id === participant.id);
  let instruction;
  let context = `Original question:\n${prompt}`;
  if (round.key === "independent") {
    instruction = "Give your independent answer in at most 90 words. Do not refer to other models.";
  } else if (round.key === "cross_exam") {
    const peers = transcript.independent.filter(entry => entry.model.id !== participant.id);
    instruction = "In at most 60 words, point out the most important gap or assumption in the peer answers and ask one concise question.";
    context += `\n\nPeer answers:\n${formatCouncilEntries(peers, 65)}`;
  } else if (round.key === "rebuttals") {
    instruction = "In at most 80 words, address the strongest critique and defend or revise your answer.";
    context += `\n\nYour initial answer:\n${shortenCouncilText(ownAnswer?.content, 75)}\n\nPeer cross-examinations:\n${formatCouncilEntries(transcript.cross_exam, 45)}`;
  } else if (round.key === "final_positions") {
    instruction = "State your final position in at most 80 words, incorporating only the strongest relevant points.";
    context += `\n\nInitial answers:\n${formatCouncilEntries(transcript.independent, 45)}\n\nCross-examinations:\n${formatCouncilEntries(transcript.cross_exam, 30)}\n\nRebuttals:\n${formatCouncilEntries(transcript.rebuttals, 40)}`;
  } else if (round.key === "consensus_proposals") {
    instruction = "Write one useful combined answer in at most 110 words. Keep the strongest supported points and note any important uncertainty.";
    context += `\n\nFinal positions:\n${formatCouncilEntries(transcript.final_positions, 65)}\n\nKey critiques:\n${formatCouncilEntries(transcript.cross_exam, 25)}\n\nRevisions:\n${formatCouncilEntries(transcript.rebuttals, 30)}`;
  } else {
    const proposals = transcript.consensus_proposals;
    const options = proposals.map((entry, index) =>
      `P${index + 1} — ${entry.model.provider_name} / ${entry.model.display_name}\n${shortenCouncilText(entry.content, 110)}`,
    ).join("\n\n");
    const allowedCodes = proposals.map((entry, index) => `P${index + 1}`);
    instruction = `Independently vote for the strongest combined answer, not for its author. Choose exactly one allowed proposal ID: ${allowedCodes.join(", ")}. Reply with exactly "VOTE: P<number>" and nothing else.`;
    context += `\n\nCombined-answer proposals:\n${options}`;
  }
  return [{
    role: "user",
    content: `You are a peer participant in a six-round AI Council. The first four rounds are peer analysis. In round five, each participant proposes a combined answer; in round six, participants vote on proposals. There is no external judge. ${instruction}\n\n${context}`,
  }];
}

function councilVoteCode(content, participant, proposals) {
  const match = String(content).trim().match(/^VOTE:\s*(P\d+)\s*$/i);
  if (!match) return null;
  const selectedIndex = Number(match[1].slice(1)) - 1;
  if (!Number.isInteger(selectedIndex) || selectedIndex < 0 || selectedIndex >= proposals.length) return null;
  return `P${selectedIndex + 1}`;
}

function councilConsensus(transcript, expectedVotes) {
  const proposals = transcript.consensus_proposals || [];
  if (!proposals.length) return null;
  const votes = transcript.consensus_votes || [];
  const counts = proposals.map(() => 0);
  let validVotes = 0;
  for (const entry of votes) {
    const match = String(entry.vote || "").match(/^P(\d+)$/);
    const index = match ? Number(match[1]) - 1 : -1;
    if (index >= 0 && index < counts.length) {
      counts[index] += 1;
      validVotes += 1;
    }
  }
  const highestCount = Math.max(...counts);
  const winnerIndex = counts.findIndex(count => count === highestCount);
  const tied = counts.filter(count => count === highestCount).length > 1;
  return {
    proposal: proposals[winnerIndex],
    proposalCode: `P${winnerIndex + 1}`,
    counts,
    validVotes,
    tied,
    votesComplete: votes.length >= expectedVotes,
    expectedVotes,
  };
}

function renderCouncilResults(transcript, expectedVotes, promptText) {
  const root = $("#council-results");
  const councilView = $("#council-view");
  const followLatest = councilView.scrollHeight - councilView.scrollTop - councilView.clientHeight < 120;
  root.replaceChildren();
  const consensus = councilConsensus(transcript, expectedVotes);
  if (consensus?.votesComplete) {
    const section = document.createElement("section");
    section.className = "round-card council-consensus";
    const status = document.createElement("p");
    status.className = "eyebrow council-consensus-winner";
    const heading = document.createElement("h3");
    heading.textContent = "Final Council answer";
    const result = document.createElement("p");
    result.className = "council-consensus-result";
    result.textContent = consensus.proposal.content;
    const tally = document.createElement("p");
    tally.className = "council-consensus-tally";
    const winningVotes = consensus.counts[Number(consensus.proposalCode.slice(1)) - 1];
    if (consensus.validVotes === 0) {
      status.textContent = "No valid votes — provisional answer";
      tally.textContent = `All ${consensus.expectedVotes} participants responded, but none returned a valid proposal vote. Showing ${consensus.proposalCode} provisionally.`;
    } else if (consensus.tied) {
      status.textContent = `Vote tied — no unique winner · ${consensus.proposalCode} shown provisionally`;
      tally.textContent = `Tie (${consensus.counts.join("–")}, ${consensus.validVotes} valid votes). The Council did not reach agreement on one proposal.`;
    } else {
      status.textContent = `Winner · ${consensus.proposalCode} · ${winningVotes} vote${winningVotes === 1 ? "" : "s"}`;
      tally.textContent = `Selected from ${transcript.consensus_proposals.length} combined-answer proposals by ${consensus.validVotes} valid participant vote${consensus.validVotes === 1 ? "" : "s"}.`;
    }
    section.append(status, heading, result, tally);
    root.append(section);
  }
  const timeline = document.createElement("section");
  timeline.className = "council-chat-timeline";
  if (promptText) {
    const userBubble = document.createElement("article");
    userBubble.className = "council-chat-bubble council-chat-bubble-user";
    const header = document.createElement("div");
    header.className = "council-chat-header";
    const speaker = document.createElement("strong");
    speaker.textContent = "You";
    const roundLabel = document.createElement("small");
    roundLabel.textContent = "Council question";
    header.append(speaker, roundLabel);
    const content = document.createElement("p");
    content.className = "council-chat-content";
    content.textContent = promptText;
    userBubble.append(header, content);
    timeline.append(userBubble);
  }
  for (const round of COUNCIL_ROUNDS) {
    const entries = transcript[round.key];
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
      const bubble = document.createElement("article");
      bubble.className = `council-chat-bubble council-chat-bubble-${participantIndex % 5}`;
      const header = document.createElement("div");
      header.className = "council-chat-header";
      const speaker = document.createElement("strong");
      speaker.textContent = `${entry.model.provider_name} · ${entry.model.display_name}`;
      const roundLabel = document.createElement("small");
      roundLabel.textContent = round.title;
      header.append(speaker, roundLabel);
      const content = document.createElement("p");
      content.className = "council-chat-content";
      content.textContent = round.key === "consensus_votes"
        ? entry.vote ? `Voted for ${entry.vote}` : "Abstained (no valid proposal vote)"
        : entry.content;
      bubble.append(header, content);
      timeline.append(bubble);
    }
  }
  if (consensus?.votesComplete) {
    const decisionDivider = document.createElement("p");
    decisionDivider.className = "council-chat-divider";
    decisionDivider.textContent = "Council decision";
    const finalBubble = document.createElement("article");
    finalBubble.className = "council-chat-bubble council-chat-bubble-final";
    const header = document.createElement("div");
    header.className = "council-chat-header";
    const speaker = document.createElement("strong");
    speaker.textContent = "Council · Final answer";
    const resultLabel = document.createElement("small");
    const winningVotes = consensus.counts[Number(consensus.proposalCode.slice(1)) - 1];
    resultLabel.textContent = consensus.validVotes === 0
      ? `Provisional · ${consensus.proposalCode} · no valid votes`
      : consensus.tied
        ? `Provisional · ${consensus.proposalCode} · tied vote`
        : `Winner · ${consensus.proposalCode} · ${winningVotes} vote${winningVotes === 1 ? "" : "s"}`;
    header.append(speaker, resultLabel);
    const content = document.createElement("p");
    content.className = "council-chat-content";
    content.textContent = consensus.proposal.content;
    finalBubble.append(header, content);
    timeline.append(decisionDivider, finalBubble);
  }
  if (timeline.childElementCount) root.append(timeline);
  if (followLatest) councilView.scrollTop = councilView.scrollHeight;
}

function updateCouncilProgress(roundIndex, participantIndex, participantCount, completed, total, statusText) {
  const round = COUNCIL_ROUNDS[roundIndex];
  $("#council-progress-label").textContent = round.title;
  $("#council-progress-count").textContent = `${completed}/${total} responses`;
  $("#council-progress-bar").style.width = `${total ? Math.round((completed / total) * 100) : 0}%`;
  $("#council-status").textContent =
    `${statusText} · participant ${participantIndex + 1} of ${participantCount}`;
}

function hasCouncilEntry(transcript, roundIndex, modelId) {
  return transcript[COUNCIL_ROUNDS[roundIndex].key]
    .some(entry => entry.model.id === modelId);
}

function councilResponseCount(transcript, participants, skippedModelIds) {
  const activeIds = new Set(participants
    .filter(model => !skippedModelIds.has(model.id))
    .map(model => model.id));
  return COUNCIL_ROUNDS.reduce((count, round) =>
    count + transcript[round.key].filter(entry => activeIds.has(entry.model.id)).length,
  0);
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
  return Object.fromEntries(COUNCIL_ROUNDS.map(round => [round.key, []]));
}

async function confirmCouncilParticipants(participants, approvedIds = new Set()) {
  const approved = new Set(approvedIds);
  for (const model of participants) {
    if (model.billing_status === "free" || approved.has(model.id)) continue;
    if (!confirmModelBilling(model, `Council may use this participant for up to ${COUNCIL_ROUNDS.length} rounds`)) {
      return null;
    }
    approved.add(model.id);
  }
  return approved;
}

async function runCouncil(prompt, participants, existingApprovals = new Set(), resume = null) {
  const transcript = resume?.transcript || newCouncilTranscript();
  const skippedModelIds = new Set(resume?.skipModelIds || []);
  const approved = await confirmCouncilParticipants(
    participants.filter(model => !skippedModelIds.has(model.id)),
    existingApprovals,
  );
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
  const total = participants.filter(model => !skippedModelIds.has(model.id)).length * COUNCIL_ROUNDS.length;
  let completed = councilResponseCount(transcript, participants, skippedModelIds);
  const expectedVotes = participants.filter(model => !skippedModelIds.has(model.id)).length;
  renderCouncilResults(transcript, expectedVotes, prompt);
  updateParticipantCount();
  const requestTurn = async (targetRoundIndex, participant, participantIndex, statusText) => {
    const round = COUNCIL_ROUNDS[targetRoundIndex];
    updateCouncilProgress(
      targetRoundIndex, participantIndex, participants.length, completed, total, statusText,
    );
    const result = await requestModelCompletion(
      participant,
      councilMessages(round, prompt, participant, transcript),
      approved.has(participant.id),
      COUNCIL_MAX_TOKENS[round.key],
    );
    const content = String(result.content || "").trim();
    if (!content) {
      saveModelCheck(participant, 0, false);
      throw new Error("The model returned an empty response.");
    }
    const entry = { model: participant, content };
    if (round.key === "consensus_votes") {
      entry.vote = councilVoteCode(content, participant, transcript.consensus_proposals);
    }
    transcript[round.key].push(entry);
    completed += 1;
    renderCouncilResults(transcript, expectedVotes, prompt);
    updateCouncilProgress(
      targetRoundIndex, participantIndex, participants.length, completed, total,
      `${participant.display_name} completed`,
    );
  };
  const pauseOnFailure = (error, failedModel, failedRoundIndex, resumeRoundIndex, participantIndex) => {
    showCouncilFailure({
      prompt,
      participants,
      transcript,
      failedModel,
      round: COUNCIL_ROUNDS[failedRoundIndex],
      error: error.message,
      errorKind: error.data?.kind,
      approvedIds: approved,
      skipModelIds: [...skippedModelIds],
      resumeRoundIndex,
      resumeParticipantIndex: participantIndex,
    });
    renderCouncilParticipants();
    $("#council-status").textContent =
      "Council paused. Existing answers are preserved; completed turns will not be repeated.";
    $("#council-view").scrollTop = $("#council-view").scrollHeight;
    loadUsage();
  };
  const firstRound = resume?.roundIndex || 0;
  try {
    for (let roundIndex = firstRound; roundIndex < COUNCIL_ROUNDS.length; roundIndex += 1) {
      const firstParticipant = roundIndex === firstRound ? (resume?.participantIndex || 0) : 0;
      for (let participantIndex = firstParticipant; participantIndex < participants.length; participantIndex += 1) {
        const participant = participants[participantIndex];
        if (skippedModelIds.has(participant.id) ||
            hasCouncilEntry(transcript, roundIndex, participant.id)) continue;
        if (resume?.catchUpModelId === participant.id && roundIndex === firstRound) {
          let catchUpFailed = false;
          for (let catchUpRound = 0; catchUpRound < roundIndex; catchUpRound += 1) {
            if (hasCouncilEntry(transcript, catchUpRound, participant.id)) continue;
            try {
              await requestTurn(
                catchUpRound, participant, participantIndex,
                `Catching up ${participant.display_name}`,
              );
            } catch (error) {
              pauseOnFailure(error, participant, catchUpRound, roundIndex, participantIndex);
              catchUpFailed = true;
              break;
            }
          }
          if (catchUpFailed) return;
        }
        try {
          await requestTurn(
            roundIndex, participant, participantIndex, `Waiting for ${participant.display_name}`,
          );
        } catch (error) {
          pauseOnFailure(error, participant, roundIndex, roundIndex, participantIndex);
          return;
        }
      }
    }
    $("#council-status").textContent = skippedModelIds.size
      ? "The remaining participants completed their turns. All completed answers were preserved; no external judge was used."
      : "All six rounds are complete. The combined answer is selected by participant vote; no external judge was used.";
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
    roundIndex: failure.resumeRoundIndex,
    participantIndex: failure.resumeParticipantIndex,
    skipModelIds: failure.skipModelIds,
    catchUpModelId: replacement.id,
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
    roundIndex: failure.resumeRoundIndex,
    participantIndex: failure.resumeParticipantIndex + 1,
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
    if (!models.length) select.add(new Option("No configured models — add a provider key in My Providers", ""));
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
    image.loading = "eager";
    const fullSize = document.createElement("a");
    fullSize.className = "generated-image-link";
    fullSize.href = image.src;
    fullSize.target = "_blank";
    fullSize.rel = "noopener";
    fullSize.setAttribute("aria-label", "Open generated image at full size in a new tab");
    fullSize.append(image);
    message.append(detail, fullSize);
    messages.append(message);
    messages.scrollTop = messages.scrollHeight;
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
  if (chatForm) chatForm.addEventListener("submit", async event => {
    event.preventDefault();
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
    try {
      const messages = [...modelState.conversation, { role: "user", content: text }];
      let result;
      let usedModel;
      if (selectedId === AUTO_BEST_MODEL_ID) {
        const completed = await completeWithCurrentBest(messages);
        result = completed.result;
        usedModel = completed.model;
      } else {
        usedModel = selectedModel;
        try {
          result = await requestModelCompletion(
            selectedModel,
            messages,
            selectedModel.billing_status !== "free",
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
          result = await requestModelCompletion(usedModel, messages, acknowledged);
        }
      }
      const answer = result.content || "The model returned an empty response.";
      modelState.conversation = [
        ...messages,
        { role: "assistant", content: answer },
      ];
      appendChatMessage("assistant", answer, modelLabel(usedModel));
      loadUsage();
    } catch (error) {
      appendChatMessage("assistant", `Error: ${error.message}`);
      loadUsage();
    }
  });
});
