// The Voice tab: capture and review of a recorded discussion.
//
// Audio never touches this app's server. The page sends it straight to a
// voice service the household runs itself, paired per device, and this file
// is the whole of the page's side of that contract (docs/decisions/0028).
// Nothing here calls `/api/`: in a passive discussion the agent is sent
// nothing, and the simplest way to keep that true is to have no code that
// could.
//
// Three rules the code below is arranged around:
//   - The microphone opens only from a press of Start or Resume. A reload, a
//     lost connection and a lost device all end in a state that says the
//     microphone is off and waits to be told.
//   - Every chunk is numbered and kept until the service says it has it, so
//     a reconnect resends what was not acknowledged and nothing twice.
//   - Text from the service and from people is only ever set as
//     `textContent`.
//
// The top of the file is pure (no DOM, no network) and exported on
// `window.Voice` so a browser check can call it directly, as with view.js.
(function () {
  'use strict';

  const STORE_ENABLED = 'memory-agent:voice';
  const STORE_PAIRING = 'memory-agent:voice-pairing';
  const STORE_SESSION = 'memory-agent:voice-session';
  const CHUNK_MS = 1000;
  const FLUSH_WAIT_MS = 5000;
  const POLL_MS = 1000;
  const BUILTIN_ORDER = ['guest', 'unknown', 'ignore'];
  const ACTIVE = new Set(['starting', 'capturing', 'paused', 'interrupted']);
  const INTERRUPTIONS = {
    connection: 'The connection to the voice service was lost.',
    device: 'The microphone stopped.',
    reload: 'This page was closed or reloaded while recording.',
  };
  const GAP_LABELS = {
    paused: 'Paused',
    connection: 'Connection lost',
    device: 'Microphone stopped',
  };

  // --- pure ---------------------------------------------------------------

  function clock(ms) {
    const total = Math.max(0, Math.floor(ms / 1000));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = String(total % 60).padStart(2, '0');
    return h ? h + ':' + String(m).padStart(2, '0') + ':' + s : m + ':' + s;
  }

  function duration(ms) {
    if (ms == null) return '';
    const s = Math.round(ms / 1000);
    if (s < 60) return s + ' s';
    return Math.floor(s / 60) + ' min ' + (s % 60) + ' s';
  }

  // A service address the page can actually reach. An https page may not
  // call plain http, except on the machine it is running on.
  function serviceOrigin(input, pageProtocol) {
    let url;
    try { url = new URL(String(input).trim()); } catch { return null; }
    if (url.protocol === 'https:') return url.origin;
    if (url.protocol !== 'http:') return null;
    const local = ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname);
    return local || pageProtocol === 'http:' ? url.origin : null;
  }

  function speakerName(speakers, key) {
    const s = speakers && Object.prototype.hasOwnProperty.call(speakers, key) ? speakers[key] : null;
    return s ? (s.name || s.label || key) : key;
  }

  // Insert or replace by id, ordered by start time. An older revision
  // arriving late never replaces a newer one.
  function upsertSegment(list, segment) {
    const at = list.findIndex((s) => s.id === segment.id);
    if (at >= 0) {
      if (list[at].rev > segment.rev) return list;
      const next = list.slice();
      next[at] = segment;
      return next;
    }
    const next = list.concat([segment]);
    next.sort((a, b) => a.start_ms - b.start_ms || (a.id < b.id ? -1 : 1));
    return next;
  }

  // A gap the service reports twice (opened, then closed) is one gap.
  function upsertGap(list, gap) {
    const last = list[list.length - 1];
    if (last && last.wall_ms == null && last.at_ms === gap.at_ms && last.reason === gap.reason) {
      return list.slice(0, -1).concat([gap]);
    }
    return list.concat([gap]);
  }

  // Segments and gaps as one ordered list. A gap sits before the first
  // segment that starts at or after it.
  function timeline(segments, gaps) {
    const items = [];
    let g = 0;
    for (const segment of segments) {
      while (g < gaps.length && gaps[g].at_ms <= segment.start_ms) {
        items.push({ key: 'gap:' + g, gap: gaps[g] });
        g += 1;
      }
      items.push({ key: segment.id, segment });
    }
    for (; g < gaps.length; g += 1) items.push({ key: 'gap:' + g, gap: gaps[g] });
    return items;
  }

  function linesSpokenBy(segments, key) {
    return segments.filter((s) => s.speaker === key).length;
  }

  // One chunk on the wire: sequence number and duration, then the audio.
  function frame(seq, durationMs, audio) {
    const out = new Uint8Array(8 + audio.byteLength);
    const view = new DataView(out.buffer);
    view.setUint32(0, seq);
    view.setUint32(4, durationMs);
    out.set(new Uint8Array(audio), 8);
    return out.buffer;
  }

  // --- state --------------------------------------------------------------

  const S = {
    phase: 'off',
    pairing: null,       // {url, token, expires_at}
    caps: null,
    unreachable: false,
    session: null,       // {id, conversationId, conversationTitle, title, expiresAt}
    segments: [],
    gaps: [],
    speakers: {},
    capturedMs: 0,
    lastChunkAt: 0,
    seq: 0,
    unacked: new Map(),
    sendChain: Promise.resolve(),
    ws: null,
    stream: null,
    recorder: null,
    audioCtx: null,
    analyser: null,
    ticker: null,
    interruption: null,
    error: '',
    notice: '',
    undo: [],
    open: null,          // {id, kind: 'text'|'speaker', preview}
    confirming: null,    // 'discard' | 'another'
    busy: false,
  };
  let deps = null;
  let root = null;
  let indicator = null;
  let liveRegion = null;

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }

  function button(cls, text, onClick) {
    const b = el('button', cls, text);
    b.type = 'button';
    b.addEventListener('click', onClick);
    return b;
  }

  function load(key) {
    try { return JSON.parse(localStorage.getItem(key) || 'null'); } catch { return null; }
  }

  function save(key, value) {
    if (value == null) localStorage.removeItem(key);
    else localStorage.setItem(key, JSON.stringify(value));
  }

  function host() {
    try { return new URL(S.pairing.url).host; } catch { return ''; }
  }

  function setPhase(phase) {
    const was = ACTIVE.has(S.phase);
    S.phase = phase;
    const now = ACTIVE.has(phase);
    if (was !== now && deps) deps.onLock(now);
    if (phase === 'capturing') startTicker(); else stopTicker();
    render();
  }

  function announce(text) {
    if (liveRegion) liveRegion.textContent = text;
  }

  // --- the service --------------------------------------------------------

  async function api(method, path, body) {
    let res;
    try {
      res = await fetch(S.pairing.url + path, {
        method,
        headers: { Authorization: 'Bearer ' + S.pairing.token, 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch {
      throw new Error('The voice service at ' + host() + ' did not answer.');
    }
    if (res.status === 401) {
      await pairingEnded('The pairing with the voice service has expired. Pair again to continue.');
      throw new Error('Pairing expired.');
    }
    if (res.status === 204) return null;
    let data = null;
    try { data = await res.json(); } catch {}
    if (!res.ok) {
      const err = new Error((data && data.detail) || 'The voice service answered ' + res.status + '.');
      err.status = res.status;
      throw err;
    }
    return data;
  }

  async function pairingEnded(message) {
    S.pairing = null;
    save(STORE_PAIRING, null);
    await releaseMic();
    closeSocket();
    S.error = message;
    setPhase('unpaired');
  }

  async function pair(address, code) {
    const origin = serviceOrigin(address, location.protocol);
    if (!origin) {
      throw new Error('That address will not work from this page. It needs to start with https://.');
    }
    let res;
    try {
      res = await fetch(origin + '/pair', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code }),
      });
    } catch {
      throw new Error('Nothing answered at ' + new URL(origin).host + '. Check the address, that the service is running, and that this browser trusts its certificate.');
    }
    let data = null;
    try { data = await res.json(); } catch {}
    if (!res.ok || !data || !data.token) {
      throw new Error((data && data.detail) || 'Pairing was refused (' + res.status + ').');
    }
    S.pairing = { url: origin, token: data.token, expires_at: data.expires_at };
    save(STORE_PAIRING, S.pairing);
  }

  async function loadCapabilities() {
    S.unreachable = false;
    try {
      const res = await fetch(S.pairing.url + '/capabilities');
      S.caps = res.ok ? await res.json() : null;
      if (!res.ok) S.unreachable = true;
    } catch {
      S.caps = null;
      S.unreachable = true;
    }
  }

  function adopt(snapshot) {
    S.segments = (snapshot.segments || []).slice().sort((a, b) => a.start_ms - b.start_ms);
    S.gaps = snapshot.gaps || [];
    S.speakers = snapshot.speakers || {};
    S.capturedMs = snapshot.recorded_ms || 0;
    S.seq = snapshot.next_seq || 0;
    if (S.session) {
      S.session.title = snapshot.title || '';
      S.session.expiresAt = snapshot.expires_at;
    }
  }

  // --- the stream ---------------------------------------------------------

  function connect() {
    return new Promise((resolve, reject) => {
      let greeted = false;
      const ws = new WebSocket(S.pairing.url.replace(/^http/, 'ws') + '/sessions/' + encodeURIComponent(S.session.id) + '/stream');
      ws.binaryType = 'arraybuffer';
      S.ws = ws;
      ws.addEventListener('open', () => ws.send(JSON.stringify({ token: S.pairing.token })));
      ws.addEventListener('message', (e) => {
        let m;
        try { m = JSON.parse(e.data); } catch { return; }
        if (m.type === 'hello') {
          greeted = true;
          // The service says what it has. Anything it lacks is resent in
          // order; anything it has is forgotten here.
          for (const seq of Array.from(S.unacked.keys())) if (seq < m.next_seq) S.unacked.delete(seq);
          resend(m.next_seq);
          resolve(m);
        } else {
          onServiceMessage(m);
        }
      });
      ws.addEventListener('close', () => {
        if (S.ws !== ws) return;
        S.ws = null;
        if (!greeted) reject(new Error('The voice service closed the connection.'));
        else if (S.phase === 'capturing') interrupt('connection');
        else render();
      });
    });
  }

  function resend(from) {
    const seqs = Array.from(S.unacked.keys()).filter((s) => s >= from).sort((a, b) => a - b);
    for (const seq of seqs) transmit(S.unacked.get(seq));
  }

  function transmit(buffer) {
    if (S.ws && S.ws.readyState === WebSocket.OPEN) S.ws.send(buffer);
  }

  function control(message) {
    if (S.ws && S.ws.readyState === WebSocket.OPEN) S.ws.send(JSON.stringify(message));
  }

  function closeSocket() {
    const ws = S.ws;
    S.ws = null;
    if (ws) try { ws.close(); } catch {}
  }

  function onServiceMessage(m) {
    if (m.type === 'ack') {
      S.unacked.delete(m.seq);
      drawStatus();
    } else if (m.type === 'nack') {
      resend(m.expected);
    } else if (m.type === 'segment') {
      S.segments = upsertSegment(S.segments, m.segment);
      if (m.speakers) S.speakers = m.speakers;
      drawTimeline();
    } else if (m.type === 'gap') {
      S.gaps = upsertGap(S.gaps, m.gap);
      drawTimeline();
    }
  }

  // --- the microphone -----------------------------------------------------

  async function openMic() {
    if (!navigator.mediaDevices || !window.MediaRecorder) {
      throw new Error('This browser cannot record here. Recording needs a secure (https) page and a current browser.');
    }
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
    } catch (err) {
      if (err && (err.name === 'NotAllowedError' || err.name === 'SecurityError')) {
        throw new Error('The browser refused the microphone. Allow it for this site, then press the button again.');
      }
      throw new Error('No microphone could be opened' + (err && err.name ? ' (' + err.name + ').' : '.'));
    }
    S.stream = stream;
    for (const track of stream.getAudioTracks()) {
      track.addEventListener('ended', () => { if (S.stream === stream) interrupt('device'); });
    }
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (Ctx) {
      try {
        S.audioCtx = new Ctx();
        S.analyser = S.audioCtx.createAnalyser();
        S.analyser.fftSize = 512;
        S.audioCtx.createMediaStreamSource(stream).connect(S.analyser);
      } catch { S.analyser = null; }
    }
    const mime = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4'].find((m) => MediaRecorder.isTypeSupported(m));
    const recorder = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
    S.recorder = recorder;
    S.lastChunkAt = performance.now();
    recorder.addEventListener('dataavailable', (e) => onAudio(e.data));
    recorder.addEventListener('error', () => { if (S.recorder === recorder) interrupt('device'); });
    // Each press of Start or Resume begins a new container, so the service
    // is told the format each time.
    control({ type: 'format', mime: recorder.mimeType || mime || '' });
    recorder.start(CHUNK_MS);
  }

  function onAudio(blob) {
    const now = performance.now();
    const ms = Math.max(1, Math.round(now - S.lastChunkAt));
    if (!blob || !blob.size) return;
    S.lastChunkAt = now;
    // Numbered here, before anything is awaited, so chunks keep their order.
    const seq = S.seq;
    S.seq += 1;
    S.capturedMs += ms;
    S.unacked.set(seq, null);
    S.sendChain = S.sendChain.then(async () => {
      const buffer = frame(seq, ms, await blob.arrayBuffer());
      if (!S.unacked.has(seq)) return;
      S.unacked.set(seq, buffer);
      transmit(buffer);
    }).catch(() => {});
  }

  // Stops the recorder and the tracks in the same tick, which is what turns
  // the browser's recording indicator off. Resolves once the recorder's last
  // chunk has been numbered and handed to the socket.
  function releaseMic() {
    const recorder = S.recorder;
    const stream = S.stream;
    const ctx = S.audioCtx;
    S.recorder = null;
    S.stream = null;
    S.audioCtx = null;
    S.analyser = null;
    const stopped = new Promise((resolve) => {
      if (recorder && recorder.state !== 'inactive') {
        recorder.addEventListener('stop', resolve, { once: true });
        try { recorder.stop(); } catch { resolve(); }
      } else {
        resolve();
      }
    });
    if (stream) for (const track of stream.getTracks()) track.stop();
    if (ctx) ctx.close().catch(() => {});
    return stopped.then(() => S.sendChain);
  }

  function level() {
    if (!S.analyser) return 0;
    const data = new Uint8Array(S.analyser.fftSize);
    S.analyser.getByteTimeDomainData(data);
    let sum = 0;
    for (const v of data) sum += ((v - 128) / 128) ** 2;
    return Math.min(1, Math.sqrt(sum / data.length) * 4);
  }

  function elapsed() {
    return S.capturedMs + (S.phase === 'capturing' && S.recorder ? performance.now() - S.lastChunkAt : 0);
  }

  function startTicker() {
    if (!S.ticker) S.ticker = setInterval(drawStatus, 100);
  }

  function stopTicker() {
    if (S.ticker) clearInterval(S.ticker);
    S.ticker = null;
  }

  // --- what a person can do -----------------------------------------------

  async function start(form) {
    const conversation = deps.conversation();
    if (!conversation.id) { S.error = 'Open a conversation first.'; render(); return; }
    S.error = '';
    S.notice = '';
    setPhase('starting');
    let created = null;
    try {
      created = await api('POST', '/sessions', {
        mode: 'discussion',
        conversation_id: conversation.id,
        consent: true,
        title: form.title || undefined,
        participants: form.participants,
        retention: { audio_hours: form.audioHours },
      });
      S.session = { id: created.session_id, conversationId: conversation.id, conversationTitle: conversation.title };
      S.unacked = new Map();
      S.sendChain = Promise.resolve();
      S.undo = [];
      adopt(created);
      save(STORE_SESSION, { url: S.pairing.url, session_id: created.session_id, conversation_id: conversation.id, conversation_title: conversation.title });
      await connect();
      await openMic();
      announce('Recording started.');
      setPhase('capturing');
    } catch (err) {
      await releaseMic();
      closeSocket();
      // A session that never recorded is not worth keeping on the service.
      if (created && S.pairing) try { await api('DELETE', '/sessions/' + created.session_id); } catch {}
      if (S.phase === 'unpaired') return;
      S.session = null;
      save(STORE_SESSION, null);
      S.error = String(err.message || err);
      setPhase('setup');
    }
  }

  async function pause() {
    if (S.phase !== 'capturing') return;
    setPhase('paused');
    announce('Paused. The microphone is off.');
    await releaseMic();
    // Resume may already have been pressed while the last chunk was flushing.
    if (S.phase === 'paused') control({ type: 'pause' });
  }

  async function interrupt(reason) {
    if (S.phase !== 'capturing') return;
    S.interruption = reason;
    setPhase('interrupted');
    announce(INTERRUPTIONS[reason] + ' The microphone is off.');
    await releaseMic();
    if (reason === 'device') control({ type: 'pause', reason: 'device' });
  }

  async function resume() {
    if (S.phase !== 'paused' && S.phase !== 'interrupted') return;
    const back = S.phase;
    S.error = '';
    setPhase('starting');
    try {
      if (!S.ws) await connect();
      await openMic();
      control({ type: 'resume' });
      S.interruption = null;
      announce('Recording resumed.');
      setPhase('capturing');
    } catch (err) {
      await releaseMic();
      if (S.phase === 'unpaired') return;
      S.error = String(err.message || err);
      if (back === 'paused' && !S.ws) S.interruption = 'connection';
      setPhase(back === 'paused' && S.ws ? 'paused' : 'interrupted');
    }
  }

  function waitForAcks() {
    return new Promise((resolve) => {
      const began = performance.now();
      (function check() {
        if (!S.unacked.size || !S.ws || performance.now() - began > FLUSH_WAIT_MS) resolve();
        else setTimeout(check, 50);
      })();
    });
  }

  async function stop() {
    if (!ACTIVE.has(S.phase) || S.phase === 'starting') return;
    S.error = '';
    setPhase('finalizing');
    announce('Stopped. The microphone is off.');
    await releaseMic();
    try {
      // What the service has not acknowledged is offered once more before
      // the recording is closed.
      if (S.unacked.size && !S.ws) try { await connect(); } catch {}
      await waitForAcks();
      if (S.unacked.size) {
        S.notice = 'The last ' + duration(S.unacked.size * CHUNK_MS) + ' of audio did not reach the voice service and is not in this transcript.';
      }
      await api('POST', '/sessions/' + S.session.id + '/finish');
      closeSocket();
      S.unacked = new Map();
      await settle();
    } catch (err) {
      if (S.phase === 'unpaired') return;
      S.error = String(err.message || err);
      render();
    }
  }

  // Wait for the service to finish going over the recording, then review.
  async function settle() {
    const id = S.session.id;
    for (;;) {
      const snapshot = await api('GET', '/sessions/' + id);
      if (!S.session || S.session.id !== id || S.phase !== 'finalizing') return;
      if (snapshot.state === 'ready') {
        adopt(snapshot);
        setPhase('review');
        return;
      }
      await new Promise((r) => setTimeout(r, POLL_MS));
    }
  }

  function forget() {
    S.session = null;
    S.segments = [];
    S.gaps = [];
    S.speakers = {};
    S.capturedMs = 0;
    S.seq = 0;
    S.unacked = new Map();
    S.undo = [];
    S.open = null;
    S.confirming = null;
    S.interruption = null;
    S.notice = '';
    save(STORE_SESSION, null);
  }

  async function discard() {
    S.busy = true;
    render();
    await releaseMic();
    closeSocket();
    try {
      await api('DELETE', '/sessions/' + S.session.id);
    } catch (err) {
      if (S.phase === 'unpaired') return;
      // Already gone is the outcome that was asked for.
      if (err.status !== 404) {
        S.busy = false;
        S.confirming = null;
        S.error = 'Not discarded: ' + String(err.message || err);
        if (S.phase === 'capturing') { S.interruption = 'connection'; setPhase('interrupted'); } else render();
        return;
      }
    }
    S.busy = false;
    S.error = '';
    forget();
    announce('Recording discarded.');
    setPhase('setup');
  }

  function startAnother() {
    forget();
    S.error = '';
    setPhase('setup');
  }

  async function unpair() {
    S.pairing = null;
    S.caps = null;
    save(STORE_PAIRING, null);
    S.error = '';
    setPhase('unpaired');
  }

  // --- corrections --------------------------------------------------------

  function replaceSegment(segment) {
    S.segments = S.segments.map((s) => (s.id === segment.id ? segment : s));
  }

  async function correct(work) {
    S.error = '';
    try {
      await work();
    } catch (err) {
      if (S.phase === 'unpaired') return;
      S.error = String(err.message || err);
    }
    render();
  }

  function editText(segment, text) {
    return correct(async () => {
      const before = segment.edited.includes('text') ? segment.text : null;
      replaceSegment(await api('PATCH', '/sessions/' + S.session.id + '/segments/' + segment.id, { text }));
      S.open = null;
      S.undo.push({
        label: 'the text at ' + clock(segment.start_ms),
        run: async () => replaceSegment(await api('PATCH', '/sessions/' + S.session.id + '/segments/' + segment.id, { text: before })),
      });
    });
  }

  function relabelLine(segment, key, newName) {
    return correct(async () => {
      const before = segment.edited.includes('speaker') ? segment.speaker : null;
      let target = key;
      if (newName) {
        const added = await api('POST', '/sessions/' + S.session.id + '/speakers', { name: newName });
        S.speakers = Object.assign({}, S.speakers, { [added.key]: { label: added.label, name: added.name, kind: added.kind } });
        target = added.key;
      }
      replaceSegment(await api('PATCH', '/sessions/' + S.session.id + '/segments/' + segment.id, { speaker: target }));
      S.open = null;
      S.undo.push({
        label: 'the speaker at ' + clock(segment.start_ms),
        run: async () => replaceSegment(await api('PATCH', '/sessions/' + S.session.id + '/segments/' + segment.id, { speaker: before })),
      });
    });
  }

  function renameEverywhere(key, name) {
    return correct(async () => {
      const before = S.speakers[key].name;
      const was = speakerName(S.speakers, key);
      const lines = linesSpokenBy(S.segments, key);
      const apply = async (value) => {
        const s = await api('PATCH', '/sessions/' + S.session.id + '/speakers/' + encodeURIComponent(key), { name: value });
        S.speakers = Object.assign({}, S.speakers, { [key]: { label: s.label, name: s.name, kind: s.kind } });
      };
      await apply(name);
      S.open = null;
      S.undo.push({ label: 'renaming ' + was + ' to ' + name + ' on ' + lines + (lines === 1 ? ' line' : ' lines'), run: () => apply(before) });
    });
  }

  function undoLast() {
    const last = S.undo[S.undo.length - 1];
    if (!last) return Promise.resolve();
    return correct(async () => {
      await last.run();
      S.undo.pop();
      announce('Undid ' + last.label + '.');
    });
  }

  // --- drawing ------------------------------------------------------------

  let statusEls = null;
  let timelineEl = null;
  const rows = new Map(); // item key -> {node, sig}

  function render() {
    if (!root) return;
    statusEls = null;
    timelineEl = null;
    rows.clear();
    root.textContent = '';
    liveRegion = el('div', 'voice-live');
    liveRegion.setAttribute('aria-live', 'polite');
    root.appendChild(liveRegion);
    if (S.error) {
      const err = el('div', 'voice-error', S.error);
      err.setAttribute('role', 'alert');
      root.appendChild(err);
    }
    const draw = {
      unpaired: drawUnpaired, setup: drawSetup, starting: drawCapture, capturing: drawCapture,
      paused: drawCapture, interrupted: drawCapture, finalizing: drawFinalizing, review: drawReview,
    }[S.phase];
    if (draw) draw();
    drawIndicator();
  }

  function field(labelText, control, help) {
    const wrap = el('label', 'voice-field');
    wrap.appendChild(el('span', 'voice-label', labelText));
    wrap.appendChild(control);
    if (help) wrap.appendChild(el('span', 'voice-help', help));
    return wrap;
  }

  function textInput(placeholder, value) {
    const input = el('input');
    input.type = 'text';
    input.placeholder = placeholder || '';
    input.value = value || '';
    input.autocomplete = 'off';
    return input;
  }

  function drawUnpaired() {
    const box = el('form', 'voice-card');
    box.appendChild(el('h2', 'voice-title', 'Pair a voice service'));
    box.appendChild(el('p', 'voice-text', 'Voice needs a voice service running on a computer in your home. Audio goes from this device straight to that service. This app\'s server never receives it.'));
    const address = textInput('https://voice.home.example');
    address.inputMode = 'url';
    const code = textInput('6 digits');
    code.inputMode = 'numeric';
    box.appendChild(field('Service address', address));
    box.appendChild(field('Pairing code', code, 'The voice service shows this code when it starts.'));
    const go = el('button', 'filled-btn', 'Pair this device');
    go.type = 'submit';
    box.appendChild(go);
    box.addEventListener('submit', async (e) => {
      e.preventDefault();
      go.disabled = true;
      S.error = '';
      try {
        await pair(address.value, code.value.trim());
        await enter();
      } catch (err) {
        S.error = String(err.message || err);
        render();
        const again = root.querySelector('.voice-card input');
        if (again) again.value = address.value;
      }
    });
    root.appendChild(box);
  }

  function drawSetup() {
    const conversation = deps.conversation();
    const box = el('form', 'voice-card');
    if (S.unreachable) {
      const warn = el('div', 'voice-banner', 'The voice service at ' + host() + ' is not answering. Text chat still works.');
      warn.appendChild(button('text-btn', 'Try again', enter));
      box.appendChild(warn);
    } else if (S.caps && S.caps.stub) {
      box.appendChild(el('div', 'voice-banner', 'This is a test service. The transcript it produces is a fixed script, not what is said, and it keeps no audio.'));
    }

    const modes = el('fieldset', 'voice-modes');
    modes.appendChild(el('legend', 'voice-label', 'What is this for?'));
    const mode = (value, title, text, enabled) => {
      const wrap = el('label', 'voice-mode' + (enabled ? '' : ' unavailable'));
      const radio = el('input');
      radio.type = 'radio';
      radio.name = 'voice-mode';
      radio.value = value;
      radio.checked = enabled;
      radio.disabled = !enabled;
      wrap.appendChild(radio);
      const words = el('span', 'voice-mode-words');
      words.appendChild(el('span', 'voice-mode-title', title));
      words.appendChild(el('span', 'voice-help', text));
      wrap.appendChild(words);
      modes.appendChild(wrap);
    };
    mode('discussion', 'Discussion', 'Record and transcribe a conversation between people. The agent is not sent anything.', true);
    mode('talk', 'Talk', 'Speak to the agent in turn. Not built yet.', false);
    box.appendChild(modes);

    const where = el('dl', 'voice-where');
    const row = (term, text) => { where.appendChild(el('dt', '', term)); where.appendChild(el('dd', '', text)); };
    row('Audio', 'Goes to ' + host() + ', and nowhere else.');
    row('Transcript', 'Stays on ' + host() + '. Nothing is added to the wiki.');
    row('Agent', 'Sent nothing while this records.');
    row('Conversation', conversation.title || 'None open');
    box.appendChild(where);

    const title = textInput('Optional');
    const people = textInput('Optional, separated by commas');
    box.appendChild(field('Title', title));
    box.appendChild(field('Who is here', people, 'Names are for your own reference. Nobody has to be enrolled.'));

    const keep = el('select');
    for (const [hours, text] of [[24, 'Delete after 24 hours'], [168, 'Keep for 7 days']]) {
      const opt = el('option', '', text);
      opt.value = String(hours);
      keep.appendChild(opt);
    }
    box.appendChild(field('Audio on the voice service', keep));

    const consent = el('label', 'voice-consent');
    const agreed = el('input');
    agreed.type = 'checkbox';
    consent.appendChild(agreed);
    consent.appendChild(el('span', '', 'Everyone here agrees to being recorded.'));
    box.appendChild(consent);

    const actions = el('div', 'voice-actions');
    const go = el('button', 'filled-btn', 'Start recording');
    go.type = 'submit';
    go.disabled = true;
    const ready = () => { go.disabled = !agreed.checked || S.unreachable || !conversation.id; };
    agreed.addEventListener('change', ready);
    actions.appendChild(go);
    actions.appendChild(button('text-btn', 'Unpair this device', unpair));
    box.appendChild(actions);
    box.addEventListener('submit', (e) => {
      e.preventDefault();
      if (go.disabled) return;
      start({
        title: title.value.trim(),
        participants: people.value.split(',').map((p) => p.trim()).filter(Boolean),
        audioHours: Number(keep.value),
      });
    });
    root.appendChild(box);
  }

  function stateText() {
    if (S.phase === 'starting') return 'Starting…';
    if (S.phase === 'capturing') return 'Recording';
    if (S.phase === 'paused') return 'Paused. The microphone is off.';
    if (S.phase === 'interrupted') return (INTERRUPTIONS[S.interruption] || 'Recording stopped.') + ' The microphone is off.';
    return '';
  }

  function connectionText() {
    if (!S.ws) return 'Not connected to ' + host();
    if (S.unacked.size > 2) return 'Connected, ' + S.unacked.size + ' s of audio waiting to send';
    return 'Connected to ' + host();
  }

  function drawCapture() {
    const bar = el('div', 'voice-bar ' + S.phase);
    const top = el('div', 'voice-bar-top');
    top.appendChild(el('span', 'rec-dot'));
    const time = el('span', 'voice-clock', clock(elapsed()));
    top.appendChild(time);
    const state = el('span', 'voice-state', stateText());
    top.appendChild(state);
    bar.appendChild(top);

    const meter = el('div', 'voice-meter');
    meter.setAttribute('role', 'meter');
    meter.setAttribute('aria-label', 'Microphone level');
    meter.setAttribute('aria-valuemin', '0');
    meter.setAttribute('aria-valuemax', '100');
    const fill = el('div', 'voice-meter-fill');
    meter.appendChild(fill);
    bar.appendChild(meter);

    const facts = el('div', 'voice-facts');
    const connection = el('span', '', connectionText());
    facts.appendChild(connection);
    facts.appendChild(el('span', '', 'Passive: the agent is sent nothing'));
    if (S.session && S.session.conversationTitle) facts.appendChild(el('span', '', 'Started in ' + S.session.conversationTitle));
    bar.appendChild(facts);

    const actions = el('div', 'voice-actions');
    if (S.phase === 'capturing') actions.appendChild(button('text-btn', 'Pause', pause));
    if (S.phase === 'paused' || S.phase === 'interrupted') actions.appendChild(button('filled-btn', 'Resume recording', resume));
    const stopBtn = button(S.phase === 'capturing' ? 'filled-btn' : 'text-btn', 'Stop', stop);
    stopBtn.disabled = S.phase === 'starting';
    actions.appendChild(stopBtn);
    actions.appendChild(discardControl());
    bar.appendChild(actions);
    root.appendChild(bar);
    statusEls = { time, fill, meter, connection };

    timelineEl = el('ol', 'voice-timeline');
    root.appendChild(timelineEl);
    drawTimeline();
    drawStatus();
  }

  function discardControl() {
    const wrap = el('span', 'voice-discard');
    if (S.confirming !== 'discard') {
      wrap.appendChild(button('text-btn danger', 'Discard', () => { S.confirming = 'discard'; render(); }));
      return wrap;
    }
    wrap.appendChild(el('span', 'voice-help', 'Delete this recording and its transcript from the voice service?'));
    const yes = button('text-btn danger', 'Discard it', discard);
    yes.disabled = S.busy;
    wrap.appendChild(yes);
    wrap.appendChild(button('text-btn', 'Keep', () => { S.confirming = null; render(); }));
    return wrap;
  }

  function drawStatus() {
    if (statusEls) {
      statusEls.time.textContent = clock(elapsed());
      const pct = S.phase === 'capturing' ? Math.round(level() * 100) : 0;
      statusEls.fill.style.width = pct + '%';
      statusEls.meter.setAttribute('aria-valuenow', String(pct));
      statusEls.connection.textContent = connectionText();
    }
    if (indicator && !indicator.wrap.hidden) indicator.time.textContent = clock(elapsed());
  }

  function drawFinalizing() {
    const box = el('div', 'voice-card');
    box.appendChild(el('h2', 'voice-title', 'Finishing'));
    box.appendChild(el('p', 'voice-text', 'The microphone is off. The voice service is going over the whole recording.'));
    if (S.notice) box.appendChild(el('p', 'voice-banner', S.notice));
    const actions = el('div', 'voice-actions');
    if (S.error) actions.appendChild(button('filled-btn', 'Try again', stopAgain));
    actions.appendChild(discardControl());
    box.appendChild(actions);
    root.appendChild(box);
  }

  // Finishing failed part-way (the service did not answer). Finish is
  // idempotent, so asking again is safe.
  async function stopAgain() {
    S.error = '';
    render();
    try {
      await api('POST', '/sessions/' + S.session.id + '/finish');
      await settle();
    } catch (err) {
      if (S.phase === 'unpaired') return;
      S.error = String(err.message || err);
      render();
    }
  }

  function drawReview() {
    const head = el('div', 'voice-card');
    head.appendChild(el('h2', 'voice-title', S.session.title || 'Recorded discussion'));
    const gaps = S.gaps.length;
    head.appendChild(el('p', 'voice-text',
      clock(S.capturedMs) + ' recorded' + (gaps ? ', ' + gaps + (gaps === 1 ? ' gap' : ' gaps') : '') +
      (S.session.conversationTitle ? ' · started in ' + S.session.conversationTitle : '')));
    head.appendChild(el('p', 'voice-help', 'Nothing here has been sent to the agent or added to the wiki. Names you give apply to this recording only.'));
    if (S.caps && S.caps.stub) head.appendChild(el('p', 'voice-banner', 'Test service: this transcript is a fixed script, not what was said.'));
    if (S.notice) head.appendChild(el('p', 'voice-banner', S.notice));
    const actions = el('div', 'voice-actions');
    const last = S.undo[S.undo.length - 1];
    const undo = button('text-btn', last ? 'Undo ' + last.label : 'Undo', undoLast);
    undo.disabled = !last;
    undo.classList.add('voice-undo');
    actions.appendChild(undo);
    if (S.confirming === 'another') {
      const until = S.session.expiresAt ? new Date(S.session.expiresAt * 1000).toLocaleString() : 'it expires';
      actions.appendChild(el('span', 'voice-help', 'This transcript stays on the voice service until ' + until + ', but this page cannot reopen it yet.'));
      actions.appendChild(button('text-btn', 'Leave it and start another', startAnother));
      actions.appendChild(button('text-btn', 'Stay', () => { S.confirming = null; render(); }));
    } else {
      actions.appendChild(button('text-btn', 'Start another', () => { S.confirming = 'another'; render(); }));
      actions.appendChild(discardControl());
    }
    head.appendChild(actions);
    root.appendChild(head);

    timelineEl = el('ol', 'voice-timeline review');
    root.appendChild(timelineEl);
    drawTimeline();
  }

  function gapRow(gap) {
    const li = el('li', 'voice-gap');
    const label = GAP_LABELS[gap.reason] || 'Gap';
    li.textContent = label + ' at ' + clock(gap.at_ms) + (gap.wall_ms == null ? '' : ' for ' + duration(gap.wall_ms)) + '. Nothing was recorded.';
    return li;
  }

  function speakerChoices() {
    const keys = Object.keys(S.speakers);
    const people = keys.filter((k) => S.speakers[k].kind !== 'builtin');
    const builtin = BUILTIN_ORDER.filter((k) => keys.includes(k));
    return people.concat(builtin);
  }

  function segmentRow(segment) {
    const reviewing = S.phase === 'review';
    const li = el('li', 'voice-seg' + (segment.final ? '' : ' provisional') + (segment.speaker === 'ignore' ? ' ignored' : ''));
    const head = el('div', 'voice-seg-head');
    head.appendChild(el('span', 'voice-time', clock(segment.start_ms)));
    const name = speakerName(S.speakers, segment.speaker);
    if (reviewing) {
      const who = button('voice-speaker', name, () => {
        S.open = S.open && S.open.id === segment.id && S.open.kind === 'speaker' ? null : { id: segment.id, kind: 'speaker' };
        render();
      });
      who.title = 'Change who said this';
      who.setAttribute('aria-expanded', String(!!(S.open && S.open.id === segment.id && S.open.kind === 'speaker')));
      head.appendChild(who);
    } else {
      head.appendChild(el('span', 'voice-speaker', name));
    }
    if (segment.overlap) head.appendChild(el('span', 'voice-flag', 'overlapping speech'));
    if (segment.uncertain) head.appendChild(el('span', 'voice-flag', 'uncertain'));
    if (segment.edited && segment.edited.length) head.appendChild(el('span', 'voice-flag edited', 'corrected'));
    li.appendChild(head);

    const editing = reviewing && S.open && S.open.id === segment.id;
    if (editing && S.open.kind === 'text') {
      li.appendChild(textEditor(segment));
    } else {
      const body = el('div', 'voice-seg-body');
      body.appendChild(el('span', 'voice-seg-text', segment.text + (segment.final ? '' : ' …')));
      if (reviewing) body.appendChild(button('text-btn small', 'Edit', () => { S.open = { id: segment.id, kind: 'text' }; render(); }));
      li.appendChild(body);
    }
    if (editing && S.open.kind === 'speaker') li.appendChild(speakerEditor(segment));
    return li;
  }

  function textEditor(segment) {
    const form = el('form', 'voice-edit');
    const area = el('textarea');
    area.value = segment.text;
    area.rows = 3;
    area.setAttribute('aria-label', 'Text at ' + clock(segment.start_ms));
    form.appendChild(area);
    const actions = el('div', 'voice-actions');
    const saveBtn = el('button', 'filled-btn', 'Save');
    saveBtn.type = 'submit';
    actions.appendChild(saveBtn);
    actions.appendChild(button('text-btn', 'Cancel', () => { S.open = null; render(); }));
    form.appendChild(actions);
    form.addEventListener('submit', (e) => {
      e.preventDefault();
      const text = area.value.trim();
      if (!text || text === segment.text) { S.open = null; render(); return; }
      editText(segment, text);
    });
    setTimeout(() => area.focus(), 0);
    return form;
  }

  function speakerEditor(segment) {
    const NEW = '\u0000new';
    const box = el('div', 'voice-edit');
    const one = el('form', 'voice-edit-part');
    const pick = el('select');
    for (const key of speakerChoices()) {
      const opt = el('option', '', speakerName(S.speakers, key));
      opt.value = key;
      opt.selected = key === segment.speaker;
      pick.appendChild(opt);
    }
    const fresh = el('option', '', 'Someone else…');
    fresh.value = NEW;
    pick.appendChild(fresh);
    const newName = textInput('Their name');
    newName.hidden = true;
    newName.setAttribute('aria-label', 'Name of the new speaker');
    pick.addEventListener('change', () => { newName.hidden = pick.value !== NEW; if (!newName.hidden) newName.focus(); });
    one.appendChild(field('This line was said by', pick));
    one.appendChild(newName);
    const applyOne = el('button', 'text-btn', 'Change this line');
    applyOne.type = 'submit';
    one.appendChild(applyOne);
    one.addEventListener('submit', (e) => {
      e.preventDefault();
      if (pick.value === NEW) {
        const name = newName.value.trim();
        if (name) relabelLine(segment, null, name);
      } else if (pick.value !== segment.speaker) {
        relabelLine(segment, pick.value);
      } else {
        S.open = null;
        render();
      }
    });
    box.appendChild(one);

    const key = segment.speaker;
    const speaker = S.speakers[key];
    if (speaker && speaker.kind !== 'builtin') {
      const all = el('form', 'voice-edit-part');
      const current = speakerName(S.speakers, key);
      const lines = linesSpokenBy(S.segments, key);
      const name = textInput('A name', S.open.preview || '');
      all.appendChild(field('Rename ' + current + ' everywhere', name));
      if (S.open.preview) {
        all.appendChild(el('p', 'voice-preview',
          lines + (lines === 1 ? ' line' : ' lines') + ' in this recording will show ' + S.open.preview + ' instead of ' + current + '. Nothing is remembered about this voice.'));
        const actions = el('div', 'voice-actions');
        actions.appendChild(button('filled-btn', 'Rename ' + lines + (lines === 1 ? ' line' : ' lines'), () => renameEverywhere(key, S.open.preview)));
        actions.appendChild(button('text-btn', 'Cancel', () => { S.open = null; render(); }));
        all.appendChild(actions);
      } else {
        const preview = el('button', 'text-btn', 'Preview');
        preview.type = 'submit';
        all.appendChild(preview);
      }
      all.addEventListener('submit', (e) => {
        e.preventDefault();
        const value = name.value.trim();
        if (!value || value === current) return;
        S.open = { id: segment.id, kind: 'speaker', preview: value };
        render();
      });
      box.appendChild(all);
    }
    return box;
  }

  // Rows are kept by key and replaced only when what they show changed, so
  // a revision arriving mid-recording does not rebuild the whole list.
  function drawTimeline() {
    if (!timelineEl) return;
    const items = timeline(S.segments, S.gaps);
    const stick = root.scrollHeight - root.scrollTop - root.clientHeight < 80;
    if (!items.length && !rows.size) {
      if (!timelineEl.firstChild) timelineEl.appendChild(el('li', 'voice-empty', S.phase === 'review' ? 'Nothing was transcribed.' : 'Speech will appear here.'));
      return;
    }
    const empty = timelineEl.querySelector('.voice-empty');
    if (empty) empty.remove();
    const seen = new Set();
    items.forEach((item, i) => {
      seen.add(item.key);
      const sig = item.gap
        ? JSON.stringify(item.gap)
        : JSON.stringify([item.segment, speakerName(S.speakers, item.segment.speaker), S.open && S.open.id === item.key ? S.open : null]);
      let row = rows.get(item.key);
      if (!row || row.sig !== sig) {
        const node = item.gap ? gapRow(item.gap) : segmentRow(item.segment);
        if (row) row.node.replaceWith(node);
        row = { node, sig };
        rows.set(item.key, row);
      }
      if (timelineEl.children[i] !== row.node) timelineEl.insertBefore(row.node, timelineEl.children[i] || null);
    });
    for (const [key, row] of rows) if (!seen.has(key)) { row.node.remove(); rows.delete(key); }
    if (stick && S.phase !== 'review') root.scrollTop = root.scrollHeight;
  }

  function drawIndicator() {
    if (!indicator) return;
    const on = ACTIVE.has(S.phase);
    indicator.wrap.hidden = !on;
    if (!on) return;
    indicator.wrap.className = 'rec-indicator ' + S.phase;
    indicator.time.textContent = clock(elapsed());
    indicator.state.textContent = S.phase === 'capturing' ? 'Recording' : S.phase === 'starting' ? 'Starting' : 'Mic off';
    indicator.jump.setAttribute('aria-label', stateText() + ' Show the recording.');
    indicator.stop.disabled = S.phase === 'starting';
  }

  function buildIndicator(wrap) {
    wrap.textContent = '';
    const jump = button('rec-jump', undefined, () => deps.showVoice());
    jump.appendChild(el('span', 'rec-dot'));
    const time = el('span', 'voice-clock');
    const state = el('span', 'rec-state');
    jump.appendChild(time);
    jump.appendChild(state);
    const stopBtn = button('rec-stop', 'Stop', () => { deps.showVoice(); stop(); });
    wrap.appendChild(jump);
    wrap.appendChild(stopBtn);
    indicator = { wrap, jump, time, state, stop: stopBtn };
  }

  // --- entry --------------------------------------------------------------

  // Decide where a paired device lands: an empty setup form, or a recording
  // this device left behind. A recording left open is NEVER resumed here.
  async function enter() {
    await loadCapabilities();
    const stored = load(STORE_SESSION);
    if (stored && stored.url === S.pairing.url && !S.unreachable) {
      try {
        const snapshot = await api('GET', '/sessions/' + stored.session_id);
        S.session = { id: stored.session_id, conversationId: stored.conversation_id, conversationTitle: stored.conversation_title };
        adopt(snapshot);
        if (snapshot.state === 'open') {
          S.interruption = 'reload';
          setPhase('interrupted');
        } else if (snapshot.state === 'ready') {
          setPhase('review');
        } else {
          setPhase('finalizing');
          settle().catch((err) => { if (S.phase !== 'unpaired') { S.error = String(err.message || err); render(); } });
        }
        return;
      } catch (err) {
        if (S.phase === 'unpaired') return;
        if (err.status === 404) save(STORE_SESSION, null);
      }
    }
    setPhase('setup');
  }

  function enabled() {
    const asked = new URLSearchParams(location.search).get('voice');
    if (asked === '1') localStorage.setItem(STORE_ENABLED, '1');
    if (asked === '0') localStorage.removeItem(STORE_ENABLED);
    return localStorage.getItem(STORE_ENABLED) === '1';
  }

  function init(options) {
    if (!enabled()) return false;
    deps = options;
    root = options.panel;
    buildIndicator(options.indicator);
    window.addEventListener('beforeunload', (e) => { if (ACTIVE.has(S.phase)) e.preventDefault(); });
    const pairing = load(STORE_PAIRING);
    if (pairing && pairing.url && pairing.token && (!pairing.expires_at || pairing.expires_at * 1000 > Date.now())) {
      S.pairing = pairing;
      root.appendChild(el('p', 'voice-text', 'Checking the voice service…'));
      enter();
    } else {
      save(STORE_PAIRING, null);
      setPhase('unpaired');
    }
    return true;
  }

  window.Voice = {
    init,
    // A conversation's title is read when the setup form is drawn, so the
    // page tells this module when it changes.
    conversationChanged: () => { if (S.phase === 'setup') render(); },
    active: () => ACTIVE.has(S.phase),
    phase: () => S.phase,
    pure: { clock, duration, serviceOrigin, speakerName, upsertSegment, upsertGap, timeline, linesSpokenBy, frame },
  };
})();
