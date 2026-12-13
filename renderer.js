/**
 * PhantomCue - Renderer Engine
 * Reliable WASAPI Loopback (YouTube/Zoom/Teams) + Mic + Mixed Audio,
 * Live Device Switching, Responsive Controls, and Auto-Synced Context
 */

// Global State
let audioContext = null;
let activeStreams = [];
let audioNode = null;
let silentGain = null;
let analyserNode = null;
let animFrameId = null;
let copilotSocket = null;
let isListening = false;
let isStartingCapture = false;
let currentQuestion = "";
let hasLiveTranscript = false;
let currentAnswer = "";
let currentEngine = "groq";
let isProcessing = false;
let processingWatchdog = null;
let autoSubmitTimer = null;
let backendSynced = false;
let chunksSentCount = 0;
let chunksDroppedCount = 0;
let isAnsweringPaused = false;
let speechActive = false;

// Backend API Base
const API_BASE = "http://127.0.0.1:8000";
const WS_BASE = "ws://127.0.0.1:8000/ws/copilot";

// DOM Elements
const tabLive = document.getElementById("tabLive");
const tabSetup = document.getElementById("tabSetup");
const viewLive = document.getElementById("viewLive");
const viewSetup = document.getElementById("viewSetup");

const btnStartCopilot = document.getElementById("btnStartCopilot");
const btnStopCopilot = document.getElementById("btnStopCopilot");
const btnListenNext = document.getElementById("btnListenNext");
const btnPauseResume = document.getElementById("btnPauseResume");
const btnSubmitQuestion = document.getElementById("btnSubmitQuestion");
const btnClearCopilot = document.getElementById("btnClearCopilot");
const liveIndicator = document.getElementById("liveIndicator");
const statusMessage = document.getElementById("statusMessage");
const engineBadge = document.getElementById("engineBadge");
const modelBadge = document.getElementById("modelBadge");
const meterFill = document.getElementById("meterFill");

// Backend connectivity indicator
const backendStatus = document.createElement("span");
backendStatus.id = "backendStatus";
backendStatus.style.cssText = "display:inline-flex;align-items:center;gap:6px;font-size:11px;font-weight:700;margin-left:8px;";
const backendDot = document.createElement("span");
backendDot.style.cssText = "width:8px;height:8px;border-radius:50%;background:#64748b;";
const backendLabel = document.createElement("span");
backendLabel.textContent = "Backend: connecting...";
backendStatus.appendChild(backendDot);
backendStatus.appendChild(backendLabel);
statusMessage.parentNode?.insertBefore(backendStatus, statusMessage.nextSibling);
const audioSourceSelect = document.getElementById("audioSourceSelect");
const micDeviceSelect = document.getElementById("micDeviceSelect");
const opacitySlider = document.getElementById("opacitySlider");
const opacityValue = document.getElementById("opacityValue");
const liveQuestion = document.getElementById("liveQuestion");

const liveAnswer = document.getElementById("liveAnswer");
const manualQuestionInput = document.getElementById("manualQuestionInput");
const btnAskManual = document.getElementById("btnAskManual");

const btnToneStandard = document.getElementById("btnToneStandard");
const btnToneConcise = document.getElementById("btnToneConcise");
const btnToneTechnical = document.getElementById("btnToneTechnical");
let currentTone = "standard";

// Setup Elements
const radioEngineGroq = document.getElementById("radioEngineGroq");
const radioEngineDeepgram = document.getElementById("radioEngineDeepgram");
const modelSelect = document.getElementById("modelSelect");
const resumeFileInput = document.getElementById("resumeFileInput");
const btnBrowseResume = document.getElementById("btnBrowseResume");
const resumeStatus = document.getElementById("resumeStatus");
const jobDescriptionInput = document.getElementById("jobDescriptionInput");
const groqKeyInput = document.getElementById("groqKeyInput");
const deepgramKeyInput = document.getElementById("deepgramKeyInput");
const targetRoleInput = document.getElementById("targetRoleInput");
const additionalInfoInput = document.getElementById("additionalInfoInput");
const btnSaveSetup = document.getElementById("btnSaveSetup");
const setupFeedback = document.getElementById("setupFeedback");

// -------------------------------------------------------------
// In-Memory AudioWorklet (16kHz Mono Int16 PCM Downsampler)
// -------------------------------------------------------------
const WORKLET_CODE = `
class DownsamplerProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.ratio = sampleRate / 16000;
    this.pcmBuffer = [];
    this.CHUNK_SIZE = 2048;
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || !input[0] || input[0].length === 0) return true;

    const ch0 = input[0];
    const ch1 = input.length > 1 ? input[1] : null;
    const inLen = ch0.length;
    const outLen = Math.floor(inLen / this.ratio);

    for (let i = 0; i < outLen; i++) {
      const src = i * this.ratio;
      const i0 = Math.floor(src);
      const i1 = Math.min(i0 + 1, inLen - 1);
      const frac = src - i0;
      let s = ch0[i0] + frac * (ch0[i1] - ch0[i0]);
      if (ch1) {
        const s1 = ch1[i0] + frac * (ch1[i1] - ch1[i0]);
        s = (s + s1) * 0.5;
      }
      const clamped = Math.max(-1.0, Math.min(1.0, s));
      const sample = clamped < 0 ? clamped * 0x8000 : clamped * 0x7FFF;
      this.pcmBuffer.push(sample);
    }

    while (this.pcmBuffer.length >= this.CHUNK_SIZE) {
      const chunk = this.pcmBuffer.splice(0, this.CHUNK_SIZE);
      const pcm16 = new Int16Array(chunk);
      this.port.postMessage(pcm16.buffer, [pcm16.buffer]);
    }

    return true;
  }
}
registerProcessor('downsampler-processor', DownsamplerProcessor);
`;

