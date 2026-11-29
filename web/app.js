"use strict";
/* AgentGate console — vanilla JS, no build step.
 *
 * Talks to three API surfaces of the same backend:
 *   chat  -> POST /gateway/chat/stream   (SSE tokens + a done event;
 *            falls back to POST /gateway/chat when streaming itself
 *            is unavailable — same completion, one response)
 *   rag   -> POST /rag/query             (grounded answer + sources)
 *   agent -> POST /agents/run            (LangGraph; may pause for a human)
 *            POST /agents/resume         (approve / decline the handoff)
 *
 * Voice (Chapter 3): the platform's speech service first — when the
 * server reports STT/TTS configured (GET /speech/status), the mic
 * records via MediaRecorder and POSTs /speech/transcribe, and replies
 * are synthesized via POST /speech/synthesize, so voice is tenant-
 * scoped, guardrail-screened and cost-ledgered like everything else.
 * When the server has no speech keys, the browser path below is the
 * documented fallback: Web Speech API in, speechSynthesis (or a
 * user-pasted ElevenLabs key, browser-side only) out.
 */

const $ = (id) => document.getElementById(id);
const messagesEl = $("messages");

function apiBase() {
  return $("apiBase").value.trim().replace(/\/$/, "");
}
function tenant() {
  return $("tenant").value;
}

/* ------------------------------------------------------------------ */
/* Pipeline panel                                                      */
/* ------------------------------------------------------------------ */
function light(stage, ms = 900) {
  const el = document.querySelector(`#pipeline li[data-stage="${stage}"]`);
  if (!el) return;
  el.classList.add("active");
  if (ms) setTimeout(() => el.classList.remove("active"), ms);
}
function lightHold(stage) {
  const el = document.querySelector(`#pipeline li[data-stage="${stage}"]`);
  if (el) el.classList.add("active");
}
function unlight(stage) {
  const el = document.querySelector(`#pipeline li[data-stage="${stage}"]`);
  if (el) el.classList.remove("active");
}

/* ------------------------------------------------------------------ */
/* Chat rendering                                                      */
/* ------------------------------------------------------------------ */
function addMessage(role, text) {
  const wrap = document.createElement("div");
  wrap.className = `msg ${role}`;
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  bubble.textContent = text;
  wrap.appendChild(bubble);
  const meta = document.createElement("div");
  meta.className = "meta";
  wrap.appendChild(meta);
  messagesEl.appendChild(wrap);
  messagesEl.scrollTop = messagesEl.scrollHeight;
  return { bubble, meta };
}

function setStats({ provider, model, cost, trace }) {
  if (provider) $("statProvider").textContent = provider;
  if (model) $("statModel").textContent = model;
  if (cost !== undefined) $("statCost").textContent = "$" + Number(cost).toFixed(6);
  if (trace) $("statTrace").textContent = trace.slice(0, 8) + "…";
}

/* ------------------------------------------------------------------ */
/* Server speech availability (Chapter 3)                              */
/* ------------------------------------------------------------------ */
const serverSpeech = { stt: false, tts: false };
fetch(`${apiBase()}/speech/status`)
  .then((r) => (r.ok ? r.json() : null))
  .then((s) => {
    if (!s) return;
    serverSpeech.stt = !!(s.stt && s.stt.configured);
    serverSpeech.tts = !!(s.tts && s.tts.configured);
    if (serverSpeech.stt && navigator.mediaDevices && window.MediaRecorder) {
      $("micBtn").disabled = false;
      $("micBtn").title = "Voice input (server speech-to-text)";
    }
  })
  .catch(() => { /* status is best-effort; browser fallback covers failure */ });

async function speakViaServer(text) {
  const resp = await fetch(`${apiBase()}/speech/synthesize`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tenant: tenant(), text }),
  });
  if (!resp.ok) throw new Error("speech service " + resp.status);
  const blob = await resp.blob();
  const audio = new Audio(URL.createObjectURL(blob));
  audio.onended = () => unlight("tts");
  await audio.play();
}

