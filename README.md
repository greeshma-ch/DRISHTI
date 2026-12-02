# Drishti — AI Walking Companion for Blind and Low-Vision Users

Drishti is a safety-first AI walking companion. A phone camera worn on a chest
strap or lanyard feeds frames in; short spoken guidance comes out. It warns
about hazards with a direction, guides the user to a spoken destination, speaks
Hindi or English in the user's chosen tone, and can alert family in an
emergency.

Built for the **Meta Global AI Developer Hackathon** (Indie track, theme:
*Build for Your World*).


> [!IMPORTANT]
> Drishti **complements** a cane or guide dog — it never replaces one.
> It reports detections ("Vehicle on right, careful") and never claims a path
> or crossing is safe.

---

## Two-Tier Design
```mermaid
flowchart LR
    CAM["Phone camera<br/>chest strap or lanyard"] --> SAMPLER["Frame sampler"]

    subgraph PHONE["On the phone"]
        SAMPLER --> BLOCK["Camera-blocked check"]
        SAMPLER --> T1["Tier 1: on-device detector<br/>COCO-SSD lite in a Web Worker<br/>about 330 ms per frame, about 2.5 FPS measured"]
        T1 --> TRK["Tracker and rules<br/>direction, distance, closing speed"]
        BLOCK --> ARB
        TRK --> ARB
        ARB["Priority arbiter<br/>P0 emergency, P1 hazard,<br/>P2 navigation, P3 advice"]
        ARB --> SPEECH["Speech out<br/>fixed Hindi and English phrase table"]
    end

    subgraph SERVER["Server - FastAPI"]
        GUARD["Circuit breaker<br/>rate limiter<br/>spend guard"]
        PARSE["Parse and validate<br/>unknown types become other"]
    end

    SAMPLER -->|"JPEG 640x360, about 0.5 fps"| GUARD
    GUARD --> META["Meta Muse Spark<br/>muse-spark-1.3, minimal reasoning<br/>about 2 to 5 s per frame measured"]
    META --> PARSE
    PARSE -->|"single most urgent hazard"| ARB
    GUARD -.->|"degraded: Tier 1 keeps running"| ARB
```

**Tier 1** runs a COCO-SSD `lite_mobilenet_v2` model entirely on-device in a
Web Worker (WebGL or WASM). It detects moving objects (vehicles, people,
bicycles, animals) and large static obstacles (chairs, benches, poles) and
tracks them frame-to-frame with IoU and centroid matching. When a tracked
object is closing fast — height fraction growing ≥ 0.15 between samples and
reaching ≥ 0.40 — an alert fires after just 0.40 s of tracking. Slower objects
require 0.80 s. A tracker identity gate (3.0× height, 9.0× area) rejects
spurious matches without breaking real fast-closing vehicles.

**Tier 2** sends downscaled JPEG frames to the Meta Model API at ~0.5 fps.
The cloud model returns structured JSON with hazard type, direction, distance,
urgency, and confidence for hazards that Tier 1 cannot detect: stairs, potholes,
open drains, step-downs, wires, construction, wall corners, and signage text.
A circuit breaker (3 failures → 30 s cooldown) and a spend guard
(\$60 warn / \$90 throttle / \$120 block) protect API credits. Low-confidence
detections (< 0.6) get hedged wording: "Possible stairs ahead" /
"शायद आगे सीढ़ियाँ".

---

## Priority Arbiter

Every utterance is a message `{priority, text, ttl_ms, key}`.

| Priority | Source | Behavior |
|---|---|---|
| P0 | Emergency | Interrupts everything; never queued |
| P1 | Imminent hazard (urgency 2–3) | Interrupts P2 and P3 mid-sentence |
| P2 | Navigation cue | Spoken at ~30 m and ~10 m; held while P1 is active |
| P3 | Advisory, answers, chat | Only when nothing above is active |