// -------------------------------------------------------------
// Initialization & Local Storage Sync
// -------------------------------------------------------------
document.addEventListener("DOMContentLoaded", async () => {
  if (localStorage.getItem("phantom_groq_key")) groqKeyInput.value = localStorage.getItem("phantom_groq_key");
  if (localStorage.getItem("phantom_deepgram_key")) deepgramKeyInput.value = localStorage.getItem("phantom_deepgram_key");
  if (localStorage.getItem("phantom_job_desc")) jobDescriptionInput.value = localStorage.getItem("phantom_job_desc");
  if (localStorage.getItem("phantom_target_role")) targetRoleInput.value = localStorage.getItem("phantom_target_role");
  if (localStorage.getItem("phantom_groq_model") && modelSelect) modelSelect.value = localStorage.getItem("phantom_groq_model");
  if (localStorage.getItem("phantom_audio_source") && audioSourceSelect) {
    audioSourceSelect.value = localStorage.getItem("phantom_audio_source");
  }
  if (localStorage.getItem("phantom_additional_info") && additionalInfoInput) {
    additionalInfoInput.value = localStorage.getItem("phantom_additional_info");
  }
  if (localStorage.getItem("phantom_stt_engine")) {
    currentEngine = localStorage.getItem("phantom_stt_engine");
    if (currentEngine === "deepgram" && radioEngineDeepgram) radioEngineDeepgram.checked = true;
    else if (radioEngineGroq) radioEngineGroq.checked = true;
  }

  updateEngineBadge();
  updateMicDropdownVisibility();

  if (btnListenNext) {
    btnListenNext.addEventListener("click", () => resumeForNextQuestion());
  }

  if (btnPauseResume) {
    btnPauseResume.addEventListener("click", () => {
      if (isAnsweringPaused) {
        resumeForNextQuestion();
      } else {
        enterAnsweringPause();
      }
    });
  }

  tabLive.addEventListener("click", () => switchTab("live"));
  tabSetup.addEventListener("click", () => switchTab("setup"));

  // Switch audio source immediately on dropdown change
  audioSourceSelect.addEventListener("change", async () => {
    localStorage.setItem("phantom_audio_source", audioSourceSelect.value);
    updateMicDropdownVisibility();
    if (isListening) {
      stopAudioCapture(true);
      await startAudioCapture();
    }
  });

  // Switch microphone device immediately on dropdown change
  micDeviceSelect.addEventListener("change", async () => {
    localStorage.setItem("phantom_mic_device", micDeviceSelect.value);
    if (isListening && (audioSourceSelect.value === "mic" || audioSourceSelect.value === "both")) {
      stopAudioCapture(true);
      await startAudioCapture();
    }
  });

  additionalInfoInput.addEventListener("input", () => {
    localStorage.setItem("phantom_additional_info", additionalInfoInput.value.trim());
  });

  // Opacity / transparency control
  if (opacitySlider && opacityValue) {
    const savedOpacity = localStorage.getItem("phantom_opacity");
    if (savedOpacity) {
      opacitySlider.value = savedOpacity;
      opacityValue.textContent = savedOpacity + "%";
    }
    opacitySlider.addEventListener("input", (e) => {
      const val = parseFloat(e.target.value) / 100;
      opacityValue.textContent = e.target.value + "%";
      localStorage.setItem("phantom_opacity", e.target.value);
      if (window.phantomCue && window.phantomCue.setOpacity) {
        window.phantomCue.setOpacity(val);
      }
    });
    if (window.phantomCue && window.phantomCue.setOpacity) {
      window.phantomCue.setOpacity(parseFloat(opacitySlider.value) / 100);
    }
  }

  setupToneControls();

  await enumerateMicrophones();
  await checkBackendHealth();
  initWebSocket();
});

function updateMicDropdownVisibility() {
  const showMic = audioSourceSelect.value === "mic" || audioSourceSelect.value === "both";
  micDeviceSelect.style.display = showMic ? "inline-block" : "none";
}

async function enumerateMicrophones() {
  try {
    const devices = await navigator.mediaDevices.enumerateDevices();
    const audioInputs = devices.filter(d => d.kind === "audioinput");
    if (audioInputs.length > 0 && micDeviceSelect) {
      const savedMicId = localStorage.getItem("phantom_mic_device");
      micDeviceSelect.innerHTML = "";
      let realtekId = null;
      let savedExists = false;

      audioInputs.forEach((device, idx) => {
        const opt = document.createElement("option");
        opt.value = device.deviceId;
        opt.textContent = device.label || `Microphone ${idx + 1}`;
        micDeviceSelect.appendChild(opt);
        if (savedMicId && device.deviceId === savedMicId) savedExists = true;
        if (!realtekId && device.label && device.label.toLowerCase().includes("realtek")) {
          realtekId = device.deviceId;
        }
      });

      if (savedExists) {
        micDeviceSelect.value = savedMicId;
      } else if (realtekId) {
        micDeviceSelect.value = realtekId;
      } else if (audioInputs[0]) {
        micDeviceSelect.value = audioInputs[0].deviceId;
      }
      localStorage.setItem("phantom_mic_device", micDeviceSelect.value);
    }
  } catch (err) {
    console.warn("Could not enumerate audio devices:", err);
  }
}

