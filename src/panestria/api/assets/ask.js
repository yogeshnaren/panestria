"use strict";
const byId = (id) => document.getElementById(id);
const ui = Object.fromEntries(["pair-form", "pair-code", "pair-button", "logout", "connection", "scope", "ask-form", "question", "send", "cancel", "status", "draft", "draft-title", "draft-text", "result", "answer", "receipt", "sources"].map((id) => [id, byId(id)]));
let csrf = null;
let project = null;
let active = null;
let sessionEpoch = 0;
let sessionTimer = null;

function controls() {
  ui.question.disabled = !project || Boolean(active);
  ui.send.disabled = !project || Boolean(active);
  ui.cancel.disabled = !active;
  ui.logout.disabled = !csrf;
}
// What the model has written of an answer that is not there yet, or that never came.
function clearDraft() {
  ui["draft-title"].textContent = "";
  ui["draft-text"].textContent = "";
  ui.draft.hidden = true;
}
function addToDraft(text) {
  ui.draft.hidden = false;
  ui["draft-title"].textContent = "Answer, still being written";
  ui["draft-text"].textContent += text;
}
function markDraft() {
  if (!ui.draft.hidden) ui["draft-title"].textContent = "Incomplete answer, not confirmed";
}
function clearAnswer() {
  clearDraft();
  ui.answer.textContent = "";
  ui.receipt.textContent = "";
  ui.sources.replaceChildren();
  ui.result.hidden = true;
}
function forgetSession() {
  sessionEpoch += 1;
  clearTimeout(sessionTimer);
  sessionTimer = null;
  if (active) {
    active.cancelled = true;
    active.controller.abort();
    active = null;
  }
  csrf = null;
  project = null;
  ui.question.value = "";
  ui["pair-code"].value = "";
  clearAnswer();
  ui.scope.textContent = "No project loaded.";
  controls();
}
const CONNECTED = "Connected to this workstation. Reload requires a fresh code.";
function monitorSession(epoch, delay = 5000) {
  clearTimeout(sessionTimer);
  let next = 5000;
  sessionTimer = setTimeout(async () => {
    if (!project || epoch !== sessionEpoch) return;
    try {
      const status = await api("/v1/local/status");
      if (epoch !== sessionEpoch) return;
      if (status.project_id !== project || status.profiles !== "DISABLED") {
        forgetSession();
        ui.connection.textContent = "Session scope changed. Pair again.";
      } else ui.connection.textContent = CONNECTED;
    } catch (error) {
      next = Math.max(next, (error.seconds || 0) * 1000);
      if (epoch === sessionEpoch && project) ui.connection.textContent = `Session check unavailable: ${reason(error)}.`;
    } finally {
      if (project && epoch === sessionEpoch) monitorSession(epoch, next);
    }
  }, delay);
}
function safeCode(body) {
  return typeof body?.code === "string" && /^[a-z0-9_]{1,80}$/.test(body.code) ? body.code : "local_api_unavailable";
}
// What the server says about a refusal: the code for programs, and a sentence for the owner if there is one.
function refusal(body) {
  const error = new Error(safeCode(body));
  if (typeof body?.message === "string" && body.message !== error.message) error.help = body.message.slice(0, 500);
  return error;
}
function accessEnded() {
  forgetSession();
  ui.connection.textContent = "Session access ended. Current text cleared; pair again.";
  ui.status.textContent = "Disconnected. Check any previous request receipt before retrying.";
}
// The complete answer at the end of a stream of events. `onText` gets every new part of the text before.
async function streamed(response, onText) {
  const reader = response.body.getReader(), decoder = new TextDecoder();
  let pending = "", size = 0;
  try {
    for (;;) {
      const {value, done} = await reader.read();
      if (done) throw new Error("answer_stream_incomplete");
      size += value.length;
      if (size > 1024 * 1024) throw new Error("response_size_limit");
      const events = (pending + decoder.decode(value, {stream: true})).split("\n\n");
      pending = events.pop();
      for (const event of events) {
        const [name, data] = event.split("\ndata: ");
        if (name === "event: text") onText(JSON.parse(data).text);
        else if (name === "event: answer") return JSON.parse(data);
        else if (name === "event: error") throw refusal(JSON.parse(data));
      }
    }
  } finally {
    reader.cancel().catch(() => {});
  }
}
async function api(path, {body, signal, onText} = {}) {
  const epoch = sessionEpoch;
  const headers = body === undefined ? {} : {"Content-Type": "application/json"};
  if (csrf) headers["X-Panestria-CSRF"] = csrf;
  if (onText) headers.Accept = "text/event-stream";
  const response = await fetch(path, {method: body === undefined ? "GET" : "POST", headers,
    body: body === undefined ? undefined : JSON.stringify(body), credentials: "same-origin",
    mode: "same-origin", redirect: "error", cache: "no-store", signal: signal || AbortSignal.timeout(8000)});
  // The form itself says what is wrong with a code.
  if ((response.status === 401 || response.status === 403) && path !== "/v1/session/pair" && epoch === sessionEpoch) accessEnded();
  // Without any text, for example after a refusal, the reply is an ordinary one.
  if (onText && response.headers.get("content-type")?.startsWith("text/event-stream")) {
    try {
      return await streamed(response, onText);
    } catch (error) {
      if (["unauthorized", "csrf_denied"].includes(error.message) && epoch === sessionEpoch) accessEnded();
      throw error;
    }
  }
  const text = await response.text();
  if (text.length > 1024 * 1024) throw new Error("response_size_limit");
  const result = JSON.parse(text);
  if (!response.ok) {
    const error = refusal(result), seconds = Number(response.headers.get("Retry-After"));
    if (seconds >= 1 && seconds <= 3600) error.seconds = seconds;  // The server says when to come back.
    throw error;
  }
  return result;
}
let headStart = -Infinity;
function loadModel() {
  // Once is enough for a while: the model stays loaded for five minutes.
  if (!project || active || performance.now() - headStart < 120000) return;
  headStart = performance.now();
  // Only a head start. The question itself says what is wrong.
  api("/v1/ask/load", {body: {}}).catch(() => {});
}
function reason(error) {
  if (!(error instanceof Error) || !/^[a-z0-9_]{1,80}$/.test(error.message)) return "local_connection_unavailable";
  return error.seconds ? `${error.message}, try again in ${error.seconds} seconds` : error.message;
}