/* ------------------------------------------------------------------ */
/* Speech out                                                          */
/* ------------------------------------------------------------------ */
async function speak(text) {
  if (!$("speakReplies").checked || !text) return;
  lightHold("tts");
  try {
    if (serverSpeech.tts) {
      await speakViaServer(text);
      return;
    }
    if ($("ttsEngine").value === "elevenlabs" && $("elevenKey").value.trim()) {
      const voice = $("elevenVoice").value.trim() || "21m00Tcm4TlvDq8ikWAM";
      const resp = await fetch(`https://api.elevenlabs.io/v1/text-to-speech/${voice}`, {
        method: "POST",
        headers: {
          "xi-api-key": $("elevenKey").value.trim(),
          "Content-Type": "application/json",
          Accept: "audio/mpeg",
        },
        body: JSON.stringify({
          text,
          model_id: "eleven_turbo_v2_5",
          voice_settings: { stability: 0.5, similarity_boost: 0.75 },
        }),
      });
      if (!resp.ok) throw new Error("ElevenLabs " + resp.status);
      const blob = await resp.blob();
      const audio = new Audio(URL.createObjectURL(blob));
      audio.onended = () => unlight("tts");
      await audio.play();
      return;
    }
    const utter = new SpeechSynthesisUtterance(text);
    utter.onend = () => unlight("tts");
    speechSynthesis.speak(utter);
  } catch (err) {
    console.warn("TTS failed, falling back to browser voice:", err);
    const utter = new SpeechSynthesisUtterance(text);
    utter.onend = () => unlight("tts");
    speechSynthesis.speak(utter);
  }
}

/* ------------------------------------------------------------------ */
/* Speech in (Web Speech API)                                          */
/* ------------------------------------------------------------------ */
const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
if (!Recognition) {
  $("micBtn").disabled = true;
  $("micBtn").title = "Speech recognition is not supported in this browser";
} else {
  const rec = new Recognition();
  rec.lang = "en-US";
  rec.interimResults = false;
  rec.onresult = (event) => {
    const text = event.results[0][0].transcript;
    light("stt", 1200);
    $("input").value = text;
    $("micBtn").classList.remove("listening");
    $("composer").requestSubmit();
  };
  rec.onend = () => $("micBtn").classList.remove("listening");
  rec.onerror = () => $("micBtn").classList.remove("listening");
  $("micBtn").addEventListener("click", () => {
    if (serverSpeech.stt && navigator.mediaDevices && window.MediaRecorder) {
      recordViaServer();
      return;
    }
    $("micBtn").classList.add("listening");
    rec.start();
  });
}

/* Server STT: MediaRecorder capture -> POST /speech/transcribe.
 * Click once to start, again to stop; the platform returns the
 * (guardrail-screened) transcript and the composer submits it. Any
 * failure leaves the typed-input path untouched. */
let mediaRecorder = null;
let mediaChunks = [];
async function recordViaServer() {
  if (mediaRecorder && mediaRecorder.state === "recording") {
    mediaRecorder.stop();
    return;
  }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    mediaChunks = [];
    mediaRecorder = new MediaRecorder(stream);
    mediaRecorder.ondataavailable = (e) => mediaChunks.push(e.data);
    mediaRecorder.onstop = async () => {
      stream.getTracks().forEach((t) => t.stop());
      $("micBtn").classList.remove("listening");
      const blob = new Blob(mediaChunks, { type: mediaRecorder.mimeType || "audio/webm" });
      const form = new FormData();
      form.append("tenant", tenant());
      form.append("file", blob, "console-recording.webm");
      try {
        const resp = await fetch(`${apiBase()}/speech/transcribe`, { method: "POST", body: form });
        if (!resp.ok) throw new Error("transcribe " + resp.status);
        const data = await resp.json();
        light("stt", 1200);
        $("input").value = data.transcript;
        $("composer").requestSubmit();
      } catch (err) {
        console.warn("Server STT failed; type instead, or check the speech service:", err);
      }
    };
    mediaRecorder.start();
    $("micBtn").classList.add("listening");
  } catch (err) {
    console.warn("Microphone unavailable:", err);
  }
}

/* ------------------------------------------------------------------ */
/* Modes                                                               */
/* ------------------------------------------------------------------ */
async function sendChat(text, view) {
  lightHold("guardrails");
  lightHold("gateway");
  try {
    await streamChat(text, view);
  } catch (err) {
    // Streaming is the preferred surface, not a requirement: an older
    // browser without ReadableStream, a proxy that buffers SSE, or a
    // dropped connection all land here, and the plain endpoint
    // returns the same completion in one response. (An HTTP error
    // from the stream endpoint itself — guardrail block, rate limit —
    // is rendered by streamChat, not retried here: it would fail
    // identically on the plain endpoint.)
    console.warn("Streaming chat unavailable; falling back to /gateway/chat:", err);
    await plainChat(text, view);
  }
}