async function syncSavedContextToBackend() {
  if (backendSynced) return;
  const payload = {};
  const groqKey = localStorage.getItem("phantom_groq_key");
  const deepgramKey = localStorage.getItem("phantom_deepgram_key");
  const jdText = localStorage.getItem("phantom_job_desc");
  const targetRole = localStorage.getItem("phantom_target_role");
  const additionalInfo = localStorage.getItem("phantom_additional_info");
  const sttEngine = localStorage.getItem("phantom_stt_engine");
  const chosenModel = localStorage.getItem("phantom_groq_model");

  if (groqKey) payload.groq_api_key = groqKey;
  if (deepgramKey) payload.deepgram_api_key = deepgramKey;
  if (jdText) payload.job_description = jdText;
  if (targetRole) payload.target_role = targetRole;
  if (additionalInfo) payload.additional_info = additionalInfo;
  if (sttEngine) payload.stt_engine = sttEngine;
  if (chosenModel) payload.groq_model = chosenModel;

  if (Object.keys(payload).length === 0) {
    backendSynced = true;
    return;
  }

  try {
    const res = await fetch(`${API_BASE}/api/context`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    if (res.ok) {
      backendSynced = true;
      console.log("[PhantomCue] Synced saved keys & context to backend.");
      if (copilotSocket && copilotSocket.readyState === WebSocket.OPEN) {
        copilotSocket.send(JSON.stringify({ type: "reconnect_stt" }));
      }
      fetchActiveGroqModels();
    }
  } catch (e) {
    console.warn("Context sync deferred:", e.message);
  }
}

async function fetchActiveGroqModels() {
  try {
    const res = await fetch(`${API_BASE}/api/models`);
    if (res.ok) {
      const data = await res.json();
      if (data.models && data.models.length > 0 && modelSelect) {
        modelSelect.innerHTML = `<option value="auto">Auto-Select Best Active Model (Recommended)</option>`;
        data.models.forEach(m => {
          const opt = document.createElement("option");
          opt.value = m;
          opt.textContent = m;
          modelSelect.appendChild(opt);
        });
        const saved = localStorage.getItem("phantom_groq_model");
        if (saved) modelSelect.value = saved;
      }
    }
  } catch (e) {
    console.warn("Could not fetch models:", e);
  }
}

function updateEngineBadge() {
  if (currentEngine === "groq") {
    engineBadge.textContent = "STT: Groq Whisper";
    engineBadge.style.color = "#38bdf8";
  } else {
    engineBadge.textContent = "STT: Deepgram Nova-2";
    engineBadge.style.color = "#34d399";
  }
}

function switchTab(tabName) {
  if (tabName === "live") {
    tabLive.classList.add("active");
    tabSetup.classList.remove("active");
    viewLive.style.display = "flex";
    viewSetup.style.display = "none";
  } else {
    tabSetup.classList.add("active");
    tabLive.classList.remove("active");
    viewLive.style.display = "none";
    viewSetup.style.display = "flex";
    fetchActiveGroqModels();
  }
}

async function checkBackendHealth() {
  try {
    const res = await fetch(`${API_BASE}/api/status`);
    if (res.ok) {
      const data = await res.json();
      await syncSavedContextToBackend();
      // Update backend status indicator
      const dot = document.getElementById("backendStatus")?.querySelector("span");
      const label = document.getElementById("backendStatus")?.querySelector("span:last-child");
      if (dot) dot.style.background = "#10b981";
      if (label) label.textContent = "Backend: Online";
      if (data.has_resume) {
        resumeStatus.textContent = `✅ Resume active (${data.resume_length} chars)`;
        resumeStatus.style.color = "#34d399";
        // Show extracted entities
        const ents = data.resume_entities || {};
        const entList = [];
        if (ents.companies?.length) entList.push(`Companies: ${ents.companies.slice(0,3).join(", ")}`);
        if (ents.roles?.length) entList.push(`Roles: ${ents.roles.slice(0,3).join(", ")}`);
        if (ents.technologies?.length) entList.push(`Tech: ${ents.technologies.slice(0,3).join(", ")}`);
        if (entList.length > 0) {
          resumeStatus.textContent += ` | ${entList.join(" • ")}`;
        }
      }
      if (data.stt_engine) {
        currentEngine = data.stt_engine;
        updateEngineBadge();
      }
      if (data.model && modelBadge) {
        modelBadge.textContent = `Model: ${data.model}`;
      }
      fetchActiveGroqModels();
    }
  } catch (e) {
    const dot = document.getElementById("backendStatus")?.querySelector("span");
    const label = document.getElementById("backendStatus")?.querySelector("span:last-child");
    if (dot) dot.style.background = "#ef4444";
    if (label) label.textContent = "Backend: Offline — Start Python backend first";
    setTimeout(checkBackendHealth, 1200);
  }
}

// -------------------------------------------------------------
// Resume & Setup Actions
// -------------------------------------------------------------
btnBrowseResume.addEventListener("click", async () => {
  if (window.phantomCue && window.phantomCue.selectResumeFile) {
    const fileResult = await window.phantomCue.selectResumeFile();
    if (fileResult) uploadResumeData(fileResult);
  } else {
    resumeFileInput.click();
  }
});

resumeFileInput.addEventListener("change", (e) => {
  if (e.target.files && e.target.files[0]) {
    const file = e.target.files[0];
    const formData = new FormData();
    formData.append("file", file);
    sendResumeFormData(formData, file.name);
  }
});

async function uploadResumeData(fileResult) {
  resumeStatus.textContent = `Uploading ${fileResult.name}...`;
  resumeStatus.style.color = "#38bdf8";

  const byteChars = atob(fileResult.data);
  const byteNumbers = new Array(byteChars.length);
  for (let i = 0; i < byteChars.length; i++) byteNumbers[i] = byteChars.charCodeAt(i);
  const byteArray = new Uint8Array(byteNumbers);
  const blob = new Blob([byteArray], { type: fileResult.isPdf ? "application/pdf" : "text/plain" });

  const formData = new FormData();
  formData.append("file", blob, fileResult.name);
  sendResumeFormData(formData, fileResult.name);
}

async function sendResumeFormData(formData, fileName) {
  try {
    const res = await fetch(`${API_BASE}/api/upload-resume`, { method: "POST", body: formData });
    const result = await res.json();
    if (res.ok) {
      resumeStatus.textContent = `✅ Loaded "${fileName}" (${result.characters_extracted} chars)`;
      resumeStatus.style.color = "#34d399";
    } else {
      resumeStatus.textContent = `❌ ${result.detail || "Upload failed"}`;
      resumeStatus.style.color = "#f87171";
    }
  } catch (err) {
    resumeStatus.textContent = `❌ Error: ${err.message}`;
    resumeStatus.style.color = "#f87171";
  }
}

btnSaveSetup.addEventListener("click", async () => {
  const groqKey = groqKeyInput.value.trim();
  const deepgramKey = deepgramKeyInput.value.trim();
  const jdText = jobDescriptionInput.value.trim();
  const targetRole = targetRoleInput.value.trim();
  const additionalInfo = additionalInfoInput ? additionalInfoInput.value.trim() : "";
  const chosenModel = modelSelect ? modelSelect.value : "auto";
  const selectedEngine = radioEngineDeepgram && radioEngineDeepgram.checked ? "deepgram" : "groq";

  currentEngine = selectedEngine;
  localStorage.setItem("phantom_groq_key", groqKey);
  localStorage.setItem("phantom_deepgram_key", deepgramKey);
  localStorage.setItem("phantom_job_desc", jdText);
  localStorage.setItem("phantom_target_role", targetRole);
  localStorage.setItem("phantom_additional_info", additionalInfo);
  localStorage.setItem("phantom_groq_model", chosenModel);
  localStorage.setItem("phantom_stt_engine", selectedEngine);

  updateEngineBadge();

  try {
    // First, validate the Groq API key if provided
    if (groqKey) {
      const keyTest = await fetch(`${API_BASE}/api/test-groq-key`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ groq_api_key: groqKey }),
      });
      const keyResult = await keyTest.json();
      if (!keyResult.valid) {
        setupFeedback.textContent = `❌ ${keyResult.error}`;
        setupFeedback.style.color = "#f87171";
        return;
      }
      console.log(`[PhantomCue] Groq key validated: ${keyResult.models_count} models available`);
    }

    const res = await fetch(`${API_BASE}/api/context`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        job_description: jdText,
        target_role: targetRole,
        additional_info: additionalInfo,
        groq_api_key: groqKey,
        deepgram_api_key: deepgramKey,
        stt_engine: selectedEngine,
        groq_model: chosenModel
      })
    });

    if (res.ok) {
      backendSynced = true;
      setupFeedback.textContent = "✅ Saved! Copilot is ready.";
      setupFeedback.style.color = "#34d399";
      if (copilotSocket && copilotSocket.readyState === WebSocket.OPEN) {
        copilotSocket.send(JSON.stringify({ type: "reconnect_stt" }));
      }
      fetchActiveGroqModels();
      setTimeout(() => {
        setupFeedback.textContent = "";
        switchTab("live");
      }, 700);
    } else {
      setupFeedback.textContent = "❌ Failed to save context.";
      setupFeedback.style.color = "#f87171";
    }
  } catch (err) {
    setupFeedback.textContent = `❌ Error: ${err.message}`;
    setupFeedback.style.color = "#f87171";
  }
});

