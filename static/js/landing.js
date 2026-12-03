"use strict";
// Homepage only: sample-conversation tabs and the rotating greeting. All real work happens in the assistant (/app).
(function () {
  const SCENARIOS = {
    cold: {
      level: "low", label: "Low",
      msgs: [["u", "Runny nose and a mild sore throat since yesterday."], ["a", "Any fever, cough or trouble breathing?"], ["u", "No fever, just a little cough."]],
      steps: ["Rest and drink warm fluids", "Steam inhalation or gargle with warm salt water", "See a doctor if it lasts beyond 5 days"],
    },
    fever: {
      level: "medium", label: "Medium",
      msgs: [["u", "Fever for 3 days, body pain and headache."], ["a", "How high has the fever been? Any rash or vomiting?"], ["u", "Around 102°F, no rash."]],
      steps: ["Visit a clinic within 24 hours", "Ask about a blood test for dengue / malaria", "Keep hydrated, track temperature"],
    },
    chest: {
      level: "high", label: "High",
      msgs: [["u", "Chest pain spreading to my left arm, and I'm sweating."], ["a", "Is the pain constant? Do you feel short of breath or dizzy?"], ["u", "Yes, both. It started 20 minutes ago."]],
      steps: ["Call 112 now — do not travel alone", "Sit down, stay calm and keep still", "Chew an aspirin only if a doctor has advised it before"],
    },
  };

  const log = document.getElementById("chat-log");
  const res = document.getElementById("chat-result");
  const tabs = document.querySelectorAll(".tab");
  let timers = [];

  function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text) e.textContent = text; return e; }

  function show(key) {
    const s = SCENARIOS[key]; if (!s || !log || !res) return;
    timers.forEach(clearTimeout); timers = [];
    tabs.forEach((t) => t.setAttribute("aria-selected", String(t.dataset.s === key)));
    log.replaceChildren(); res.replaceChildren(); res.hidden = true;
    s.msgs.forEach(([who, text], i) => {
      timers.push(setTimeout(() => log.appendChild(el("div", "msg msg--" + who, text)), i * 450));
    });
    timers.push(setTimeout(() => {
      res.className = "result result--" + s.level;
      const top = el("div", "result__top"); top.append(el("small", "", "Preliminary risk"), el("b", "", s.label));
      const ul = el("ul"); s.steps.forEach((x) => ul.appendChild(el("li", "", x)));
      res.append(top, ul, el("p", "", "Preliminary guidance only — not a diagnosis. In an emergency call 112."));
      res.hidden = false;
    }, s.msgs.length * 450));
  }

  tabs.forEach((t) => t.addEventListener("click", () => show(t.dataset.s)));
  show("fever");

  // rotating greeting (the six supported languages)
  const GREET = [["हिन्दी", "नमस्ते, आपको क्या तकलीफ़ है?"], ["English", "Hello, what are you feeling today?"], ["தமிழ்", "வணக்கம், உங்களுக்கு என்ன பிரச்சனை?"],
                 ["తెలుగు", "నమస్కారం, మీకు ఏమి ఇబ్బంది?"], ["ಕನ್ನಡ", "ನಮಸ್ಕಾರ, ನಿಮಗೆ ಏನು ತೊಂದರೆ?"], ["മലയാളം", "നമസ്കാരം, നിങ്ങൾക്ക് എന്താണ് പ്രശ്നം?"]];
  const box = document.querySelector(".greet"), lang = document.getElementById("greet-lang"), txt = document.getElementById("greet-text");
  if (box && lang && txt && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
    let i = 0;
    setInterval(() => {
      box.classList.add("is-out");
      setTimeout(() => { i = (i + 1) % GREET.length; lang.textContent = GREET[i][0]; txt.textContent = GREET[i][1]; box.classList.remove("is-out"); }, 300);
    }, 3500);
  }
})();