```mermaid
flowchart TD
    P3["P3 Advice or nearby places"] --> Q{"Arbiter"}
    P2["P2 Navigation cue"] --> Q
    P1["P1 Hazard alert or status message"] --> Q
    P0["P0 Emergency"] --> Q
    Q -->|"higher priority interrupts mid-sentence"| OUT["One utterance at a time"]

```

**Rules:** dedupe the same hazard type + direction for 4 s; at most one hazard
utterance per 1.5 s; drop any message past its TTL (hazard TTL 2 s). "Vision
back" recovery messages bypass dedupe and rate limits to speak immediately
after a degraded episode.

P1 hazard alerts and emergency phrases use a **fixed phrase table**
(`shared/phrases.json`) in English and Hindi — not free LLM text. Moving
hazards (vehicles, people, bicycles, animals) get caution wording only
("Vehicle on right, careful" / "गाड़ी दाएँ, सावधान"); lateral steering words
("step left") are reserved for static obstacles where the clear side is known.

---

## How to Run

### Prerequisites

- Node.js 18+ and npm
- Python 3.11+
- A Meta Model API key (set in `.env`)

### 1. Configure

```bash
cp .env.example .env
# Edit .env and add your MODEL_API_KEY
```

### 2. Start the server

```bash
PYTHONPATH=. uvicorn server.app:app --reload --host 0.0.0.0 --port 8000
```

#### Optional: Shared Redis state (multi-worker)

By default (`REDIS_URL=` empty), the server uses an in-process `MemoryBackend`
(SQLite rate limiter + in-memory circuit breaker and spend cache). To share
rate limits, circuit breaker state, spend totals, and emergency caps across
multiple workers:

```bash
docker compose up -d redis
```

Set `REDIS_URL=redis://localhost:6379/0` in `.env` before starting uvicorn.
Redis calls use 80 ms connect/read timeouts with no retries on the hot path; if
Redis is unreachable or times out, the server logs once per 30 s, backs off for
5 s, and that worker uses its own independent in-process bucket (`MemoryBackend`)
until Redis recovers (emergency rate limits fail open).

### 3. Start the web app

```bash
npm install --prefix apps/web
npm run dev --prefix apps/web
```

The app serves at `http://localhost:5173`. On a phone, you need HTTPS for
camera access.

### 4. Tunnel to phone (HTTPS)

Use Cloudflare Tunnel or ngrok to expose `localhost:5173` over HTTPS:

```bash
cloudflared tunnel --url http://localhost:5173
# or
ngrok http 5173
```

Open the tunnel URL on the phone. Mount the phone on a chest strap or lanyard,
camera facing forward.

### Makefile shortcuts

```bash
make dev           # Start server + web in parallel
make test          # Run all tests (server + web)
make test-server   # pytest server/tests
make test-web      # vitest run in apps/web
make lint          # ruff + eslint + typecheck
```

---

## Measured Results

All numbers below come from human-labeled exported CSVs evaluated with the
deterministic 0.40 s offline stepper (Node.js CPU, COCO-SSD
`lite_mobilenet_v2`). Sample spacing verified at exactly 0.40 s (min, median,
max all 0.40 s).

### Tier 1 — clip_001 (21.03 s, 53 frames)

- **1 alert fired** at t=11.60 s: `vehicle(right)`, h_frac=0.66,
  closing speed 0.28/s, fast_closing_override rule.
- Human-labeled miss `vehicle(right)` at t=11.50 s → **caught** (alert at
  11.60 s, 0.10 s after label).
- Human-labeled miss `person(right)` at t=11.50 s → **not caught** (person
  detected for only 1 frame, tracked 0.00 s).

### Tier 1 — clip_006 (38.45 s, 97 frames)

- **0 alerts fired.** All 4 human-labeled misses (stairs at 18.11 s and
  34.61 s; other at 6.28 s and 15.90 s) are outside COCO-SSD's vocabulary.
  These are Tier 2 hazards.

### Tier 2 Perception on clip_006 Labeled Misses (via server `/frame`)