async function plainChat(text, view) {
  const resp = await fetch(apiBase() + "/gateway/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tenant: tenant(), user_message: text, prompt_name: "support-assistant", prompt_variables: { product: "NimbusDesk" } }),
  });
  const data = await resp.json().catch(() => ({}));
  unlight("guardrails"); unlight("gateway");
  if (!resp.ok) {
    view.bubble.textContent = "⚠ " + (data.detail?.message || data.detail || resp.statusText);
    return;
  }
  light("guardrails", 600);
  view.bubble.textContent = data.text;
  view.meta.textContent = `${data.provider} · ${data.model} · $${Number(data.cost_usd).toFixed(6)} · ${data.tokens_in}+${data.tokens_out} tokens`;
  setStats({ provider: data.provider, model: data.model, cost: data.cost_usd, trace: data.trace_id });
  await speak(data.text);
}

async function streamChat(text, view) {
  const resp = await fetch(apiBase() + "/gateway/chat/stream", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tenant: tenant(), user_message: text, prompt_name: "support-assistant", prompt_variables: { product: "NimbusDesk" } }),
  });
  if (!resp.ok) {
    const err = await resp.json().catch(() => ({}));
    unlight("guardrails"); unlight("gateway");
    view.bubble.textContent = "⚠ " + (err.detail?.message || err.detail || resp.statusText);
    return;
  }
  if (!resp.body || typeof resp.body.getReader !== "function") {
    throw new Error("ReadableStream unavailable in this browser");
  }
  light("guardrails", 600);
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let full = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const frames = buffer.split("\n\n");
    buffer = frames.pop();
    for (const frame of frames) {
      const line = frame.trim();
      if (!line.startsWith("data:")) continue;
      const event = JSON.parse(line.slice(5));
      if (event.type === "token") {
        full += event.text;
        view.bubble.textContent = full;
        messagesEl.scrollTop = messagesEl.scrollHeight;
      } else if (event.type === "done") {
        unlight("gateway");
        view.meta.textContent = `${event.provider} · ${event.model} · $${event.cost_usd.toFixed(6)} · ${event.tokens_in}+${event.tokens_out} tokens`;
        setStats({ provider: event.provider, model: event.model, cost: event.cost_usd, trace: event.trace_id });
      } else if (event.type === "error") {
        unlight("gateway");
        view.bubble.textContent = full + "\n⚠ " + event.detail;
      }
    }
  }
  await speak(full);
}

async function sendRag(text, view) {
  light("guardrails", 700);
  lightHold("rag");
  const resp = await fetch(apiBase() + "/rag/query", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tenant: tenant(), question: text, k: 4 }),
  });
  const data = await resp.json();
  unlight("rag");
  if (!resp.ok) {
    view.bubble.textContent = "⚠ " + (data.detail || resp.statusText);
    return;
  }
  view.bubble.textContent = data.answer;
  const sources = data.sources.map((s) => s.doc_id).filter((v, i, a) => a.indexOf(v) === i).join(", ");
  view.meta.textContent = `${data.provider} · ${data.model} · $${Number(data.cost_usd).toFixed(6)} · sources: ${sources || "none"}`;
  setStats({ provider: data.provider, model: data.model, cost: data.cost_usd, trace: data.trace_id });
  light("gateway", 700);
  await speak(data.answer);
}

let pendingThread = null;
async function sendAgent(text, view) {
  light("guardrails", 700);
  lightHold("rag");
  const resp = await fetch(apiBase() + "/agents/run", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tenant: tenant(), task: text }),
  });
  const data = await resp.json();
  unlight("rag");
  if (!resp.ok) {
    view.bubble.textContent = "⚠ " + (data.detail || resp.statusText);
    return;
  }
  view.bubble.textContent = data.answer;
  const tools = data.trace.map((s) => s.tool).join(" → ");
  view.meta.textContent = `agent · ${data.status} · steps: ${tools || "none"}`;
  setStats({ trace: data.trace_id });
  if (data.status === "needs_human" && data.thread_id) {
    pendingThread = data.thread_id;
    $("handoffBar").classList.remove("hidden");
  }
  if (data.survey_offer) renderSurvey(view, data);
  await speak(data.answer);
}

/* Post-resolution survey (Chapter 3): rendered only when the API
 * attaches an offer — which happens only for resolved conversations.
 * One click rates; the optional text box answers the one open
 * question. Submits to POST /surveys. */
function renderSurvey(view, data) {
  const box = document.createElement("div");
  box.className = "survey";
  const label = document.createElement("span");
  label.textContent = data.survey_offer.csat.label;
  box.appendChild(label);
  data.survey_offer.csat.scale.forEach((n) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = String(n);
    btn.addEventListener("click", async () => {
      const feedback = box.querySelector("input").value;
      await fetch(apiBase() + "/surveys", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          tenant: tenant(),
          conversation_id: data.thread_id || data.trace_id || "console",
          csat: n,
          feedback_text: feedback,
          resolved_confirmed: true,
        }),
      }).catch(() => {});
      box.textContent = "Thanks — feedback recorded.";
    });
    box.appendChild(btn);
  });
  const input = document.createElement("input");
  input.type = "text";
  input.placeholder = data.survey_offer.feedback.label;
  box.appendChild(input);
  view.bubble.appendChild(box);
}