function setupToneControls() {
  const tones = [
    { btn: btnToneStandard, val: "standard" },
    { btn: btnToneConcise, val: "concise" },
    { btn: btnToneTechnical, val: "deep_technical" }
  ];

  tones.forEach(({ btn, val }) => {
    btn.addEventListener("click", () => {
      tones.forEach(t => t.btn.classList.remove("active-tone"));
      btn.classList.add("active-tone");
      currentTone = val;
      if (hasLiveTranscript && currentQuestion) {
        submitQuestion(currentQuestion);
      }
    });
  });
}

// -------------------------------------------------------------
// WebSocket Connection to Backend
// -------------------------------------------------------------
function initWebSocket() {
  copilotSocket = new WebSocket(WS_BASE);

  copilotSocket.onopen = async () => {
    console.log("[PhantomCue] WebSocket connected to backend copilot at", WS_BASE);
    const dot = document.getElementById("backendStatus")?.querySelector("span");
    const label = document.getElementById("backendStatus")?.querySelector("span:last-child");
    if (dot) dot.style.background = "#10b981";
    if (label) label.textContent = "Backend: Online";
    await syncSavedContextToBackend();
    if (!isListening && !isStartingCapture) {
      startAudioCapture();
    }
  };

  copilotSocket.onmessage = (event) => {
    try {
      const data = JSON.parse(event.data);
      handleWebSocketMessage(data);
    } catch (e) {
      console.error("Error parsing WS message:", e);
    }
  };

  copilotSocket.onclose = () => {
    const dot = document.getElementById("backendStatus")?.querySelector("span");
    const label = document.getElementById("backendStatus")?.querySelector("span:last-child");
    if (dot) dot.style.background = "#ef4444";
    if (label) label.textContent = "Backend: Offline — reconnecting...";
    setTimeout(initWebSocket, 2000);
  };

  copilotSocket.onerror = (err) => {
    const dot = document.getElementById("backendStatus")?.querySelector("span");
    const label = document.getElementById("backendStatus")?.querySelector("span:last-child");
    if (dot) dot.style.background = "#ef4444";
    if (label) label.textContent = "Backend: Connection error";
    console.error("[PhantomCue] WebSocket error:", err);
  };
}

function clearProcessingWatchdog() {
  if (processingWatchdog) {
    clearTimeout(processingWatchdog);
    processingWatchdog = null;
  }
}

