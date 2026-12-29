/**
 * Harpy mascot — a dependency-free animated web component.
 *
 * Usage:
 *   <script type="module" src="./harpy-mascot.js"></script>
 *   <harpy-mascot state="idle" profile="admin"></harpy-mascot>
 *
 * The character is drawn as separate SVG parts (crest, eyes, beak, wings,
 * talons, power button and accessories) so each part can move on its own,
 * like a rigged 2D mascot. The bot only has to publish a state; the
 * component handles blinking, breathing and the per-state motion.
 */

export const HARPY_STATES = Object.freeze([
  "sleep", // PC off / worker stopped
  "wake", // harpy-iac is powering the PC on (Lambda -> SQS -> Tuya)
  "idle", // online, waiting
  "listen", // a message arrived (Telegram / WhatsApp)
  "think", // model or tool running (DeepSeek / Grok)
  "speak", // replying / transcribing audio
  "finance", // harpy-aerie workflow
  "celebrate", // goal reached, caixinha complete, task done
  "error", // something failed, gently
]);

export const HARPY_PROFILES = Object.freeze(["admin", "partner", "casa", "guest"]);

/** Map a Harpy backend event name to a mascot state. */
export const HARPY_EVENT_STATES = Object.freeze({
  pc_off: "sleep",
  worker_stopped: "sleep",
  shutdown_requested: "sleep",
  pc_on: "wake",
  power_on_requested: "wake",
  worker_started: "wake",
  boot_complete: "idle",
  message_received: "listen",
  audio_received: "listen",
  model_started: "think",
  tool_started: "think",
  reply_sending: "speak",
  transcribing: "speak",
  aerie_workflow: "finance",
  finance_review: "finance",
  task_done: "celebrate",
  caixinha_complete: "celebrate",
  turn_failed: "error",
  poison_pill: "error",
});

export function stateForEvent(event) {
  return HARPY_EVENT_STATES[event] ?? "idle";
}

const BaseElement = typeof HTMLElement !== "undefined" ? HTMLElement : class {};

export class HarpyMascot extends BaseElement {
  static get observedAttributes() {
    return ["state", "profile", "label"];
  }

  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.shadowRoot.innerHTML = TEMPLATE;
  }

  connectedCallback() {
    if (!this.hasAttribute("state")) this.setAttribute("state", "idle");
    if (!this.hasAttribute("profile")) this.setAttribute("profile", "admin");
    this.#syncLabel();
  }

  attributeChangedCallback(name, _old, value) {
    if (name === "state" && value && !HARPY_STATES.includes(value)) {
      this.setAttribute("state", "idle");
      return;
    }
    if (name === "profile" && value && !HARPY_PROFILES.includes(value)) {
      this.setAttribute("profile", "admin");
      return;
    }
    this.#syncLabel();
  }

  get state() {
    return this.getAttribute("state") || "idle";
  }

  set state(value) {
    this.setAttribute("state", value);
  }

  get profile() {
    return this.getAttribute("profile") || "admin";
  }

  set profile(value) {
    this.setAttribute("profile", value);
  }

  /** Apply a backend event, e.g. mascot.applyEvent("pc_off", "admin"). */
  applyEvent(event, profile) {
    if (profile) this.profile = profile;
    this.state = stateForEvent(event);
  }

  #syncLabel() {
    const label =
      this.getAttribute("label") ||
      `Harpy (${this.profile}) — ${this.state}`;
    this.setAttribute("role", "img");
    this.setAttribute("aria-label", label);
  }
}