| Time (s) | Expected | Tier 2 Detected | Latency | Strict Hit | Loose Hit |
|---|---|---|---|---|---|
| 6.28 | other (center) | stairs (center) | 7440 ms | ✗ | ✓ |
| 15.90 | other (right) | stairs (center) | 4274 ms | ✗ | ✓ |
| 18.11 | stairs (center) | stairs (center) | 3129 ms | ✓ | ✓ |
| 34.61 | stairs (center) | stairs (center) | 4729 ms | ✓ | ✓ |

- Stairs strict recall: **100% (2/2)**. Other strict recall: **0% (0/2)**.
- Overall strict recall: **50% (2/4)**. Overall loose recall: **100% (4/4)**.

### Tier 2 Perception on clip_001 Labeled Misses

| Time (s) | Expected | Tier 2 Detected | Latency | Strict Hit | Loose Hit |
|---|---|---|---|---|---|
| 11.50 | person (right) | vehicle (center) | 9672 ms | ✗ | ✓ |
| 11.50 | vehicle (right) | vehicle (center) | 6481 ms | ✓ | ✓ |

- Vehicle strict recall: **100% (1/1)**. Person strict recall: **0% (0/1)**.
- Overall strict recall: **50% (1/2)**. Overall loose recall: **100% (2/2)**.

---

## Tests

**311 tests across 26 test files**, all passing.

### Web app (Vitest) — 204 tests in 18 files

| Test file | Tests | What it covers |
|---|:---:|---|
| `math.test.ts` | 41 | Tracker, fast-closing override, identity gate, gap tolerance, caution phrases |
| `eval_stepper.test.ts` | 23 | Deterministic 0.40 s offline evaluation stepper |
| `Tier1ReviewPage.test.tsx` | 3 | Telemetry HUD, canvas bounding boxes, unlabeled rows, console errors |
| `arbiter.test.ts` | 43 | P0–P3 priorities, dedupe, TTL, recovery preemption |
| `arbiter.property.test.ts` | 9 | Property-based invariant fuzzing |
| `arbiter.stateful.test.ts` | 6 | Stateful sequence checks |
| `client_network_failure.test.tsx` | 9 | Network failure backoff, 429 retry, "Vision back" |
| `DemoPage.integration.test.tsx` | 9 | P1 interrupting P3, audio cleanup |
| `recovery_policy.test.ts` | 2 | Hazard-before-recovery ordering |
| `vision_recovery.test.tsx` | 1 | Vision status event log UI |
| `debug_exact.test.ts` | 1 | Recovery ordering edge case |
| `debug_recovery.test.ts` | 1 | Hazard + status concurrency |
| `App.test.tsx` | 5 | App controls, debug overlay, stale threshold |
| `smoke.test.ts` | 1 | Environment smoke test |

### Server (pytest) — 107 tests in 8 files

| Test file | Tests | What it covers |
|---|:---:|---|
| `test_circuit_breaker.py` | 8 | 3 failures → OPEN, 30 s cooldown → HALF_OPEN, concurrency |
| `test_rate_limiter.py` | 10 | Burst/sustained sliding-window, SQLite persistence, 429 headers |
| `test_spend_guard.py` | 7 | \$60/\$90/\$120 levels, FINAL_RUN bypass, suggested intervals |
| `test_fault_injection.py` | 14 | 10 failure modes, circuit breaker state, FINAL_RUN |
| `test_frame.py` | 21 | Defensive parser, retry on truncation, phrase generation |
| `test_hedged_wording.py` | 9 | Low-confidence hedging, Stop exception, max 4 words |
| `test_app.py` | 5 | Health and spend endpoints |

---

## Honest Limits

- **Tier 1 runs at about 2.5 FPS on a mid-range phone.** Desktop is faster,
  but the target device is a phone worn on the chest. Detection latency and
  alert timing are measured on Node.js CPU and may differ on mobile WebGL.