function enterAnsweringPause() {
  if (!isListening) return;
  isAnsweringPaused = true;
  speechActive = false;
  if (autoSubmitTimer) {
    clearTimeout(autoSubmitTimer);
    autoSubmitTimer = null;
  }
  if (copilotSocket && copilotSocket.readyState === WebSocket.OPEN) {
    copilotSocket.send(JSON.stringify({ type: "pause_stt" }));
  }
  if (btnListenNext) btnListenNext.style.display = "inline-flex";
  if (btnPauseResume) {
    btnPauseResume.style.display = "inline-flex";
    btnPauseResume.textContent = "▶ Resume";
    btnPauseResume.title = "Resume listening (Shift+Alt+P or Alt+Shift+L)";
  }
  liveIndicator.classList.remove("pulsing");
  statusMessage.textContent = "🔇 Paused while you answer — Click '▶ Resume' or '▶ Listen Next' (or Alt+Shift+L) when done";
}

function resumeForNextQuestion() {
  if (!isListening) return;
  isAnsweringPaused = false;
  speechActive = false;
  currentQuestion = "";
  hasLiveTranscript = false;
  if (autoSubmitTimer) {
    clearTimeout(autoSubmitTimer);
    autoSubmitTimer = null;
  }
  if (copilotSocket && copilotSocket.readyState === WebSocket.OPEN) {
    copilotSocket.send(JSON.stringify({ type: "resume_stt" }));
  }
  if (btnListenNext) btnListenNext.style.display = "none";
  if (btnPauseResume) {
    btnPauseResume.style.display = "none";
    btnPauseResume.textContent = "⏸️ Pause";
    btnPauseResume.title = "Pause listening (Shift+Alt+P)";
  }
  liveIndicator.classList.add("pulsing");
  if (!isProcessing && liveQuestion) {
    liveQuestion.textContent = "Listening for next question...";
    liveQuestion.classList.remove("transcribing");
  }
  statusMessage.textContent = "🎙️ Listening for next interviewer question...";
}

