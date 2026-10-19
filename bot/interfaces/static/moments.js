// Small, calm moments (Task 8, Phase 6). Two things live here and nothing else:
//  * celebrate(): a short acknowledgement when a SET-UP or LEARNING step is finished (broker connected, start-up check passed,
//    first lesson finished). It is never called for a trading result: gains and losses are never celebrated or mourned.
//  * sounds: three quiet tones (a connection made, an order filled, a warning), off unless the customer turns them on.
import { Mascot, toast } from "/static/components.js";
import { ctx } from "/static/shell.js";
import { t } from "/static/i18n.js";

export const MILESTONES = { broker: "moment.broker", check: "moment.check", lesson: "moment.lesson" };

export function celebrate(kind) {
  const message = MILESTONES[kind] && t(MILESTONES[kind]);
  if (!message) return null;  // only set-up and learning milestones exist
  const node = toast(message, { tone: "done", timeout: 6000 });
  const mascot = Mascot({ size: 34 });
  node.prepend(mascot);
  node.querySelector(".icon")?.remove();
  mascot.hop();  // one small hop; stops under prefers-reduced-motion, where the mascot simply sits there
  playSound("connect");
  return node;
}

// ------------------------------------------------------------------ quiet sounds (off by default)
const TONES = { connect: [523.25, 783.99], fill: [659.25], warning: [392, 330] };
let audio = null;

export function soundOn() {
  return ctx.getPrefs().sound === true;
}

export function playSound(kind) {
  if (!soundOn() || !TONES[kind]) return false;
  try {
    audio = audio || new (window.AudioContext || window.webkitAudioContext)();
    const t0 = audio.currentTime;
    TONES[kind].forEach((freq, i) => {
      const osc = audio.createOscillator(), gain = audio.createGain();
      osc.type = "sine"; osc.frequency.value = freq;
      const start = t0 + i * 0.16;
      gain.gain.setValueAtTime(0.0001, start);
      gain.gain.exponentialRampToValueAtTime(0.06, start + 0.03);  // quiet: well below a notification chime
      gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.32);
      osc.connect(gain).connect(audio.destination);
      osc.start(start); osc.stop(start + 0.35);
    });
    return true;
  } catch (_) {
    return false;  // a browser that blocks audio until a tap just stays silent
  }
}

// Called with the newest activity; plays only for events that arrive after the page has settled.
let lastSeq = null;
export function soundForActivity(items) {
  const top = Math.max(0, ...items.map((i) => i.seq));
  if (lastSeq === null) { lastSeq = top; return; }
  const fresh = items.filter((i) => i.seq > lastSeq);
  lastSeq = Math.max(lastSeq, top);
  if (fresh.some((i) => i.tone === "attention")) playSound("warning");
  else if (fresh.some((i) => i.event_type === "fill")) playSound("fill");
}
