# Harpy mascot

A cute animated mascot for HarpyBot: a round baby harpy eagle with a feather
crest, grey-blue wings, a cream belly, big amber eyes, orange talons and a
power button on its chest — because Harpy sleeps with the PC off and wakes
up when called.

It is a dependency-free web component drawn as separate SVG parts (crest,
eyes, beak, wings, talons, power button, accessories), so it blinks,
breathes, waves and reacts per state, like a rigged 2D mascot. No build
step, no images, no network calls.

## Try it

Open `index.html` in a browser, or serve the folder:

```powershell
python -m http.server 8000 --directory mascot
# http://127.0.0.1:8000
```

Use the buttons to switch states/profiles, or press **Simular uma mensagem**
to watch `wake → listen → think → speak → celebrate → idle`.

## Use it in a page

```html
<script type="module" src="./harpy-mascot.js"></script>
<harpy-mascot state="idle" profile="admin"></harpy-mascot>
<script type="module">
  const mascot = document.querySelector("harpy-mascot");
  mascot.state = "think";          // or mascot.setAttribute("state", "think")
  mascot.profile = "partner";
  mascot.applyEvent("pc_off");     // backend event -> state mapping
</script>
```

Size it with CSS: `harpy-mascot { --harpy-size: 160px; }`.
`prefers-reduced-motion` disables the looping motion.

## States

| State | Meaning | Source |
|---|---|---|
| `sleep` | PC off / worker stopped, eyes closed, “Zzz” | `harpy-iac` power control, `/pcoff` |
| `wake` | Powering on, crest popping up, amber power light | Lambda → SQS → Tuya, worker start |
| `idle` | Online and waiting (guest waves) | worker loop |
| `listen` | Message received, head tilted | Telegram / WhatsApp turn start |
| `think` | Model or tool running, eyes up, dots | DeepSeek / Grok turn |
| `speak` | Replying, beak moving, wing waving | Telegram send |
| `finance` | Aerie mode: glasses + calculator, calm | `harpy-aerie` workflow/topic |
| `celebrate` | Done: hop + hearts | task done, caixinha complete |
| `error` | Gentle wobble + “?” | failed turn / poison pill |

Profiles only swap the accessory: `admin` headphones, `partner` heart
feather, `casa` house key, `guest` waving wing.

## Live state from the worker

The worker publishes its current state to `state/mascot-state.json` on the
host (`HARPY_MASCOT_STATE_PATH`, default `/state/mascot-state.json` in the
container) whenever a message arrives, the model starts, a reply is sent, a
turn fails, the worker starts/stops, or `/pcoff` / `/pccancel` is handled.
The file contains only `state`, `profile`, `event` and `updated_at` — never
message text or ids. Writes are atomic and best effort.

Serve the repo root over HTTP and open the demo with
`mascot/index.html?stateUrl=/state/mascot-state.json` to mirror the live
state, or poll the file from any local dashboard widget.

## Telegram / WhatsApp stickers

The component is the source of truth for the character and its states. For
stickers, render each state to a short loop (for example by recording the
demo or exporting frames) and convert to Telegram animated stickers
(Lottie `.tgs`) or WhatsApp animated WebP. Keep one sticker per state so the
bot can send `sleep` on `/pcoff`, `think` while working and `celebrate`
when a task finishes.