function looksIncompleteQuestion(text) {
  const clean = text.trim();
  if (!clean) return true;
  if (/[,;:\-]$/.test(clean)) return true;
  const words = clean.toLowerCase().replace(/[^\w\s']/g, "").split(/\s+/).filter(Boolean);
  if (words.length < 4 && !/[?.]$/.test(clean)) return true;
  const trailingConnectors = new Set([
    "and", "or", "but", "between", "of", "the", "a", "an", "to", "in", "on",
    "for", "with", "from", "by", "about", "like", "versus", "vs", "is", "are",
    "was", "were", "do", "does", "did", "can", "could", "would", "should",
    "what", "how", "why", "which", "who", "where", "when", "that", "this"
  ]);
  const lastWord = words[words.length - 1];
  return trailingConnectors.has(lastWord);
}

function scheduleAutoSubmit() {
  if (autoSubmitTimer) {
    clearTimeout(autoSubmitTimer);
    autoSubmitTimer = null;
  }
  const text = currentQuestion.trim();
  if (text.length <= 4) return;

  const waitMs = looksIncompleteQuestion(text) ? 3000 : 1500;
  autoSubmitTimer = setTimeout(() => {
    if (!isProcessing && !isAnsweringPaused && hasLiveTranscript && currentQuestion.trim().length > 4) {
      submitQuestion(currentQuestion);
    }
  }, waitMs);
}

function handleWebSocketMessage(data) {
  switch (data.type) {
    case "status":
      if (!isAnsweringPaused) {
        statusMessage.textContent = data.message;
      }
      if (data.message.includes("Groq Whisper")) {
        currentEngine = "groq";
        updateEngineBadge();
      }
      break;

    case "speech_activity":
      speechActive = Boolean(data.active);
      if (speechActive) {
        if (autoSubmitTimer) {
          clearTimeout(autoSubmitTimer);
          autoSubmitTimer = null;
        }
      } else {
        // Speech stopped — trigger auto-submit after a short delay
        if (!isProcessing && !isAnsweringPaused && hasLiveTranscript && currentQuestion.trim().length > 4) {
          autoSubmitTimer = setTimeout(() => {
            if (!isProcessing && !isAnsweringPaused && hasLiveTranscript && currentQuestion.trim().length > 4) {
              submitQuestion(currentQuestion);
            }
          }, 1000);
        }
      }
      if (!isProcessing && !isAnsweringPaused && liveQuestion) {
        liveQuestion.classList.add("transcribing");
        if (!hasLiveTranscript) {
          liveQuestion.textContent = "Listening to question...";
        }
      } else if (hasLiveTranscript && !isProcessing && !isAnsweringPaused) {
        scheduleAutoSubmit();
      }
      break;

    case "transcript_interim":
      currentQuestion = data.text;
      hasLiveTranscript = true;
      liveQuestion.textContent = data.text;
      liveQuestion.classList.add("transcribing");
      break;

    case "transcript_final":
      currentQuestion = data.text;
      hasLiveTranscript = true;
      liveQuestion.textContent = data.text;
      liveQuestion.classList.remove("transcribing");
      if (!isProcessing && !isAnsweringPaused && !speechActive) {
        scheduleAutoSubmit();
      }
      break;

    case "answer_start":
      if (autoSubmitTimer) {
        clearTimeout(autoSubmitTimer);
        autoSubmitTimer = null;
      }
      currentAnswer = "";
      liveAnswer.innerHTML = '<span class="cursor">● Generating natural answer...</span>';
      isProcessing = true;
      clearProcessingWatchdog();
      processingWatchdog = setTimeout(() => {
        isProcessing = false;
      }, 25000);

      currentQuestion = "";
      hasLiveTranscript = false;
      if (copilotSocket && copilotSocket.readyState === WebSocket.OPEN) {
        copilotSocket.send(JSON.stringify({ type: "reset_transcript" }));
      }
      enterAnsweringPause();
      if (liveQuestion) {
        liveQuestion.textContent = data.question || "Answering...";
        liveQuestion.classList.remove("transcribing");
      }
      break;

    case "answer_chunk":
      currentAnswer += data.token;
      liveAnswer.innerHTML = formatTeleprompter(currentAnswer) + '<span class="blinking-cursor">▋</span>';
      liveAnswer.scrollTop = liveAnswer.scrollHeight;
      break;

    case "answer_done":
      liveAnswer.innerHTML = formatTeleprompter(currentAnswer);
      if (data.model_used && modelBadge) {
        modelBadge.textContent = `Model: ${data.model_used}`;
      }
      isProcessing = false;
      clearProcessingWatchdog();
      currentQuestion = "";
      hasLiveTranscript = false;
      if (liveQuestion) {
        liveQuestion.textContent = isAnsweringPaused
          ? "Paused while you answer — click '▶ Listen Next' (or Alt+Shift+L) for next question"
          : "Listening for next question...";
        liveQuestion.classList.remove("transcribing");
      }
      break;

    case "error":
      isProcessing = false;
      clearProcessingWatchdog();
      liveAnswer.innerHTML = `<div class="error-banner" style="color: #f87171; background: rgba(239, 68, 68, 0.12); padding: 6px; border-radius: 4px;">${data.message}</div>`;
      break;

    case "cleared":
      isProcessing = false;
      clearProcessingWatchdog();
      currentQuestion = "";
      hasLiveTranscript = false;
      currentAnswer = "";
      if (isAnsweringPaused && isListening) {
        resumeForNextQuestion();
      }
      liveQuestion.textContent = "Listening for interviewer audio...";
      liveAnswer.innerHTML = '<span class="placeholder">Your tailored, natural spoken answer will stream here live...</span>';
      break;
  }
}

function escapeHtml(str) {
  return str
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function formatTeleprompter(text) {
  const safe = escapeHtml(text);
  return safe
    .replace(/\*\*(.*?)\*\*/g, '<strong class="highlight">$1</strong>')
    .replace(/\n\n+/g, '</p><p class="teleprompter-para">')
    .replace(/\n/g, '<br>');
}

// -------------------------------------------------------------
// Audio Pipeline: Loopback (YouTube/Zoom), Mic, or Mixed Both
// -------------------------------------------------------------
btnStartCopilot.addEventListener("click", () => startAudioCapture());
btnStopCopilot.addEventListener("click", () => stopAudioCapture(false));

async function getMicrophoneStream() {
  const selectedId = micDeviceSelect ? micDeviceSelect.value : "default";
  const attempts = [];

  if (selectedId && selectedId !== "default") {
    attempts.push({
      audio: { deviceId: { exact: selectedId }, echoCancellation: false, autoGainControl: true, noiseSuppression: false }
    });
    attempts.push({
      audio: { deviceId: { ideal: selectedId }, echoCancellation: false, autoGainControl: true, noiseSuppression: false }
    });
  }
  attempts.push({ audio: true });

  let lastErr = null;
  for (const constraints of attempts) {
    try {
      const stream = await navigator.mediaDevices.getUserMedia(constraints);
      if (stream && stream.getAudioTracks().length > 0) {
        return stream;
      }
    } catch (err) {
      lastErr = err;
      console.warn("[PhantomCue] Mic attempt failed, trying fallback:", err.name, err.message);
    }
  }
  throw lastErr || new Error("No microphone audio track available");
}

async function getLoopbackStream() {
  const stream = await navigator.mediaDevices.getDisplayMedia({
    video: true,
    audio: {
      echoCancellation: false,
      noiseSuppression: false,
      autoGainControl: false
    }
  });
  if (!stream || stream.getAudioTracks().length === 0) {
    if (stream) stream.getTracks().forEach(t => t.stop());
    throw new Error("No system loopback audio track returned");
  }
  // CRITICAL: Do NOT call t.stop() on the video track! Stopping it kills WASAPI loopback on Windows.
  stream.getVideoTracks().forEach(t => { t.enabled = false; });
  return stream;
}

async function startAudioCapture() {
  if (isStartingCapture) return;
  isStartingCapture = true;

  const chosenSource = audioSourceSelect ? audioSourceSelect.value : "loopback";
  localStorage.setItem("phantom_audio_source", chosenSource);

  try {
    statusMessage.textContent = `Starting ${chosenSource === "loopback" ? "System Audio" : chosenSource === "mic" ? "Laptop Mic" : "Mic + System"}...`;

    // Pre-flight: ensure WebSocket is connected to backend
    if (!copilotSocket || copilotSocket.readyState !== WebSocket.OPEN) {
      throw new Error("Backend not connected. Start the Python backend (port 8000) first.");
    }

    audioContext = new (window.AudioContext || window.webkitAudioContext)();
    if (audioContext.state === "suspended") {
      await audioContext.resume();
    }

    silentGain = audioContext.createGain();
    silentGain.gain.value = 0.0;
    silentGain.connect(audioContext.destination);

    analyserNode = audioContext.createAnalyser();
    analyserNode.fftSize = 256;

    // Mix bus so 1 or 2 sources both feed analyserNode and PCM downsampler cleanly
    const mixBus = audioContext.createGain();
    mixBus.gain.value = 1.0;
    mixBus.connect(analyserNode);

    activeStreams = [];
    const labels = [];

    if (chosenSource === "loopback") {
      try {
        const sysStream = await getLoopbackStream();
        activeStreams.push(sysStream);
        const sysNode = audioContext.createMediaStreamSource(sysStream);
        sysNode.connect(mixBus);
        labels.push("System Audio");
      } catch (loopErr) {
        console.warn("[PhantomCue] Loopback failed, trying mic fallback:", loopErr.message);
        const micStream = await getMicrophoneStream();
        activeStreams.push(micStream);
        const micNode = audioContext.createMediaStreamSource(micStream);
        micNode.connect(mixBus);
        labels.push((micStream.getAudioTracks()[0].label || "Mic") + " (Loopback fallback)");
      }
    } else if (chosenSource === "mic") {
      const micStream = await getMicrophoneStream();
      activeStreams.push(micStream);
      const micNode = audioContext.createMediaStreamSource(micStream);
      micNode.connect(mixBus);
      labels.push(micStream.getAudioTracks()[0].label || "Microphone");
      // Refresh device labels now that permission is granted
      enumerateMicrophones();
    } else {
      // Both: mix mic + system audio into mixBus
      let gotAny = false;
      try {
        const sysStream = await getLoopbackStream();
        activeStreams.push(sysStream);
        const sysNode = audioContext.createMediaStreamSource(sysStream);
        sysNode.connect(mixBus);
        labels.push("System Audio");
        gotAny = true;
      } catch (e) {
        console.warn("[PhantomCue] Loopback failed in 'Both' mode:", e.message);
      }
      try {
        const micStream = await getMicrophoneStream();
        activeStreams.push(micStream);
        const micNode = audioContext.createMediaStreamSource(micStream);
        micNode.connect(mixBus);
        labels.push("Mic");
        gotAny = true;
      } catch (e) {
        console.warn("[PhantomCue] Mic failed in 'Both' mode:", e.message);
      }
      if (!gotAny) {
        throw new Error("Could not access either System Audio or Microphone.");
      }
    }

    activeStreams.forEach(stream => {
      stream.getAudioTracks().forEach(t => { t.enabled = true; });
    });

    chunksSentCount = 0;
    isListening = true;

    if (btnPauseResume) {
      btnPauseResume.style.display = "inline-flex";
      btnPauseResume.textContent = "⏸️ Pause";
      btnPauseResume.title = "Pause listening (Shift+Alt+P)";
    }

    const sendPcmBuffer = (buf) => {
      if (isListening && !isAnsweringPaused && copilotSocket && copilotSocket.readyState === WebSocket.OPEN) {
        copilotSocket.send(buf);
        chunksSentCount += 1;
        if (chunksSentCount === 1 || chunksSentCount % 50 === 0) {
          console.log(`[PhantomCue] Streaming PCM (${chunksSentCount} chunks sent, ${buf.byteLength} bytes)`);
        }
      } else {
        chunksDroppedCount += 1;
        if (chunksDroppedCount % 50 === 1) {
          console.warn(`[PhantomCue] Dropped ${chunksDroppedCount} PCM chunks - socket not ready or paused`);
        }
      }
    };

    try {
      const blob = new Blob([WORKLET_CODE], { type: "application/javascript" });
      const blobUrl = URL.createObjectURL(blob);
      await audioContext.audioWorklet.addModule(blobUrl);

      audioNode = new AudioWorkletNode(audioContext, "downsampler-processor");
      audioNode.port.onmessage = (event) => sendPcmBuffer(event.data);

      mixBus.connect(audioNode);
      audioNode.connect(silentGain);
      console.log("[PhantomCue] AudioWorklet active at", audioContext.sampleRate, "Hz");
    } catch (workletErr) {
      console.warn("[PhantomCue] AudioWorklet fallback to ScriptProcessorNode:", workletErr);
      const bufferSize = 4096;
      const ratio = audioContext.sampleRate / 16000;
      const scriptNode = audioContext.createScriptProcessor(bufferSize, 1, 1);

      scriptNode.onaudioprocess = (e) => {
        if (!isListening) return;
        const inputData = e.inputBuffer.getChannelData(0);
        const outLen = Math.floor(inputData.length / ratio);
        const pcm16 = new Int16Array(outLen);
        for (let i = 0; i < outLen; i++) {
          const src = i * ratio;
          const i0 = Math.floor(src);
          const i1 = Math.min(i0 + 1, inputData.length - 1);
          const frac = src - i0;
          const s = Math.max(-1.0, Math.min(1.0, inputData[i0] + frac * (inputData[i1] - inputData[i0])));
          pcm16[i] = s < 0 ? s * 0x8000 : s * 0x7FFF;
        }
        sendPcmBuffer(pcm16.buffer);
      };

      mixBus.connect(scriptNode);
      scriptNode.connect(silentGain);
      audioNode = scriptNode;
    }

    startVUMeter();

    btnStartCopilot.style.display = "none";
    btnStopCopilot.style.display = "inline-flex";
    liveIndicator.classList.add("pulsing");
    statusMessage.textContent = "🎙️ Capturing: " + labels.join(" + ");

  } catch (err) {
    console.error("[PhantomCue] Audio capture error:", err);
    statusMessage.textContent = "❌ Capture Error: " + err.message;
    isListening = false;
  } finally {
    isStartingCapture = false;
  }
}

function startVUMeter() {
  if (!analyserNode) return;
  const timeData = new Uint8Array(analyserNode.fftSize);

  function drawMeter() {
    if (!isListening || !analyserNode) {
      if (meterFill) meterFill.style.width = "0%";
      return;
    }
    if (isAnsweringPaused) {
      if (meterFill) meterFill.style.width = "0%";
      animFrameId = requestAnimationFrame(drawMeter);
      return;
    }
    analyserNode.getByteTimeDomainData(timeData);
    let peak = 0;
    for (let i = 0; i < timeData.length; i++) {
      const val = Math.abs(timeData[i] - 128);
      if (val > peak) peak = val;
    }

    const pct = Math.min(100, Math.round((peak / 32) * 100));
    if (meterFill) {
      meterFill.style.width = `${pct}%`;
    }
    animFrameId = requestAnimationFrame(drawMeter);
  }

  drawMeter();
}

function stopAudioCapture(keepUiReady = false) {
  if (animFrameId) {
    cancelAnimationFrame(animFrameId);
    animFrameId = null;
  }
  if (meterFill) meterFill.style.width = "0%";

  if (audioNode) {
    try { audioNode.disconnect(); } catch (e) {}
    audioNode = null;
  }
  activeStreams.forEach(stream => {
    stream.getTracks().forEach(t => t.stop());
  });
  activeStreams = [];

  if (audioContext) {
    try { audioContext.close(); } catch (e) {}
    audioContext = null;
  }
  isListening = false;
  isAnsweringPaused = false;
  speechActive = false;
  if (btnListenNext) btnListenNext.style.display = "none";
  if (btnPauseResume) btnPauseResume.style.display = "none";
  if (!keepUiReady && copilotSocket && copilotSocket.readyState === WebSocket.OPEN) {
    copilotSocket.send(JSON.stringify({ type: "clear" }));
  }
  btnStartCopilot.style.display = "inline-flex";
  btnStopCopilot.style.display = "none";
  liveIndicator.classList.remove("pulsing");
  if (!keepUiReady) {
    statusMessage.textContent = "Audio capture paused.";
  }
}

// -------------------------------------------------------------
// Manual Question & Answer Button Controls
// -------------------------------------------------------------
function getActiveQuestionToAnswer() {
  const typed = manualQuestionInput.value.trim();
  if (typed) return { text: typed, fromManual: true };
  if (hasLiveTranscript && currentQuestion.trim()) {
    return { text: currentQuestion.trim(), fromManual: false };
  }
  return null;
}

btnAskManual.addEventListener("click", () => {
  const q = manualQuestionInput.value.trim();
  if (q) {
    submitQuestion(q);
    manualQuestionInput.value = "";
  }
});

manualQuestionInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    btnAskManual.click();
  }
});