const TEMPLATE = `
<style>
  :host {
    --power: #35c759;
    display: inline-block;
    width: var(--harpy-size, 220px);
    aspect-ratio: 1;
    line-height: 0;
  }
  :host([state="sleep"]) { --power: #8e8ea3; }
  :host([state="wake"]) { --power: #ffb340; }
  :host([state="think"]) { --power: #7d7aff; }
  :host([state="finance"]) { --power: #2fbfa5; }
  :host([state="error"]) { --power: #ff7a7a; }
  svg { width: 100%; height: 100%; overflow: visible; }
  .whole { transform-box: fill-box; transform-origin: 50% 85%; animation: breathe 3.2s ease-in-out infinite; }
  .crest { transform-box: fill-box; transform-origin: 50% 100%; animation: crest-sway 3.2s ease-in-out infinite; }
  .eye { transform-box: fill-box; transform-origin: center; animation: blink 4.4s infinite; }
  .pupil { transition: transform .35s ease; }
  .wing-left { transform-box: fill-box; transform-origin: 90% 15%; }
  .wing-right { transform-box: fill-box; transform-origin: 10% 15%; }
  .beak-lower { transform-box: fill-box; transform-origin: 50% 0%; }
  .power-glow { opacity: .35; animation: power-pulse 2.4s ease-in-out infinite; }
  .fx { opacity: 0; transition: opacity .3s ease; }
  .accessory { display: none; }
  :host([profile="admin"]) .acc-admin,
  :host([profile="partner"]) .acc-partner,
  :host([profile="casa"]) .acc-casa { display: block; }
  :host([state="finance"]) .acc-finance { display: block; }

  :host([state="sleep"]) .whole { animation: sleep-breathe 4.6s ease-in-out infinite; }
  :host([state="sleep"]) .eye { animation: none; transform: scaleY(.08); }
  :host([state="sleep"]) .crest { transform: rotate(-4deg); }
  :host([state="sleep"]) .fx-zzz { opacity: 1; }
  :host([state="sleep"]) .zzz { animation: zzz-rise 2.8s ease-in-out infinite; }
  :host([state="sleep"]) .zzz2 { animation-delay: .9s; }
  :host([state="sleep"]) .zzz3 { animation-delay: 1.8s; }

  :host([state="wake"]) .whole { animation: wake-stretch 1.6s ease-in-out infinite; }
  :host([state="wake"]) .crest { animation: crest-pop 1.6s ease-in-out infinite; }
  :host([state="wake"]) .power-glow { animation-duration: .8s; }

  :host([state="listen"]) .whole { animation: listen-tilt 1.8s ease-in-out infinite; }
  :host([state="listen"]) .pupil { transform: translateX(4px); }

  :host([state="think"]) .pupil { transform: translateY(-5px); }
  :host([state="think"]) .fx-dots { opacity: 1; }
  :host([state="think"]) .dot { animation: dot-bounce 1.1s ease-in-out infinite; }
  :host([state="think"]) .dot2 { animation-delay: .18s; }
  :host([state="think"]) .dot3 { animation-delay: .36s; }

  :host([state="speak"]) .beak-lower { animation: speak .38s ease-in-out infinite alternate; }
  :host([state="speak"]) .wing-right,
  :host([profile="guest"][state="idle"]) .wing-right,
  :host([state="celebrate"]) .wing-right { animation: wave .7s ease-in-out infinite alternate; }

  :host([state="celebrate"]) .whole { animation: celebrate-hop .62s ease-in-out infinite; }
  :host([state="celebrate"]) .fx-hearts { opacity: 1; }
  :host([state="celebrate"]) .heart { animation: heart-float 1.4s ease-in-out infinite; }
  :host([state="celebrate"]) .heart2 { animation-delay: .45s; }

  :host([state="error"]) .whole { animation: error-wobble .9s ease-in-out infinite; }
  :host([state="error"]) .crest { transform: rotate(5deg) translateY(3px); }
  :host([state="error"]) .fx-question { opacity: 1; }

  :host([state="finance"]) .whole { animation: breathe 4s ease-in-out infinite; }
  :host([state="finance"]) .pupil { transform: translateY(3px); }

  @keyframes breathe { 0%,100% { transform: translateY(0) scale(1); } 50% { transform: translateY(-4px) scale(1.012); } }
  @keyframes sleep-breathe { 0%,100% { transform: translateY(5px) scale(.985); } 50% { transform: translateY(2px) scale(1); } }
  @keyframes wake-stretch { 0%,100% { transform: translateY(4px) scale(.98); } 45% { transform: translateY(-9px) scale(1.035); } }
  @keyframes listen-tilt { 0%,100% { transform: rotate(-2.5deg); } 50% { transform: rotate(2.5deg) translateY(-3px); } }
  @keyframes celebrate-hop { 0%,100% { transform: translateY(0) scale(1,.97); } 45% { transform: translateY(-16px) scale(.98,1.03); } }
  @keyframes error-wobble { 0%,100% { transform: rotate(-2deg); } 50% { transform: rotate(2deg); } }
  @keyframes crest-sway { 0%,100% { transform: rotate(-2deg); } 50% { transform: rotate(2deg); } }
  @keyframes crest-pop { 0%,100% { transform: rotate(-3deg) scale(.96); } 45% { transform: rotate(3deg) scale(1.06); } }
  @keyframes blink { 0%,92%,100% { transform: scaleY(1); } 95% { transform: scaleY(.08); } }
  @keyframes wave { from { transform: rotate(-8deg); } to { transform: rotate(-38deg); } }
  @keyframes speak { from { transform: translateY(0); } to { transform: translateY(5px); } }
  @keyframes power-pulse { 0%,100% { opacity: .22; } 50% { opacity: .55; } }
  @keyframes zzz-rise { 0% { transform: translateY(8px); opacity: 0; } 35% { opacity: 1; } 100% { transform: translateY(-16px); opacity: 0; } }
  @keyframes dot-bounce { 0%,100% { transform: translateY(0); } 50% { transform: translateY(-7px); } }
  @keyframes heart-float { 0%,100% { transform: translateY(0); } 50% { transform: translateY(-10px); } }
  @media (prefers-reduced-motion: reduce) {
    .whole, .crest, .eye, .wing-right, .beak-lower, .zzz, .dot, .heart { animation: none !important; }
  }
</style>
<svg viewBox="0 0 320 320" aria-hidden="true">
  <defs>
    <radialGradient id="belly" cx="50%" cy="38%" r="75%">
      <stop offset="0%" stop-color="#fff8ec"/><stop offset="100%" stop-color="#f3dfc2"/>
    </radialGradient>
    <linearGradient id="wing" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#6f83a3"/><stop offset="100%" stop-color="#43536e"/>
    </linearGradient>
  </defs>
  <ellipse cx="160" cy="292" rx="82" ry="14" fill="#3b3550" opacity=".14"/>
  <g class="whole">
    <g class="crest" fill="#7787a0">
      <path d="M112 78 Q92 28 70 18 Q104 8 124 58 Z"/>
      <path d="M138 62 Q132 10 112 0 Q148 -2 156 50 Z"/>
      <path d="M166 58 Q176 6 198 -2 Q204 34 184 62 Z"/>
      <path d="M192 70 Q220 28 244 26 Q228 62 204 82 Z"/>
    </g>
    <path d="M92 238 Q58 262 44 292 Q82 292 104 264 Z" fill="#54657f"/>
    <path d="M228 238 Q262 262 276 292 Q238 292 216 264 Z" fill="#54657f"/>
    <ellipse cx="160" cy="205" rx="86" ry="82" fill="url(#belly)"/>
    <path class="wing-left" d="M88 164 Q48 196 58 248 Q66 272 92 258 Q112 224 104 178 Z" fill="url(#wing)"/>
    <path class="wing-right" d="M232 164 Q272 196 262 248 Q254 272 228 258 Q208 224 216 178 Z" fill="url(#wing)"/>
    <circle cx="160" cy="128" r="78" fill="url(#belly)"/>
    <ellipse cx="102" cy="150" rx="15" ry="9" fill="#ffb59e" opacity=".65"/>
    <ellipse cx="218" cy="150" rx="15" ry="9" fill="#ffb59e" opacity=".65"/>
    <g class="eye">
      <circle cx="126" cy="126" r="17" fill="#fff"/>
      <g class="pupil"><circle cx="126" cy="128" r="11" fill="#8a4b12"/><circle cx="126" cy="128" r="6" fill="#2b1c10"/><circle cx="122" cy="122" r="3.5" fill="#fff"/></g>
    </g>
    <g class="eye">
      <circle cx="194" cy="126" r="17" fill="#fff"/>
      <g class="pupil"><circle cx="194" cy="128" r="11" fill="#8a4b12"/><circle cx="194" cy="128" r="6" fill="#2b1c10"/><circle cx="190" cy="122" r="3.5" fill="#fff"/></g>
    </g>
    <path d="M160 138 Q178 150 168 164 Q160 172 152 164 Q142 150 160 138Z" fill="#43536e"/>
    <path class="beak-lower" d="M148 164 Q160 176 172 164 Q166 182 160 182 Q154 182 148 164Z" fill="#f08a5d"/>
    <g>
      <circle class="power-glow" cx="160" cy="238" r="31" fill="var(--power)"/>
      <circle cx="160" cy="238" r="23" fill="#33415c"/>
      <path d="M160 224 v15" stroke="var(--power)" stroke-width="5" stroke-linecap="round"/>
      <path d="M149 230 a14 14 0 1 0 22 0" fill="none" stroke="var(--power)" stroke-width="5" stroke-linecap="round"/>
    </g>
    <g fill="#f08a3c">
      <path d="M112 282 q-14 10 -4 14 q8 2 12-6 q4 10 13 7 q7-4-3-15Z"/>
      <path d="M190 282 q-10 11 -3 15 q9 3 13-7 q4 8 12 6 q10-4-4-14Z"/>
    </g>
    <g class="accessory acc-admin">
      <path d="M84 118 Q88 48 160 44 Q232 48 236 118" fill="none" stroke="#33415c" stroke-width="13" stroke-linecap="round"/>
      <rect x="66" y="104" width="34" height="58" rx="16" fill="#33415c"/>
      <rect x="220" y="104" width="34" height="58" rx="16" fill="#33415c"/>
      <rect x="76" y="116" width="14" height="34" rx="7" fill="#f08a3c"/>
      <rect x="230" y="116" width="14" height="34" rx="7" fill="#f08a3c"/>
    </g>
    <g class="accessory acc-partner">
      <path d="M216 52 q34-24 40 4 q4 24-34 34 q-16-20-6-38Z" fill="#ff8fa3"/>
      <path d="M222 84 Q238 62 250 52" stroke="#e56b84" stroke-width="4" fill="none" stroke-linecap="round"/>
    </g>
    <g class="accessory acc-casa" stroke="#e9a13b" stroke-width="9" fill="none" stroke-linecap="round">
      <circle cx="248" cy="222" r="17"/>
      <path d="M236 234 L206 264 M218 252 l14 4 M208 262 l13 4"/>
    </g>
    <g class="accessory acc-finance">
      <g fill="none" stroke="#33415c" stroke-width="5">
        <circle cx="126" cy="126" r="27"/><circle cx="194" cy="126" r="27"/>
        <path d="M153 126 h14"/>
      </g>
      <g transform="rotate(-8 246 248)">
        <rect x="222" y="216" width="48" height="62" rx="9" fill="#33415c"/>
        <rect x="231" y="226" width="30" height="15" rx="4" fill="#bff0df"/>
        <g fill="#fff"><circle cx="236" cy="254" r="4"/><circle cx="248" cy="254" r="4"/><circle cx="260" cy="254" r="4"/><circle cx="236" cy="267" r="4"/><circle cx="248" cy="267" r="4"/><circle cx="260" cy="267" r="4" fill="#ffb340"/></g>
      </g>
    </g>
  </g>
  <g class="fx fx-zzz" fill="#7d7aff" font-family="system-ui,sans-serif" font-weight="800">
    <text class="zzz" x="238" y="92" font-size="24">Z</text>
    <text class="zzz zzz2" x="262" y="70" font-size="31">Z</text>
    <text class="zzz zzz3" x="288" y="42" font-size="39">Z</text>
  </g>
  <g class="fx fx-dots">
    <rect x="226" y="42" width="78" height="42" rx="21" fill="#fff" stroke="#d9d4f5" stroke-width="3"/>
    <circle class="dot" cx="247" cy="63" r="6" fill="#7d7aff"/>
    <circle class="dot dot2" cx="265" cy="63" r="6" fill="#7d7aff"/>
    <circle class="dot dot3" cx="283" cy="63" r="6" fill="#7d7aff"/>
  </g>
  <g class="fx fx-hearts" fill="#ff7d9c" font-family="system-ui,sans-serif" font-size="34">
    <text class="heart" x="34" y="92">♥</text>
    <text class="heart heart2" x="262" y="118">♥</text>
  </g>
  <g class="fx fx-question" fill="#ff9f43" font-family="system-ui,sans-serif" font-weight="900" font-size="46">
    <text x="252" y="82">?</text>
  </g>
</svg>`;

if (typeof customElements !== "undefined" && !customElements.get("harpy-mascot")) {
  customElements.define("harpy-mascot", HarpyMascot);
}