ui.question.addEventListener("input", loadModel);
ui["pair-form"].addEventListener("submit", async (event) => {
  event.preventDefault();
  const code = ui["pair-code"].value.trim().toUpperCase();
  if (!/^[0-9A-F]{8}$/.test(code) || active) return;
  const epoch = ++sessionEpoch;
  ui["pair-button"].disabled = true;
  try {
    const paired = await api("/v1/session/pair", {body: {code}});
    if (epoch !== sessionEpoch) return;
    csrf = paired.csrf_token;
    const status = await api("/v1/local/status");
    if (epoch !== sessionEpoch) return;
    if (!/^[0-9a-f-]{36}$/.test(status.project_id) || status.profiles !== "DISABLED") throw new Error("local_scope_unavailable");
    project = status.project_id;
    ui["pair-code"].value = "";
    ui.scope.textContent = `Project ${project}. Local read-only scope; runtime certification is pending.`;
    ui.connection.textContent = CONNECTED;
    ui.status.textContent = "Connected. Ask uses the local model and this project’s approved memory.";
    ui.question.disabled = false;
    ui.question.focus();
    monitorSession(epoch);
  } catch (error) {
    if (epoch === sessionEpoch) {
      forgetSession();
      ui.status.textContent = "Not connected.";
      ui.connection.textContent = `Connection failed: ${error.help && !error.seconds ? error.help : `${reason(error)}. Issue a fresh terminal code and retry.`}`;
    }
  } finally {
    ui["pair-button"].disabled = false;
    controls();
  }
});