btnSubmitQuestion.addEventListener("click", () => {
  const target = getActiveQuestionToAnswer();
  if (target) {
    submitQuestion(target.text);
    if (target.fromManual) manualQuestionInput.value = "";
  } else {
    statusMessage.textContent = "Type a question or wait for audio transcription first.";
  }
});

document.addEventListener("keydown", (e) => {
  if (e.ctrlKey && e.key === "Enter") {
    e.preventDefault();
    const target = getActiveQuestionToAnswer();
    if (target) {
      submitQuestion(target.text);
      if (target.fromManual) manualQuestionInput.value = "";
    }
  } else if (e.altKey && e.shiftKey && e.code === "KeyL" && isAnsweringPaused) {
    e.preventDefault();
    resumeForNextQuestion();
  } else if (e.shiftKey && e.altKey && e.code === "KeyP") {
    e.preventDefault();
    if (isAnsweringPaused) {
      resumeForNextQuestion();
    } else if (isListening) {
      enterAnsweringPause();
    }
  }
});

function submitQuestion(questionText) {
  if (autoSubmitTimer) {
    clearTimeout(autoSubmitTimer);
    autoSubmitTimer = null;
  }
  currentQuestion = questionText;
  liveQuestion.textContent = questionText;
  liveQuestion.classList.remove("transcribing");
  if (copilotSocket && copilotSocket.readyState === WebSocket.OPEN) {
    copilotSocket.send(JSON.stringify({
      type: "trigger_answer",
      question: questionText,
      tone: currentTone
    }));
  }
  liveAnswer.innerHTML = '<span class="cursor">● Generating natural answer...</span>';
}