async function resumeAgent(approved) {
  if (!pendingThread) return;
  const view = addMessage("assistant", "");
  const resp = await fetch(apiBase() + "/agents/resume", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ thread_id: pendingThread, approved }),
  });
  const data = await resp.json();
  pendingThread = null;
  $("handoffBar").classList.add("hidden");
  view.bubble.textContent = resp.ok ? data.answer : "⚠ " + (data.detail || resp.statusText);
  if (resp.ok) await speak(data.answer);
}
$("approveBtn").addEventListener("click", () => resumeAgent(true));
$("declineBtn").addEventListener("click", () => resumeAgent(false));

/* ------------------------------------------------------------------ */
/* Composer + settings                                                 */
/* ------------------------------------------------------------------ */
$("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = $("input").value.trim();
  if (!text) return;
  $("input").value = "";
  addMessage("user", text);
  const view = addMessage("assistant", "…");
  const mode = $("mode").value;
  try {
    if (mode === "chat") await sendChat(text, view);
    else if (mode === "rag") await sendRag(text, view);
    else await sendAgent(text, view);
  } catch (err) {
    view.bubble.textContent = "⚠ " + err.message;
    unlight("gateway"); unlight("rag");
  }
});

$("settingsBtn").addEventListener("click", () => $("settings").classList.toggle("hidden"));

addMessage(
  "assistant",
  "Hi — I'm the AgentGate demo bot. Everything you send runs through the real platform: guardrails, the LLM gateway (routing, fallback, cost ledger), the Prompt Library, and — in RAG/Agent modes — retrieval and the LangGraph agent. Pick a tenant and a mode, type, or tap the mic and talk."
);

/* ------------------------------------------------------------------ */
/* Knowledge base panel — inject articles into the tenant's store     */
/* ------------------------------------------------------------------ */
async function kbRefresh() {
  const list = $("kbList");
  try {
    const resp = await fetch(`${apiBase()}/rag/articles?tenant=${encodeURIComponent(tenant())}`);
    const data = await resp.json();
    list.innerHTML = "";
    if (!data.articles.length) {
      const li = document.createElement("li");
      li.className = "kb-empty";
      li.textContent = "No injected articles for this tenant yet.";
      list.appendChild(li);
      return;
    }
    for (const a of data.articles) {
      const li = document.createElement("li");
      const label = document.createElement("span");
      label.textContent = `${a.title} — ${a.chunks} chunk${a.chunks === 1 ? "" : "s"} [${a.id}]`;
      const del = document.createElement("button");
      del.type = "button";
      del.textContent = "Delete";
      del.addEventListener("click", async () => {
        await fetch(`${apiBase()}/rag/articles/${encodeURIComponent(a.id)}?tenant=${encodeURIComponent(tenant())}`, { method: "DELETE" });
        kbRefresh();
      });
      li.append(label, del);
      list.appendChild(li);
    }
  } catch (err) {
    list.innerHTML = "";
    const li = document.createElement("li");
    li.className = "kb-empty";
    li.textContent = "Knowledge base unavailable (API offline?).";
    list.appendChild(li);
  }
}

$("kbAdd").addEventListener("click", async () => {
  const title = $("kbTitle").value.trim();
  const text = $("kbText").value.trim();
  if (!title || !text) {
    addMessage("assistant", "Knowledge base: give the article a title and some text first.");
    return;
  }
  const resp = await fetch(apiBase() + "/rag/articles", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tenant: tenant(), title, text }),
  });
  if (!resp.ok) {
    addMessage("assistant", `Knowledge base: the API rejected that article (${resp.status}).`);
    return;
  }
  const data = await resp.json();
  $("kbTitle").value = "";
  $("kbText").value = "";
  $("kbFile").value = "";
  addMessage("assistant", `Added “${data.title}” to ${data.tenant}'s knowledge base as [${data.id}] (${data.chunks} chunks). Switch to RAG mode and ask about it.`);
  kbRefresh();
});

$("kbFile").addEventListener("change", () => {
  const file = $("kbFile").files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    $("kbText").value = String(reader.result || "");
    if (!$("kbTitle").value.trim()) {
      $("kbTitle").value = file.name.replace(/\.(md|txt)$/i, "").replace(/[-_]+/g, " ");
    }
  };
  reader.readAsText(file);
});

$("tenant").addEventListener("change", kbRefresh);
kbRefresh();
