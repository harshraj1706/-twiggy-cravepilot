// Browser-native voice ordering (Web Speech API) & optional SpeechSynthesis read-aloud.
// Zero paid dependencies. Transcripts are placed in the editable input and NEVER auto-submitted.

const SpeechRecognitionCtor = window.SpeechRecognition || window.webkitSpeechRecognition || null;
const speechSynth = typeof window.speechSynthesis !== "undefined" ? window.speechSynthesis : null;

export const voiceSupported = Boolean(SpeechRecognitionCtor);
export const ttsSupported = Boolean(speechSynth);

let activeRecognition = null;
let activeController = null;
let currentLang = "en-IN";
let readAloudEnabled = false;

export function getVoiceLang() {
  return currentLang;
}

export function setVoiceLang(lang) {
  currentLang = lang === "hi-IN" ? "hi-IN" : "en-IN";
  return currentLang;
}

export function isReadAloudEnabled() {
  return readAloudEnabled;
}

export function setReadAloudEnabled(val) {
  readAloudEnabled = Boolean(val);
  if (!readAloudEnabled) stopSpeaking();
  return readAloudEnabled;
}

export function stopSpeaking() {
  if (!speechSynth) return;
  try {
    speechSynth.cancel();
  } catch {
    // ignore browser synth errors
  }
}

export function speakReply(text) {
  if (!readAloudEnabled || !speechSynth || !text) return;
  stopSpeaking();
  try {
    const clean = String(text).replace(/[₹]/g, "rupees ").slice(0, 420);
    const utt = new SpeechSynthesisUtterance(clean);
    utt.lang = currentLang;
    utt.rate = 1.0;
    speechSynth.speak(utt);
  } catch {
    // ignore unsupported synthesis voices
  }
}

export function stopListening() {
  if (activeRecognition) {
    try {
      activeRecognition.abort();
    } catch {
      // ignore
    }
    activeRecognition = null;
  }
  if (activeController) {
    activeController.onStateChange(false);
    activeController = null;
  }
}

/**
 * Bind a microphone button to an editable text input and status message element.
 * Never auto-submits transcripts — the user always reviews and presses Send.
 */
export function bindMicButton({ button, input, statusEl, onAnnounce }) {
  if (!button || !input) return;

  const setStatus = (msg, isError = false) => {
    if (!statusEl) return;
    statusEl.hidden = !msg;
    statusEl.textContent = msg;
    statusEl.classList.toggle("voice-error", Boolean(isError));
  };

  if (!voiceSupported) {
    button.disabled = true;
    button.setAttribute("aria-label", "Voice input not supported in this browser");
    button.title = "Voice input requires Chrome, Edge, or Safari with SpeechRecognition support.";
    button.dataset.voiceState = "unsupported";
    return;
  }

  const controller = {
    onStateChange(listening) {
      button.classList.toggle("listening", listening);
      button.setAttribute("aria-pressed", String(listening));
      button.setAttribute(
        "aria-label",
        listening ? "Stop voice recording" : `Start voice input (${currentLang})`
      );
      button.dataset.voiceState = listening ? "listening" : "idle";
    },
  };
  controller.onStateChange(false);

  button.addEventListener("click", () => {
    if (activeRecognition && activeController === controller) {
      stopListening();
      setStatus("Recording stopped. Edit the transcript before sending.");
      return;
    }

    stopListening();
    stopSpeaking();

    const recognition = new SpeechRecognitionCtor();
    recognition.lang = currentLang;
    recognition.interimResults = true;
    recognition.continuous = false;
    recognition.maxAlternatives = 1;

    const baseText = input.value.trim();
    let finalTranscript = "";

    recognition.onstart = () => {
      activeRecognition = recognition;
      activeController = controller;
      controller.onStateChange(true);
      setStatus(`Listening (${currentLang === "hi-IN" ? "Hindi India" : "English India"})… tap mic to stop. Transcript is editable and will not auto-submit.`);
      if (onAnnounce) onAnnounce("Voice recording started.");
    };

    recognition.onresult = (event) => {
      let interim = "";
      for (let i = event.resultIndex; i < event.results.length; i++) {
        const res = event.results[i];
        const txt = res[0]?.transcript || "";
        if (res.isFinal) finalTranscript += (finalTranscript ? " " : "") + txt.trim();
        else interim += txt;
      }
      const combined = [baseText, finalTranscript, interim.trim()].filter(Boolean).join(" ").trim();
      input.value = combined.slice(0, 500);
    };

    recognition.onerror = (event) => {
      const code = event.error || "unknown";
      let msg = "Voice capture stopped. Please type your message instead.";
      if (code === "not-allowed" || code === "service-not-allowed") {
        msg = "Microphone permission was denied. Allow mic access in browser settings or type your request.";
      } else if (code === "audio-capture") {
        msg = "No microphone was detected on this device.";
      } else if (code === "no-speech") {
        msg = "No speech detected. Try speaking again or type your request.";
      } else if (code === "network") {
        msg = "Speech recognition service is unavailable right now. Please type instead.";
      }
      setStatus(msg, true);
      if (onAnnounce) onAnnounce(msg);
      stopListening();
    };

    recognition.onend = () => {
      if (activeRecognition === recognition) {
        activeRecognition = null;
        activeController = null;
        controller.onStateChange(false);
        if (input.value.trim()) {
          setStatus("Review or edit your transcript, then tap Send.");
          input.focus();
        }
      }
    };

    try {
      recognition.start();
    } catch {
      setStatus("Could not start microphone capture. Please try again or type instead.", true);
      stopListening();
    }
  });
}

// Cancel listening & speech cleanly when navigating away or hiding tab
window.addEventListener("beforeunload", () => {
  stopListening();
  stopSpeaking();
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    stopListening();
    stopSpeaking();
  }
});