btnClearCopilot.addEventListener("click", () => {
  if (autoSubmitTimer) {
    clearTimeout(autoSubmitTimer);
    autoSubmitTimer = null;
  }
  currentQuestion = "";
  hasLiveTranscript = false;
  currentAnswer = "";
  isProcessing = false;
  clearProcessingWatchdog();
  if (copilotSocket && copilotSocket.readyState === WebSocket.OPEN) {
    copilotSocket.send(JSON.stringify({ type: "clear" }));
  } else {
    liveQuestion.textContent = "Listening for interviewer audio...";
    liveAnswer.innerHTML = '<span class="placeholder">Your tailored, natural spoken answer will stream here live...</span>';
  }
});

// -------------------------------------------------------------
// Stealth Window Header Controls
// -------------------------------------------------------------
document.getElementById("btnClose").addEventListener("click", () => {
  if (window.phantomCue) window.phantomCue.closeWindow();
});

document.getElementById("btnHide").addEventListener("click", () => {
  if (window.phantomCue) window.phantomCue.hideWindow();
});

let isClickThru = false;
document.getElementById("btnClickThrough").addEventListener("click", () => {
  isClickThru = !isClickThru;
  const btn = document.getElementById("btnClickThrough");
  if (window.phantomCue && window.phantomCue.setClickThrough(isClickThru)) {
    if (isClickThru) {
      btn.classList.add("click-through-active");
      btn.textContent = "🖱️ Pass: ON";
      btn.title = "Click-through ON — use Alt+Shift+C to turn off";
    } else {
      btn.classList.remove("click-through-active");
      btn.textContent = "🖱️ Pass";
      btn.title = "Toggle Click-Through (Alt+Shift+C)";
    }
  }
});

if (window.phantomCue && window.phantomCue.onStatusUpdate) {
  window.phantomCue.onStatusUpdate((data) => {
    if (data.isClickThrough !== undefined) {
      isClickThru = data.isClickThrough;
      const btn = document.getElementById("btnClickThrough");
      if (btn) {
        if (isClickThru) {
          btn.classList.add("click-through-active");
          btn.textContent = "🖱️ Pass: ON";
          btn.title = "Click-through ON — use Alt+Shift+C to turn off";
        } else {
          btn.classList.remove("click-through-active");
          btn.textContent = "🖱️ Pass";
          btn.title = "Toggle Click-Through (Alt+Shift+C)";
        }
      }
    }
    if (data.opacity !== undefined && opacitySlider && opacityValue) {
      const pct = Math.round(data.opacity * 100);
      opacitySlider.value = pct;
      opacityValue.textContent = pct + "%";
      localStorage.setItem("phantom_opacity", String(pct));
    }
    if (data.resumeListening) {
      resumeForNextQuestion();
    }
  });
}
