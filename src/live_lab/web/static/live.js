// Live: the browser side of a one-time admitted call on the Live API. The browser is the
// WebRTC peer (audio runs between it and the model directly); the control socket carries
// the admission and SDP offer out, and transcripts, task-island updates and the stop in.
(() => {
  "use strict";
  const card = document.getElementById("live-card");
  if (!card) return;
  const name = () => card.dataset.assistant || "Assistant";
  const t = (key, vars) => window.t(key, { name: name(), ...vars });
  const ME = card.dataset.me || t("live.who.caller");

  const RATE = 24000;
  const DIRECT_LAG_S = 0.25;
  const HIGHPASS_HZ = 150;
  const el = (id) => document.getElementById(id);
  const stateTag = el("live-state"), orb = el("live-orb"), hint = el("live-hint");
  const startBtn = el("live-start"), muteBtn = el("live-mute"), stopBtn = el("live-stop");
  const errBox = el("live-error"), clock = el("live-clock"), log = el("live-log");


  const hifiBtn = el("live-hifi"), phonePop = el("live-phone-pop"), page = el("live-page");
  const HIFI_KEY = "live.hifi", MIC_KEY = "live.mic";
  function pref(key) { try { return localStorage.getItem(key); } catch (_) { return null; } }
  function keep(key, value) { try { localStorage.setItem(key, value); } catch (_) { /* private mode */ } }

  let ws = null, ctx = null, mic = null, source = null, meter = null, micMeter = null, band = null;
  let destination = null, micTrack = null, pc = null, dc = null, remoteAudio = null;
  let micGain = null, clipSource = null, clipLoading = false, clipGeneration = 0;
  let t0 = 0, jitterDelay = 0, statsTimer = null;
  let directSpeakingUntil = 0;
  let lastMicLoudAt = 0, lastRemoteLoudAt = 0, remoteQuietSince = 0, remoteSpeaking = false;
  let rtcStatsRuns = 0, latestRtcStats = null, latestRttMs = null;
  let muted = false, ending = false, startedAt = 0, clockTimer = null;
  let serverStopReason = "";
  // Transcript pieces are stamped with their session position, in samples since the session
  // began; the session clock (t0 = session.started on the data channel) says what has played.
  let said = null, open = [], cut = new Map(), levelTimer = null, micLevel = 0;

  // ── UI ────────────────────────────────────────────────────────────────
  function setState(state) {
    stateTag.dataset.state = state;
    stateTag.textContent = t("live.state." + state);
    orb.dataset.state = state;
    hint.textContent = t("live.hint." + state);
    fitBar();
    const up = state === "live" || state === "speaking" || state === "connecting";
    startBtn.hidden = up || state === "ending";
    muteBtn.hidden = !up;
    stopBtn.hidden = !up;
    // Hi-fi and the phone line are chosen before a session; during one the bar is the call's own controls.
    const busy = up || state === "ending";
    if (hifiBtn) hifiBtn.hidden = busy;
    if (phonePop) { phonePop.hidden = busy; if (busy) phonePop.open = false; }
    if (page) page.dataset.live = String(up || state === "ending");
    publishAudioState();
  }
  function fail(key) {
    stopConnectionTone();
    errBox.textContent = t(key);
    setState("error");
    stopClip();
  }

  // ── connection tone: rings from the click until the session is ready ───
  // A soft double pulse (440+480 Hz, the North American ringback), looped; it stops the
  // moment the data channel reports session.started, so its length is the real
  // session-creation time, never a fixed delay and never past the greeting.
  let connectionTone = null;
  function startConnectionTone() {
    if (!ctx || ending || connectionTone) return;
    let tone;
    try {
      const buffer = ctx.createBuffer(1, Math.round(ctx.sampleRate * 2), ctx.sampleRate);
      const data = buffer.getChannelData(0);
      for (let i = 0; i < data.length; i++) {
        const at = i / ctx.sampleRate;
        const pulse = at < 0.3 ? at : at >= 0.5 && at < 0.8 ? at - 0.5 : -1;
        const envelope = pulse < 0 ? 0 : Math.min(1, pulse / 0.01, (0.3 - pulse) / 0.01);
        data[i] = envelope * (Math.sin(2 * Math.PI * 440 * at) + Math.sin(2 * Math.PI * 480 * at)) / 2;
      }
      tone = { source: ctx.createBufferSource(), gain: ctx.createGain() };
      tone.source.buffer = buffer;
      tone.source.loop = true;
      tone.gain.gain.value = 0.035;
      tone.source.connect(tone.gain);
      tone.gain.connect(ctx.destination);
      connectionTone = tone;
      tone.source.onended = () => { if (connectionTone === tone) stopConnectionTone(); };
      tone.source.start();
      tone.source.stop(ctx.currentTime + 20);
    } catch (_) {
      if (tone) connectionTone = tone;
      stopConnectionTone();
    }
  }
  function stopConnectionTone() {
    const tone = connectionTone;
    connectionTone = null;
    if (!tone) return;
    try { tone.source.stop(); } catch (_) { /* already stopped */ }
    try { tone.source.disconnect(); tone.gain.disconnect(); } catch (_) { /* closed */ }
  }
  function tick() {
    const s = Math.floor((Date.now() - startedAt) / 1000);
    clock.textContent = String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
  }
  function addLine(kind, text) {
    const empty = el("live-log-empty");
    if (empty) empty.remove();
    const li = document.createElement("li");
    li.dataset.kind = kind;
    const who = document.createElement("span");
    who.className = "who";
    who.textContent = kind === "assistant" ? name() : kind === "caller" ? ME : t("live.who." + kind);
    const txt = document.createElement("span");
    txt.className = "txt";
    txt.textContent = text;
    li.append(who, txt);
    const following = nearBottom();
    log.appendChild(li);
    if (following) stick();
    return txt;
  }
  // Newest at the bottom, like any chat: the log follows new lines unless the reader has
  // scrolled up to look at something earlier.
  function nearBottom() { return log.scrollHeight - log.scrollTop - log.clientHeight < 48; }
  function stick() { log.scrollTop = log.scrollHeight; }

  // ── caller transcript, shown as it is recognised ──────────────────────
  // The caller's line is placed when their turn ends, ahead of any reply; pieces of it
  // stream in, the final text replaces them, and a turn judged to be line noise is
  // taken off the screen.
  const callerLines = new Map();
  const callerCaptions = new Map();
  function onCallerText(kind, id, text) {
    let txt = callerLines.get(id);
    const now = performance.now();
    let caption = callerCaptions.get(id);
    if (!caption) {
      caption = { at: now, prefix: "", lines: [] };
      callerCaptions.set(id, caption);
    }
    if (kind === "caller_drop") {
      if (txt) txt.closest("li").remove();
      caption.lines.forEach(line => line.closest("li").remove());
      callerLines.delete(id);
      callerCaptions.delete(id);
      return;
    }
    // Caption pauses split the display only; no event or turn decision leaves the browser.
    if (kind === "caller_partial" && txt && txt.textContent.trim()
        && now - caption.at > 1200) {
      caption.prefix += txt.textContent;
      caption.lines.push(txt);
      txt = null;
    }
    caption.at = now;
    if (!txt) {
      if (kind !== "caller_open" && !text.trim()) return;
      txt = addLine("caller", "");
      callerLines.set(id, txt);
    }
    if (kind === "caller_open") return;
    if (kind === "caller_partial") {
      txt.textContent += text;
    } else if (text.trim()) {
      if (text.startsWith(caption.prefix)) {
        txt.textContent = text.slice(caption.prefix.length);
      } else {
        caption.lines.forEach(line => line.closest("li").remove());
        txt.textContent = text;
      }
      callerLines.delete(id);
      callerCaptions.delete(id);
    } else {
      txt.closest("li").remove();
      caption.lines.forEach(line => line.closest("li").remove());
      callerLines.delete(id);
      callerCaptions.delete(id);
      return;
    }
    if (nearBottom()) stick();
  }

  // ── assistant transcript, revealed as it is heard ─────────────────────
  // Pieces of the transcript arrive ahead of the audio they belong to, each stamped
  // with its position; a piece shows up once playback passes it. If the caller cuts
  // in, whatever was never heard stays on screen, dimmed.
  function playedSamples() {
    return t0 ? Math.max(0, Math.floor(
      ((performance.now() - t0) / 1000 - DIRECT_LAG_S - jitterDelay) * RATE,
    )) : 0;
  }
  function pieceEl(txt, text, spoken) {
    const span = document.createElement("span");
    span.className = spoken ? "heard" : "ahead";
    span.textContent = text;
    txt.appendChild(span);
    return span;
  }
  // A reply keeps revealing until every piece has played, even after the model has moved
  // on (the caller may speak over the tail; a new reply may start queuing behind it).
  function onAssistantText(id, text, at) {
    // Pieces of a cut reply that were queued behind the cut were never heard: they join its line, dimmed.
    if (cut.has(id)) { const line = cut.get(id); if (line) pieceEl(line, text, false).className = "unheard"; return; }
    if (!said || said.id !== id || said.closed) {
      const txt = addLine("assistant", "");
      said = { id, txt, pieces: [], closed: false };
      open.push(said);
    }
    said.pieces.push({ at, span: pieceEl(said.txt, text, at < playedSamples()) });
    if (nearBottom()) stick();
  }
  function revealHeard() {
    if (!open.length) return;
    const played = playedSamples();
    for (const u of open) for (const p of u.pieces) if (p.at < played) p.span.className = "heard";
    // Settled once the model is done with it and nothing is left hidden.
    open = open.filter((u) => !(u.closed || (u !== said && u.pieces.every((p) => p.span.className === "heard"))));
  }
  function cutTranscript(played) {
    for (const u of open) {
      let dimmed = false;
      for (const p of u.pieces) {
        if (p.at >= played) { p.span.className = "unheard"; dimmed = true; } else p.span.className = "heard";
      }
      u.closed = true;
      // A reply cut before any of it played was never said: it leaves no line behind.
      if (!u.pieces.some((p) => p.span.className === "heard")) {
        u.txt.closest("li").remove();
        cut.set(u.id, null);
        continue;
      }
      if (dimmed) u.txt.closest("li").dataset.cut = "true";
      cut.set(u.id, u.txt);
    }
    open = [];
  }

  // ── levels ────────────────────────────────────────────────────────────
  const outBuf = new Float32Array(512);
  function outLevel() {
    if (!meter) return 0;
    meter.getFloatTimeDomainData(outBuf);
    let e = 0;
    for (let i = 0; i < outBuf.length; i++) e += outBuf[i] * outBuf[i];
    return Math.sqrt(e / outBuf.length);
  }
  const micBuf = new Float32Array(512);
  function micInputLevel() {
    if (!micMeter) return 0;
    micMeter.getFloatTimeDomainData(micBuf);
    let e = 0;
    for (let i = 0; i < micBuf.length; i++) e += micBuf[i] * micBuf[i];
    return Math.sqrt(e / micBuf.length);
  }

  function hifi() { return !!(hifiBtn && hifiBtn.getAttribute("aria-pressed") === "true"); }
  function setHifi(on) {
    hifiBtn.setAttribute("aria-pressed", String(on));
    hifiBtn.title = t(on ? "live.hifi_on" : "live.hifi_off");
  }

  // While the microphone is open, phones run a play-and-record audio session, whose
  // level is the "call" volume; nothing on the web side can keep the media volume
  // for that time. Declaring the session type keeps the switch predictable and hands
  // the media volume back the moment the session ends.
  function audioSession(type) {
    try { if (navigator.audioSession) navigator.audioSession.type = type; } catch (_) { /* unsupported */ }
  }

  // Echo cancellation, noise suppression and auto gain are voice processing: they narrow
  // the band and pump the level. Hi-fi mode leaves them off — meant for headphones, or the
  // assistant hears itself.
  // The chosen microphone, while it is still there; once it has gone, the default.
  async function capture() {
    const v = !hifi();
    const audio = { channelCount: 1, noiseSuppression: v, autoGainControl: v, echoCancellation: v };
    const chosen = pref(MIC_KEY);
    if (chosen) {
      try {
        return await navigator.mediaDevices.getUserMedia({ audio: { ...audio, deviceId: { exact: chosen } } });
      } catch (e) {
        if (!e || (e.name !== "OverconstrainedError" && e.name !== "NotFoundError")) throw e;
        keep(MIC_KEY, "");
      }
    }
    return navigator.mediaDevices.getUserMedia({ audio });
  }

  async function openMic() {
    audioSession("play-and-record");
    mic = await capture();
    const Ctx = window.AudioContext || window.webkitAudioContext;
    try { ctx = new Ctx({ sampleRate: RATE, latencyHint: "playback" }); } catch (_) { ctx = new Ctx(); }
    await ctx.resume();
    meter = ctx.createAnalyser();
    meter.fftSize = 512;
    micMeter = ctx.createAnalyser();
    micMeter.fftSize = 512;
    levelTimer = setInterval(animate, 50);
    source = ctx.createMediaStreamSource(mic);
    // Telephone band: mains hum and rumble below speech would otherwise read as someone
    // talking without end, and no turn of the caller's ever closes.
    const low = ctx.createBiquadFilter(), lower = ctx.createBiquadFilter();
    for (const f of [low, lower]) { f.type = "highpass"; f.frequency.value = HIGHPASS_HZ; }
    low.connect(lower);
    band = low;
    micGain = ctx.createGain();
    source.connect(micGain);
    micGain.connect(band);
    micGain.connect(micMeter);
    destination = ctx.createMediaStreamDestination();
    lower.connect(destination);
  }

  // Clips share the existing outgoing WebRTC track; the microphone has its own gain.
  function audioState() {
    return {
      ready: !!(t0 && ctx && destination && pc && pc.connectionState === "connected"
        && !ending && stateTag.dataset.state !== "error"),
      playing: !!clipSource, loading: clipLoading,
    };
  }
  function publishAudioState() { window.dispatchEvent(new Event("live-audio-state")); }
  function updateMicGain() {
    if (micGain) micGain.gain.value = muted || clipSource || clipLoading ? 0 : 1;
  }
  function stopClip() {
    clipGeneration++;
    clipLoading = false;
    if (clipSource) {
      clipSource.onended = null;
      try { clipSource.stop(); } catch (_) { /* already ended */ }
      clipSource.disconnect();
      clipSource = null;
    }
    updateMicGain();
    publishAudioState();
  }
  async function playClip(blob) {
    if (!audioState().ready) throw new Error("Start a call and wait for it to connect first.");
    stopClip();
    const generation = clipGeneration, audioCtx = ctx;
    clipLoading = true;
    updateMicGain();
    publishAudioState();
    try {
      await audioCtx.resume();
      const buffer = await audioCtx.decodeAudioData(await blob.arrayBuffer());
      // A stop, replacement, or ended call invalidates in-flight decoding.
      if (generation !== clipGeneration || audioCtx !== ctx || !audioState().ready) return;
      const node = audioCtx.createBufferSource();
      node.buffer = buffer;
      node.connect(destination);
      node.connect(micMeter);
      clipSource = node;
      node.onended = () => { if (clipSource === node) stopClip(); };
      node.start();
    } catch (_) {
      if (generation === clipGeneration) {
        stopClip();
        throw new Error("Could not play this audio file. Try WAV or MP3.");
      }
    } finally {
      if (generation === clipGeneration) {
        clipLoading = false;
        updateMicGain();
        publishAudioState();
      }
    }
  }
  window.liveAudio = { state: audioState, play: playClip, stop: stopClip };

  // ── the orb follows whoever is talking ─────────────────────────────────────
  const meterBuf = new Uint8Array(512);
  function animate() {
    revealHeard();
    const level = outLevel();
    const now = performance.now();
    const callerLevel = muted && !clipSource ? 0 : micInputLevel();
    if (callerLevel > 0.02) lastMicLoudAt = now;
    if (level <= 0.02) {
      if (!remoteQuietSince) remoteQuietSince = now;
      if (remoteSpeaking && now - remoteQuietSince >= 400) remoteSpeaking = false;
    } else {
      const quietLongEnough = remoteQuietSince && now - remoteQuietSince >= 400;
      if (!remoteSpeaking && quietLongEnough && lastMicLoudAt > lastRemoteLoudAt) {
        sendClientMetric("rtc_turn", {
          gap_ms: Math.round(now - lastMicLoudAt),
          at: playedSamples(),
        });
      }
      remoteSpeaking = true;
      lastRemoteLoudAt = now;
      remoteQuietSince = 0;
    }
    if (orb.dataset.state === "live" || orb.dataset.state === "speaking") {
      if (level > 0.02) directSpeakingUntil = now + 150;
      setState(now < directSpeakingUntil ? "speaking" : "live");
    }
    orb.style.setProperty("--level", Math.min(1, level * 4).toFixed(3));
  }

  function onMessage(raw) {
    let msg;
    try { msg = JSON.parse(raw); } catch (_) { return; }
    switch (msg.event) {
      case "answer":
        if (pc && typeof msg.sdp === "string") {
          pc.setRemoteDescription({ type: "answer", sdp: msg.sdp })
            .catch(() => fail("live.err.dropped"));
        }
        break;
      case "transcript":
        if (msg.kind === "hangup") { ending = true; setState("ending"); break; }
        if (typeof msg.text !== "string") break;
        if (msg.kind === "assistant") {
          if (msg.text) onAssistantText(String(msg.id || ""), msg.text, Number(msg.at) || 0);
        } else if (msg.kind === "caller_open" || msg.kind === "caller_partial" || msg.kind === "caller_drop" || (msg.kind === "caller" && msg.id)) {
          onCallerText(msg.kind, String(msg.id || ""), msg.text);
        } else if (msg.kind !== "tool" && msg.text.trim()) {
          addLine(msg.kind, msg.text);
        }
        break;
      case "work":
        if (msg.op === "job" && msg.job && msg.job.id) onJob(msg.job);
        else if (msg.op === "step" && msg.step && msg.job_id) onStep(String(msg.job_id), msg.step);
        else if (msg.op === "decision" && msg.job_id) {
          const job = jobs.get(String(msg.job_id));
          if (job) decided(job, msg.error || "");
        }
        break;
      case "stop":
        serverStopReason = typeof msg.reason === "string" ? msg.reason : "unknown";
        ending = true;
        stopClip();
        break;
      default: break;
    }
  }

  // ── task islands ──────────────────────────────────────────────────────
  // Only a real ask_hidden_layer call gets an island; plain conversation stays in the chat.
  // Every state comes from the bridge's ledger ("work" events), never from what Larry says.
  // A follow-up (job.parent) nests inside the island of the request it follows, one level
  // deep. Each island also leaves an anchor in the chat where it started, so the thread of
  // the conversation keeps its order once the island has settled away.
  // An island is built once and updated in place, so it can change shape rather than be
  // redrawn: it rises out of the controls, grows when opened, rolls its latest step over
  // like a ticker, shrinks to a capsule when done and sinks back into its chat anchor.
  const islandsBox = el("live-islands");
  const chatCard = log.parentElement;
  let pinned = true;
  log.addEventListener("scroll", () => { pinned = nearBottom(); }, { passive: true });
  function fitIslands() {
    const room = Math.max(120, chatCard.clientHeight - 128);
    islandsBox.style.setProperty("--island-room", room + "px");
    const used = islandsBox.hidden ? 0 : Math.min(islandsBox.offsetHeight, room);
    log.style.setProperty("--island-pad", used + "px");
    if (pinned) stick();
  }
  // The bar stacks its controls under the status line as soon as one row would clip either.
  function fitBar() {
    const bar = el("live-card");
    if (!bar) return;
    bar.removeAttribute("data-stack");
    if (hint.scrollWidth > hint.clientWidth || bar.scrollWidth > bar.clientWidth) bar.dataset.stack = "";
  }
  // Restacking resizes the bar itself, so it waits for the next frame instead of the observer.
  let fitting = 0;
  new ResizeObserver(() => { cancelAnimationFrame(fitting); fitting = requestAnimationFrame(fitBar); }).observe(el("live-card"));
  new ResizeObserver(fitIslands).observe(islandsBox);
  new ResizeObserver(fitIslands).observe(chatCard);
  const jobs = new Map();
  const RUNNING = new Set(["running", "confirm"]);
  const DECIDING = new Set(["confirm", "approval"]);
  const CAPSULED = new Set(["done", "cancelled"]);
  const SETTLE_MS = 12000;
  const CAPSULE_MS = 1600;
  const SPRING = "cubic-bezier(.34, 1.36, .64, 1)";
  const EASE = "cubic-bezier(.4, 0, .2, 1)";
  const still = matchMedia("(prefers-reduced-motion: reduce)");
  let islandTimer = null;

  function elapsedText(ms) {
    const s = Math.max(0, Math.floor(ms / 1000));
    return s < 60 ? s + "s" : Math.floor(s / 60) + "m " + String(s % 60).padStart(2, "0") + "s";
  }
  function dotClass(state) {
    return { running: "info", confirm: "warn", approval: "warn", queued: "info", done: "ok",
             failed: "err", late: "warn", cancelled: "" }[state] || "";
  }
  // A tool step reads as "source · what": the source is a product name or a plain verb,
  // the detail is the tool's own value-free summary with its snake_case spelled out.
  const BRANDS = { github: "GitHub" };
  function toolLabel(name) {
    if (BRANDS[name]) return BRANDS[name];
    const key = "live.tool." + (name.startsWith("transcribe_") ? "transcribe" : name);
    const known = t(key);
    return known === key ? name.replace(/_/g, " ") : known;
  }
  function toolDetail(detail) { return String(detail || "").replace(/_/g, " ").trim(); }
  function stepLabel(step) {
    if (step.kind === "thinking") return t("live.step.thinking");
    const detail = toolDetail(step.detail);
    const label = toolLabel(String(step.name || ""));
    return detail ? label + " · " + detail : label;
  }
  function mk(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }
  function rootOf(job) { const p = String(job.data.parent || ""); return p && jobs.has(p) ? jobs.get(p) : job; }
  function family(root) { return [root, ...root.children.map((id) => jobs.get(id)).filter(Boolean)]; }
  function liveState(root) {
    const states = family(root).map((j) => j.data.state);
    for (const s of ["confirm", "running", "failed", "queued", "approval", "late"]) if (states.includes(s)) return s;
    return states.includes("done") ? "done" : states[states.length - 1];
  }
  function latestStep(root) {
    let best = null;
    for (const j of family(root)) for (const st of j.steps.values()) if (!best || st.seq > best.seq) best = st;
    return best;
  }

  function moving() { return !still.matches && typeof document.body.animate === "function"; }
  function motion(node, frames, opts) { return node && node.isConnected && moving() ? node.animate(frames, opts) : null; }
  // Something enters or leaves the row: the islands already there glide to their new places.
  function glide(mutate) {
    const before = new Map([...islandsBox.children].map((n) => [n, n.getBoundingClientRect()]));
    mutate();
    if (!moving()) return;
    for (const [n, a] of before) {
      if (!n.isConnected) continue;
      const b = n.getBoundingClientRect();
      const dx = a.left - b.left, dy = a.top - b.top;
      if (Math.abs(dx) > 1 || Math.abs(dy) > 1) {
        n.animate([{ transform: `translate(${dx}px, ${dy}px)` }, { transform: "none" }],
                  { duration: 320, easing: SPRING, composite: "add" });
      }
    }
  }
  // An island changes what it shows: its outline springs from the old size to the new one,
  // and the islands beside it are carried along by the layout.
  function morph(node, mutate) {
    const a = node.isConnected ? node.getBoundingClientRect() : null;
    mutate();
    if (!a || !moving() || !node.isConnected) return;
    const b = node.getBoundingClientRect();
    if (Math.abs(a.width - b.width) < 1 && Math.abs(a.height - b.height) < 1) return;
    const grow = b.width * b.height > a.width * a.height;
    const box = (r) => ({ width: r.width + "px", height: r.height + "px", flexGrow: 0, flexShrink: 0, flexBasis: "auto" });
    node.animate([box(a), box(b)], { duration: grow ? 420 : 260, easing: grow ? SPRING : EASE });
  }
  // The latest step rolls up out of the line and the next one rolls in under it.
  function ticker(box, text, shimmer) {
    const cur = box.lastElementChild;
    if (cur && cur.dataset.text === text) { cur.classList.toggle("shimmer", shimmer); return; }
    const line = mk("span", "island-now-line" + (shimmer ? " shimmer" : ""), text);
    line.dataset.text = text;
    box.appendChild(line);
    while (box.children.length > 2) box.firstElementChild.remove();
    if (!cur) return;
    const out = motion(cur, [{ transform: "none", opacity: 1 }, { transform: "translateY(-80%)", opacity: 0 }],
                     { duration: 180, easing: EASE, fill: "forwards" });
    motion(line, [{ transform: "translateY(80%)", opacity: 0 }, { transform: "none", opacity: 1 }],
         { duration: 360, easing: SPRING });
    if (out) out.onfinish = () => cur.remove(); else cur.remove();
  }

  function onJob(data) {
    const id = String(data.id);
    let job = jobs.get(id);
    if (!job) {
      job = { id, data, steps: new Map(), children: [], since: Date.now() - (Number(data.elapsed_ms) || 0),
              ended: 0, expanded: false, capsule: false, shown: false, settleTimer: null,
              capsuleTimer: null, island: null, anchor: null, seen: new Set(), shownState: "", beads: 0 };
      jobs.set(id, job);
      const parent = data.parent && jobs.get(String(data.parent));
      if (parent) parent.children.push(id);
      job.anchor = addAnchor(job);
    }
    const was = job.data.state;
    const wasApproval = job.data.approval_id;
    job.data = { ...job.data, ...data };
    if (job.data.state !== was || job.data.approval_id !== wasApproval) {
      job.deciding = ""; job.decideError = "";
    }
    if (!RUNNING.has(job.data.state) && !job.ended) job.ended = Date.now();
    if (RUNNING.has(job.data.state)) job.ended = 0;
    render(rootOf(job), true);
  }
  let stepSeq = 0;
  function onStep(jobId, step) {
    const job = jobs.get(jobId);
    if (!job) return;
    const prev = job.steps.get(step.key);
    job.steps.set(String(step.key), { ...step, seq: prev ? prev.seq : ++stepSeq });
    render(rootOf(job), false);
  }

  function addAnchor(job) {
    const empty = el("live-log-empty");
    if (empty) empty.remove();
    const li = mk("li", "work-anchor");
    li.dataset.kind = "work";
    const btn = mk("button", "work-anchor-btn");
    btn.type = "button";
    btn.addEventListener("click", () => openIsland(rootOf(job)));
    li.appendChild(btn);
    const following = nearBottom();
    log.appendChild(li);
    if (following) stick();
    return btn;
  }
  function paintAnchor(job) {
    const d = job.data;
    const btn = job.anchor;
    btn.textContent = "";
    btn.append(mk("span", "dot " + dotClass(d.state)),
               mk("span", "work-anchor-kind", d.parent ? t("live.work.follow_up") : t("live.work.effect." + d.effect)),
               mk("span", "work-anchor-title", d.title || d.request || ""),
               mk("span", "work-anchor-state", t("live.work.state." + d.state)));
    btn.setAttribute("aria-label", t("live.work.open", { title: d.title || "" }));
  }

  function openIsland(root) {
    root.expanded = true;
    render(root, true);
    root.island.scrollIntoView({ block: "nearest" });
    root.island.querySelector(".island-head").focus();
  }
  function toggle(root) {
    root.expanded = !root.expanded;
    if (!root.expanded && CAPSULED.has(liveState(root))) root.capsule = true;
    render(root, true);
  }

  function build(root) {
    const n = mk("section", "island");
    n.dataset.id = root.id;
    const head = mk("button", "island-head");
    head.type = "button";
    head.addEventListener("click", () => toggle(root));
    head.append(mk("span", "dot island-dot"), mk("span", "island-title"),
                mk("span", "island-beads"), mk("span", "island-badge"), mk("span", "island-time"));
    n.append(head, mk("div", "island-now"), mk("div", "island-acts-slot"), mk("div", "island-body"));
    root.island = n;
  }

  // An action waiting on the caller is answered right on its island. Confirm or Drop stand
  // for the spoken yes or no: the bridge takes them only for the action it is asking about,
  // and the island moves on when the ledger does. Approval uses this call's
  // authenticated control socket; the server resolves the approval and member.
  function decideRow(job) {
    const d = job.data;
    const board = d.state === "approval";
    if (board && !d.approval_id) return null;
    if (d.state === "running") return d.mode === "client" ? cancelRow(job) : null;
    const approvalId = String(d.approval_id || "");
    const row = mk("div", "island-acts");
    const no = mk("button", "btn sm", t(board ? "live.work.reject" : "live.work.drop"));
    const yes = mk("button", "btn sm solid", t(board ? "live.work.approve" : "live.work.confirm"));
    for (const [b, choice] of [[no, false], [yes, true]]) {
      b.type = "button";
      b.disabled = !!job.deciding;
      if (job.deciding === (choice ? "yes" : "no")) { b.setAttribute("aria-busy", "true"); b.textContent = t("live.work.deciding"); }
      b.addEventListener("click", (e) => {
        e.stopPropagation();
        decide(job, choice, approvalId);
      });
    }
    if (job.decideError) row.append(mk("p", "island-status island-err", job.decideError));
    row.append(no, yes);
    return row;
  }
  // Cancel on a running task stops the bridge's work on it and marks it dropped; an
  // external action that already started is not undone, and the island says so via the ledger.
  function cancelRow(job) {
    const row = mk("div", "island-acts");
    const stop = mk("button", "btn sm", t("live.work.cancel"));
    stop.type = "button";
    stop.disabled = !!job.deciding;
    if (job.deciding) { stop.setAttribute("aria-busy", "true"); stop.textContent = t("live.work.deciding"); }
    stop.addEventListener("click", (e) => {
      e.stopPropagation();
      if (job.deciding || job.data.state !== "running") return;
      if (!ws || ws.readyState !== WebSocket.OPEN) return decided(job, t("live.work.decide_failed"));
      job.deciding = "no"; job.decideError = "";
      render(rootOf(job), false);
      ws.send(JSON.stringify({ event: "decide", job: job.id, choice: "cancel" }));
    });
    if (job.decideError) row.append(mk("p", "island-status island-err", job.decideError));
    row.append(stop);
    return row;
  }
  function deciding(root) { return family(root).find((j) => DECIDING.has(j.data.state)) || null; }
  function decided(job, error) {
    job.deciding = "";
    job.decideError = error || "";
    render(rootOf(job), false);
  }
  async function decide(job, yes, approvalId) {
    const board = !!approvalId;
    if (job.deciding || (board ? job.data.state !== "approval" || String(job.data.approval_id || "") !== approvalId
                               : job.data.state !== "confirm")) return;
    job.deciding = yes ? "yes" : "no";
    job.decideError = "";
    render(rootOf(job), false);
    if (!ws || ws.readyState !== WebSocket.OPEN) return decided(job, t("live.work.decide_failed"));
    try {
      ws.send(JSON.stringify({ event: "decide", job: job.id,
        choice: board ? (yes ? "approved" : "rejected") : (yes ? "send" : "drop"),
      }));
    } catch (e) {
      decided(job, t("live.work.decide_failed"));
    }
  }
  function paint(root) {
    const n = root.island;
    const state = liveState(root);
    const running = RUNNING.has(state);
    const opening = root.expanded && n.dataset.expanded !== "true";
    n.dataset.state = state;
    n.dataset.expanded = String(root.expanded);
    n.dataset.capsule = String(root.capsule && !root.expanded);
    const head = n.querySelector(".island-head");
    head.setAttribute("aria-expanded", String(root.expanded));

    const dot = n.querySelector(".island-dot");
    dot.className = "dot island-dot " + dotClass(state);
    if (root.shownState && root.shownState !== state) {
      motion(dot, [{ transform: "scale(2.2)" }, { transform: "none" }], { duration: 480, easing: SPRING });
      if (state === "done") { n.classList.remove("flash"); void n.offsetWidth; n.classList.add("flash"); }
    }
    root.shownState = state;
    n.querySelector(".island-title").textContent = root.data.title || root.data.request || "";
    n.querySelector(".island-time").textContent =
      elapsedText((root.ended && !running ? root.ended : Date.now()) - root.since);

    const kids = family(root).slice(1);
    const beads = n.querySelector(".island-beads");
    beads.textContent = "";
    for (const kid of kids) {
      const bead = mk("span", "dot island-bead " + dotClass(kid.data.state));
      bead.title = kid.data.title || kid.data.request || "";
      beads.appendChild(bead);
    }
    if (kids.length) beads.setAttribute("aria-label", t("live.work.follow_ups", { n: kids.length }));
    else beads.removeAttribute("aria-label");
    for (const bead of [...beads.children].slice(root.beads)) {
      motion(bead, [{ transform: "scale(0)" }, { transform: "none" }], { duration: 420, easing: SPRING });
    }
    root.beads = kids.length;
    n.querySelector(".island-badge").textContent =
      kids.length ? t("live.work.follow_ups", { n: kids.length }) : t("live.work.effect." + root.data.effect);

    if (!root.expanded && !root.capsule) {
      const step = latestStep(root);
      ticker(n.querySelector(".island-now"),
             state === "running" ? (step ? stepLabel(step) : t("live.step.starting")) : t("live.work.state_long." + state),
             state === "running");
    }
    const slot = n.querySelector(".island-acts-slot");
    slot.textContent = "";
    const waiting = deciding(root);
    if (waiting && !root.expanded) { const row = decideRow(waiting); if (row) slot.appendChild(row); }
    const body = n.querySelector(".island-body");
    if (root.expanded) {
      body.textContent = "";
      for (const j of family(root)) body.appendChild(entry(j, root, opening));
      if (opening) motion(body, [{ opacity: 0 }, { opacity: 1 }], { duration: 240, delay: 80, easing: EASE, fill: "backwards" });
    }
  }
  // Consecutive calls of the same tool with the same summary are one row ("×3"); the model's
  // own thinking between calls is not a row, except while it is what is happening now.
  function stepRows(job) {
    const steps = [...job.steps.values()].sort((a, b) => a.seq - b.seq);
    const rows = [];
    for (const st of steps) {
      if (st.kind === "thinking") continue;
      const label = stepLabel(st);
      const last = rows[rows.length - 1];
      if (last && last.label === label) {
        last.n += 1;
        last.ms += Number(st.ms) || 0;
        last.keys.push(st.key);
        if (st.state === "running" || (st.state === "failed" && last.state !== "running")) last.state = st.state;
      } else {
        rows.push({ label, name: String(st.name || ""), detail: toolDetail(st.detail), n: 1,
                    ms: Number(st.ms) || 0, state: st.state, keys: [st.key] });
      }
    }
    const tail = steps[steps.length - 1];
    if (tail && tail.kind === "thinking" && tail.state === "running") {
      rows.push({ label: t("live.step.thinking"), name: "", detail: "", n: 1, ms: 0, state: "running",
                  keys: [tail.key + ":" + tail.seq], thinking: true });
    }
    return rows;
  }
  function entry(job, root, opening) {
    const d = job.data;
    const box = mk("div", "island-entry");
    box.dataset.state = d.state;
    const who = mk("p", "island-ask");
    who.append(mk("span", "island-ask-who", d.parent ? t("live.work.follow_up") : t("live.work.request")),
               mk("span", "island-ask-text", d.request || d.title || ""),
               mk("span", "island-chip", t("live.work.state." + d.state)));
    box.appendChild(who);
    const rows = stepRows(job);
    if (rows.length) {
      const ol = mk("ol", "island-steps");
      for (const row of rows) {
        const li = mk("li");
        li.dataset.state = row.state;
        if (row.thinking) li.dataset.thinking = "true";
        const what = mk("span", "island-step" + (row.state === "running" ? " shimmer" : ""));
        if (row.thinking) what.textContent = row.label;
        else {
          what.append(mk("span", "island-tool", toolLabel(row.name)));
          if (row.detail) what.append(mk("span", "island-step-detail", row.detail));
        }
        li.append(mk("span", "dot " + ({ running: "info", done: "ok", failed: "err" }[row.state] || "")), what,
                  mk("span", "island-step-n", row.n > 1 ? "×" + row.n : ""),
                  mk("span", "island-step-ms", row.state === "running" ? "" : elapsedText(row.ms)));
        ol.appendChild(li);
        const key = job.id + ":" + row.keys[0];
        if (!root.seen.has(key)) {
          root.seen.add(key);
          if (!opening) li.dataset.fresh = "true";
        }
      }
      box.appendChild(ol);
    } else if (d.state === "running") {
      box.appendChild(mk("p", "island-status shimmer", t("live.step.starting")));
    }
    if (d.summary && d.state !== "failed") {
      const result = mk("div", "island-result");
      result.append(mk("span", "island-result-k", t("live.work.result")), mk("p", "island-result-v", d.summary));
      box.appendChild(result);
    } else if (d.state !== "running" && d.state !== "done") {
      box.appendChild(mk("p", "island-status", t("live.work.state_long." + d.state)));
    }
    if (DECIDING.has(d.state) || d.state === "running") { const row = decideRow(job); if (row) box.appendChild(row); }
    if (d.task_id) {
      const a = mk("a", "lnk", t("live.work.task_link", { id: d.task_id }));
      a.href = "/?task=" + encodeURIComponent(d.task_id);
      a.target = "_blank";
      a.rel = "noopener";
      box.appendChild(a);
    }
    return box;
  }

  function render(root, show) {
    for (const j of family(root)) paintAnchor(j);
    if (!root.island) build(root);
    const state = liveState(root);
    const running = RUNNING.has(state);
    if (!CAPSULED.has(state)) root.capsule = false;
    if (show && !root.shown) {
      for (const a of root.island.getAnimations()) a.cancel();
      paint(root);
      root.shown = true;
      islandsBox.hidden = false;
      glide(() => islandsBox.appendChild(root.island));
      motion(root.island, [{ opacity: 0, transform: "translateY(16px) scale(.5)" }, { opacity: 1, transform: "none" }],
           { duration: 460, easing: SPRING });
    } else {
      morph(root.island, () => paint(root));
    }
    for (const li of root.island.querySelectorAll('.island-steps li[data-fresh="true"]')) {
      li.removeAttribute("data-fresh");
      motion(li, [{ opacity: 0, transform: "translateY(6px)" }, { opacity: 1, transform: "none" }],
           { duration: 320, easing: SPRING });
    }
    clearTimeout(root.settleTimer);
    clearTimeout(root.capsuleTimer);
    if (!running && !root.expanded && !deciding(root)) {
      if (CAPSULED.has(state) && !root.capsule) {
        root.capsuleTimer = setTimeout(() => { root.capsule = true; morph(root.island, () => paint(root)); }, CAPSULE_MS);
      }
      root.settleTimer = setTimeout(() => hideIsland(root), SETTLE_MS);
    }
    if (!islandTimer) islandTimer = setInterval(tickIslands, 1000);
  }
  function hideIsland(root) {
    if (root.expanded || RUNNING.has(liveState(root)) || deciding(root) || !root.shown) return;
    root.shown = false;
    const n = root.island;
    const exit = motion(n, [{ opacity: 1, transform: "none" }, { opacity: 0, transform: "translateY(10px) scale(.6)" }],
                      { duration: 200, easing: EASE, fill: "forwards" });
    const gone = () => {
      if (root.shown) return;
      glide(() => n.remove());
      if (exit) exit.cancel();
      if (!islandsBox.children.length) islandsBox.hidden = true;
      motion(root.anchor, [{ transform: "scale(1.12)" }, { transform: "none" }], { duration: 480, easing: SPRING });
    };
    if (exit) exit.onfinish = gone; else gone();
  }
  function tickIslands() {
    let any = false;
    for (const job of jobs.values()) {
      if (rootOf(job) !== job || !job.island || !job.shown) continue;
      if (!RUNNING.has(liveState(job))) continue;
      any = true;
      const time = job.island.querySelector(".island-time");
      if (time) time.textContent = elapsedText(Date.now() - job.since);
    }
    if (!any) { clearInterval(islandTimer); islandTimer = null; }
  }
  // The session is over: a request still running carries on off the call (its result goes
  // to Feishu when there is a dispatcher), and an unanswered confirmation lapses.
  function settleIslands() {
    for (const job of jobs.values()) {
      if (job.data.state === "running") onJob({ id: job.id, state: "late" });
      else if (job.data.state === "confirm") onJob({ id: job.id, state: "cancelled" });
    }
    // Nothing floats over the page once the call is over, opened islands included:
    // every island closes and sinks back into its chat anchor.
    for (const job of jobs.values()) {
      if (rootOf(job) !== job || !job.island || !job.shown) continue;
      job.expanded = false;
      morph(job.island, () => paint(job));
      clearTimeout(job.settleTimer);
      job.settleTimer = setTimeout(() => hideIsland(job), CAPSULE_MS);
    }
  }

  // ── lifecycle ─────────────────────────────────────────────────────────
  function waitForIceGathering(connection) {
    if (connection.iceGatheringState === "complete") return Promise.resolve();
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        connection.removeEventListener("icegatheringstatechange", onState);
        reject(new Error("Timed out while gathering ICE candidates"));
      }, 10000);
      function onState() {
        if (connection.iceGatheringState !== "complete") return;
        clearTimeout(timeout);
        connection.removeEventListener("icegatheringstatechange", onState);
        resolve();
      }
      connection.addEventListener("icegatheringstatechange", onState);
    });
  }

  function updateJitterDelay() {
    if (!pc) return;
    const connection = pc;
    connection.getStats().then((report) => {
      if (pc !== connection) return;
      const transports = [], pairs = [];
      let inbound = null;
      report.forEach((stat) => {
        if (stat.type === "inbound-rtp" && (stat.kind || stat.mediaType) === "audio") inbound = stat;
        if (stat.type === "transport" && stat.selectedCandidatePairId) transports.push(stat.selectedCandidatePairId);
        if (stat.type === "candidate-pair") pairs.push(stat);
      });
      const selectedIds = new Set(transports);
      const pair = pairs.find((stat) => stat.state === "succeeded" &&
        (selectedIds.has(stat.id) || stat.selected === true || stat.nominated === true));
      if (pair && typeof pair.currentRoundTripTime === "number" && Number.isFinite(pair.currentRoundTripTime)) {
        latestRttMs = Math.round(pair.currentRoundTripTime * 1000);
      }
      if (inbound) {
        const stats = {};
        const counters = {
          packets_received: "packetsReceived",
          packets_lost: "packetsLost",
          concealed_samples: "concealedSamples",
          silent_concealed_samples: "silentConcealedSamples",
          concealment_events: "concealmentEvents",
          total_samples_received: "totalSamplesReceived",
        };
        for (const [key, field] of Object.entries(counters)) {
          const value = inbound[field];
          if (typeof value === "number" && Number.isFinite(value)) stats[key] = value;
        }
        if (typeof inbound.jitter === "number" && Number.isFinite(inbound.jitter)) {
          stats.jitter_ms = Math.round(inbound.jitter * 1000);
        }
        const delay = inbound.jitterBufferDelay, count = inbound.jitterBufferEmittedCount;
        const hasBufferDelay = typeof delay === "number" && Number.isFinite(delay) &&
          typeof count === "number" && Number.isFinite(count) && count > 0;
        jitterDelay = hasBufferDelay ? delay / count : 0;
        if (hasBufferDelay) stats.jitter_buffer_ms = Math.round(jitterDelay * 1000);
        latestRtcStats = stats;
      } else {
        jitterDelay = 0;
      }
      const stats = { ...(latestRtcStats || {}) };
      if (latestRttMs !== null) stats.rtt_ms = latestRttMs;
      rtcStatsRuns += 1;
      if (rtcStatsRuns % 5 === 0 && Object.keys(stats).length) {
        sendClientMetric("rtc_stats", { stats });
      }
    }).catch(() => { if (pc === connection) jitterDelay = 0; });
  }

  function sendClientMetric(event, fields) {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ event, ...fields }));
  }

  async function start() {
    errBox.textContent = "";
    ending = false;
    serverStopReason = "";
    setState("connecting");
    let admission;
    try {
      admission = await api("POST", "/api/live/session", {});
    } catch (e) {
      return fail(e && e.status === 503 ? "live.err.unavailable" : "live.err.refused");
    }
    try {
      await openMic();
    } catch (_) {
      teardown();
      return fail("live.err.mic");
    }
    startConnectionTone();
    try {
      pc = new RTCPeerConnection();
      micTrack = destination.stream.getAudioTracks()[0];
      if (!micTrack) throw new Error("Microphone destination has no audio track");
      pc.addTrack(micTrack, destination.stream);
      dc = pc.createDataChannel("oai-events");
      dc.onmessage = (e) => {
        let event;
        try { event = JSON.parse(e.data); } catch (_) { return; }
        if (event.type === "session.started") {
          stopConnectionTone();
          if (!t0) t0 = performance.now();
          if (!ending) setState("live");
          publishAudioState();
        }
      };
      remoteAudio = new Audio();
      remoteAudio.autoplay = true;
      remoteAudio.hidden = true;
      pc.ontrack = (e) => {
        remoteAudio.srcObject = e.streams[0];
        // Larry's voice, not the microphone, drives the orb.
        try { ctx.createMediaStreamSource(e.streams[0]).connect(meter); } catch (_) { /* no level */ }
        const playback = remoteAudio.play();
        if (playback && playback.catch) playback.catch(() => {});
      };
      pc.onconnectionstatechange = () => {
        if (pc && pc.connectionState === "failed") fail("live.err.dropped");
        if (!audioState().ready) stopClip();
        publishAudioState();
      };
      await pc.setLocalDescription(await pc.createOffer());
      await waitForIceGathering(pc);
    } catch (_) {
      teardown();
      return fail("live.err.dropped");
    }
    const url = new URL("/api/live/control", location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(url.href);
    ws.onopen = () => {
      ws.send(JSON.stringify({
        event: "start", call_sid: admission.call_sid, stream_sid: admission.stream_sid,
        token: admission.token, sdp: pc && pc.localDescription ? pc.localDescription.sdp : "",
      }));
      startedAt = Date.now();
      clock.hidden = false;
      tick();
      clockTimer = setInterval(tick, 1000);
      updateJitterDelay();
      statsTimer = setInterval(updateJitterDelay, 1000);
      // The control socket is open; remain Connecting until GPT-Live confirms startup.
    };
    ws.onmessage = (e) => onMessage(e.data);
    ws.onerror = () => { if (!ending) fail("live.err.dropped"); };
    ws.onclose = (e) => {
      const wasEnding = ending;
      teardown();
      if (serverStopReason && !["completed", "caller_hangup", "assistant_hangup", "budget"].includes(serverStopReason)) {
        fail("live.err.dropped");
        const reasons = {
          provider_unavailable: "GPT-Live could not start. Check the server's API key, model access, and connection logs.",
          provider_error: "GPT-Live reported an error. Check the server logs for the provider's response.",
          provider_closed: "GPT-Live closed the connection unexpectedly.",
          bridge_error: "The server encountered an error while handling the call. Check the server logs.",
        };
        errBox.textContent = reasons[serverStopReason] || `The call ended unexpectedly (${serverStopReason}).`;
        console.warn("GPT-Live session stopped:", serverStopReason);
      } else if (wasEnding || e.code === 1000 || e.code === 1005) setState("idle");
      else if (e.code === 1008) fail("live.err.refused");
      else fail("live.err.dropped");
    };
  }

  function teardown() {
    stopClip();
    stopConnectionTone();
    clearInterval(clockTimer);
    clearInterval(levelTimer);
    clearInterval(statsTimer);
    revealHeard();
    cutTranscript(playedSamples());
    settleIslands();
    said = null;
    cut.clear();
    micLevel = 0;
    orb.style.removeProperty("--level");
    if (source) { try { source.disconnect(); } catch (_) { /* gone */ } }
    if (dc) { try { dc.close(); } catch (_) { /* gone */ } }
    if (pc) { try { pc.close(); } catch (_) { /* gone */ } }
    if (remoteAudio) {
      remoteAudio.pause();
      remoteAudio.srcObject = null;
      remoteAudio.remove();
    }
    if (destination) destination.stream.getTracks().forEach((track) => track.stop());
    if (mic) mic.getTracks().forEach((track) => track.stop());
    if (ctx) ctx.close().catch(() => {});
    audioSession("playback");
    source = mic = ctx = meter = micMeter = band = micGain = null;
    destination = micTrack = pc = dc = remoteAudio = null;
    t0 = jitterDelay = directSpeakingUntil = 0;
    lastMicLoudAt = lastRemoteLoudAt = remoteQuietSince = 0;
    remoteSpeaking = false;
    rtcStatsRuns = 0;
    latestRtcStats = latestRttMs = null;
    clock.hidden = true;
    clock.textContent = "00:00";
    ws = null;
    muted = false;
    muteBtn.setAttribute("aria-pressed", "false");
    muteBtn.textContent = t("live.mute");
    publishAudioState();
  }

  function stop() {
    ending = true;
    stopClip();
    setState("ending");
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ event: "stop" }));
      ws.close(1000);
    } else {
      teardown();
      setState("idle");
    }
  }

  startBtn.addEventListener("click", start);
  stopBtn.addEventListener("click", stop);
  muteBtn.addEventListener("click", () => {
    muted = !muted;
    updateMicGain();
    muteBtn.setAttribute("aria-pressed", String(muted));
    muteBtn.textContent = t(muted ? "live.unmute" : "live.mute");
  });
  // Hi-fi starts as Voice settings on the account page left it; the bar changes it before a session.
  if (hifiBtn) {
    setHifi(pref(HIFI_KEY) === "1");
    hifiBtn.addEventListener("click", () => setHifi(!hifi()));
  }
  window.addEventListener("pagehide", () => { if (ws) stop(); });
  setState("idle");
})();