- **Stairs and wall corners rely on the slower cloud model.** COCO-SSD has no
  class for stairs, potholes, open drains, or walls. These hazards can only be
  detected by Tier 2 (Meta Llama Muse Spark), which has a median latency of
  3–5 s per frame. If the server is unreachable, these hazards are missed.

- **Works in the foreground only.** The PWA must stay in the foreground for the
  camera and TTS to work. There is no background service or native app.

- **Telegram alerts are experimental and not verified end to end.** The
  emergency flow sends a Telegram bot message to saved contacts, but the
  integration has not been tested in a live emergency scenario.

- **The emergency flow is a countdown, then a prefilled SMS and a 112 link
  that need a tap.** The app cannot silently auto-dial; phones restrict this.
  The user must tap the link to confirm the call.

- **"Vision back" announcements are unreliable.** When the arbiter has a P1
  hazard and a recovery message in the same frame, the hazard takes priority.
  "Vision back" may be delayed or, in edge cases, not spoken.

- **Nearby places use OpenStreetMap data that may be incomplete.** Coverage
  varies by region. Some areas may have missing or outdated POI data.

- **It complements a cane or guide dog.** Drishti is an assistive overlay,
  not a replacement for established mobility aids. It reports detections and
  never claims a path is safe.

---

## Project Layout

```
drishti/
  apps/web/         React + Vite PWA (camera, Tier 1, arbiter, TTS)
  server/           FastAPI (meta_client, vision, phrases, circuit breaker,
                    rate limiter, spend guard)
  shared/           phrases.json (EN + HI phrase table)
  eval/             clips/ (gitignored), labels.csv, run_eval.py
  scripts/          check_clip_hazards.py, extract_frames.py
  AGENTS.md         Agent instructions and hard rules
  PROGRESS.md       Handoff log with measured results
  .env.example      Environment variable names
```

---

## Future scope

Drishti is a phone-based MVP. These are the planned next steps, in rough priority order.

### Safety and reliability
- **User testing first.** Test with blind and low-vision users and mobility-training organizations, and label a larger, more varied set of walking clips (night, rain, crowded markets) before trusting any number we report.
- **Faster on-device detection.** Today's detector runs at about 2.5 FPS on a mid-range phone. We plan to try GPU-accelerated runtimes and a model trained for stairs, kerbs, drains and Indian road vehicles such as auto-rickshaws.
- **Reliable recovery messages.** Announce clearly when vision is limited and when it returns, and test every failure path on real devices.
- **Verified emergency alerts.** Complete and test the Telegram path end to end, send updated live location while an alert is active, and add WhatsApp through its business API.
- **Fall detection** from phone sensors, always behind a spoken, cancelable countdown.

### Meta stack
- **Ray-Ban Meta glasses** through the Meta Wearables Device Access Toolkit: camera frames from the glasses and spoken guidance through their speakers, so the user's hands and phone stay free.
- **SAM 3.1** to segment the walkable path and say which side has clear space, which could also support confirmed side-steps around obstacles.
- **Muse Voice transcription** for hands-free commands in Hindi and English.
- **More Muse Spark capabilities** for reading signs and describing the scene on request.

### Guidance and personalization
- **Turn-by-turn walking directions** to a spoken destination, combining the route with live hazard alerts.
- **A user profile** (language, tone, verbosity, units in steps) with voice onboarding.
- **Memory and search:** saved places, destination history and semantic search in Hindi and English.
- **Place suggestions and nearby places** with ambience details such as entrance steps, noise and crowding. Nearby results depend on OpenStreetMap data, which can be incomplete.
- **More languages**, starting with Bengali and other regional languages.

### Platform
- **A native Android app** so Drishti keeps working with the screen locked, and can use lock-screen triggers and automatic SMS permissions.
- **Privacy by default:** on-device processing wherever possible, no frames stored, clear deletion controls and a plain-language data notice.

### Drishti is meant to complement a cane or guide dog, and never to replace one.
---

## License

Built for the Meta Global AI Developer Hackathon.