ui["ask-form"].addEventListener("submit", async (event) => {
  event.preventDefault();
  const question = ui.question.value.trim();
  if (!project || active || !question) return;
  if (new TextEncoder().encode(question).length > 4096) {
    ui.status.textContent = "This question exceeds the 4096-byte input limit.";
    return;
  }
  clearAnswer();
  const request = {id: crypto.randomUUID(), controller: new AbortController(), cancelled: false, epoch: sessionEpoch};
  active = request;
  const deadline = setTimeout(() => request.controller.abort(), 65000);
  controls();
  ui.status.textContent = "Working locally… You can cancel this request.";
  try {
    const answer = await api("/v1/ask", {body: {request_id: request.id, project_id: project, question,
      privacy_label: "RESTRICTED", offline: true, retain_response: false, deadline_seconds: 60.0}, signal: request.controller.signal,
      onText: (text) => { if (!request.cancelled && request.epoch === sessionEpoch && active === request) addToDraft(text); }});
    if (request.cancelled || request.epoch !== sessionEpoch || active !== request || !project) return;
    clearDraft();
    ui.result.hidden = false;
    ui.answer.textContent = answer.text || "No answer text retained. Only the receipt is available.";
    ui.receipt.textContent = `Request ${request.id} · ${answer.state} · ${answer.privacy_label} · offline · response not retained`;
    for (const [index, source] of (answer.sources || []).entries()) {  // The answer cites this number.
      const item = document.createElement("li");
      item.textContent = `Source ${index + 1}: ${source.source_id} · revision ${source.revision_id}`;
      ui.sources.append(item);
    }
    if (!ui.sources.children.length) {
      const item = document.createElement("li"); item.textContent = "No stored project sources used."; ui.sources.append(item);
    }
    const cut = answer.usage?.finish_reason === "length" ? " The answer was cut because it reached its maximum length." : "";
    ui.status.textContent = `${answer.state}.${cut} This is the current response; no conversation history is saved by this page.`;
  } catch (error) {
    if (!request.cancelled && request.epoch === sessionEpoch) {
      markDraft();
      const why = error.help ? `${error.help} (${reason(error)})` : `${reason(error)}.`;
      // With a time to come back, the server refused the question before it looked at it, so there is no receipt.
      ui.status.textContent = error.seconds ? `Question not submitted: ${reason(error)}.`
        : `Request stopped: ${why} Receipt ID: ${request.id}. No retry or cloud fallback was started.`;
    }
  } finally {
    clearTimeout(deadline);
    if (active === request) active = null;
    controls();
  }
});

async function cancel() {
  const request = active;
  if (!request) return;
  request.cancelled = true;
  ui.cancel.disabled = true;
  markDraft();
  try {
    const receipt = await api(`/v1/ask/${request.id}/cancel`, {body: {}});
    if (request.epoch === sessionEpoch && (active === request || !active)) {
      if (receipt.state === "CANCELLED" || receipt.state === "UNAVAILABLE") clearDraft();  // It never became an answer.
      ui.status.textContent = `Request ${request.id} · ${receipt.state}. Its durable receipt is authoritative.`;
    }
  } catch (error) {
    if (request.epoch === sessionEpoch && (active === request || !active)) ui.status.textContent = `Cancellation could not be confirmed: ${reason(error)}. Request ${request.id}; check its receipt before retrying.`;
  } finally {
    request.controller.abort();
  }
}
ui.cancel.addEventListener("click", cancel);
ui.logout.addEventListener("click", async () => {
  ui.logout.disabled = true;
  // Capture the authenticated operations before forgetting local CSRF state.
  // Erase the view immediately, even if cancellation/revocation is slow.
  const previousCsrf = csrf;
  if (active) void cancel();
  const revocation = api("/v1/session/logout", {body: {}});
  forgetSession();
  const epoch = sessionEpoch;
  try {
    await revocation;
    if (epoch !== sessionEpoch) return;
    ui.connection.textContent = "Disconnected. The session was revoked and current text cleared.";
    ui.status.textContent = "Disconnected. Pair again to ask.";
  } catch (error) {
    if (epoch !== sessionEpoch) return;
    csrf = previousCsrf; // Only a retry handle; project and private text remain cleared.
    ui.connection.textContent = `Text cleared; session revocation unconfirmed: ${reason(error)}. Retry Disconnect.`;
    ui.status.textContent = "Disconnected locally. Retry Disconnect to confirm server revocation.";
  }
  ui.scope.textContent = "No project loaded.";
  controls();
});
window.addEventListener("pagehide", () => {
  forgetSession();
});
