/**
 * Support page: failed sessions (#2616) and spoken feedback (#2617).
 * API: backend/app/routers/failures.py and feedback.py.
 * All values go into the page as text, never as HTML.
 */
const BASE = location.pathname.replace(/\/support-web\/.*$/, '');
const LEAD_IN_MS = 5000; // start the recording a little before the failure
const FIREBASE = 'https://www.gstatic.com/firebasejs/10.14.1';

const TYPES = {
  recording_refused: 'Recording refused',
  recording_failed: 'Recording failed',
  recording_missing: 'Recording missing',
  recorder_failed: 'Own recorder failed',
  agent_error: 'AI agent error',
  agent_no_answer: 'AI gave no answer',
  agent_slow_answer: 'AI answer was slow',
  agent_missing: 'AI agent did not join',
  dropped_connection: 'Connection dropped',
  unclean_end: 'Call did not end cleanly',
};
const SESSION_TYPES = {
  human: 'Caller and supporter',
  ai_only: 'Caller and AI only',
  not_joined: 'Caller did not join',
};
const RECORDING_KINDS = {
  room_composite: 'Whole call',
  participant: 'One person',
  agent_voice: 'AI voice',
  track_video: 'Video only',
  track_audio: 'Audio only',
};

const $ = (id) => document.getElementById(id);
let auth = null;
let authMod = null;
let nextBefore = null;
let nextFeedback = null;
let detail = null;

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function clock(ms) {
  if (ms === null || ms === undefined) return '–';
  const s = Math.max(0, Math.round(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

async function api(path) {
  const token = await authMod.getIdToken(auth.currentUser);
  const resp = await fetch(`${BASE}${path}`, { headers: { Authorization: `Bearer ${token}` } });
  if (resp.status === 401) throw new Error('Sign in again.');
  if (resp.status === 403) throw new Error('This account cannot see recordings. Sign in with your lgitech.net account.');
  if (!resp.ok) throw new Error(`The server gave an error (HTTP ${resp.status}).`);
  return resp.json();
}

async function guarded(work) {
  $('message').textContent = '';
  try {
    await work();
  } catch (err) {
    $('message').textContent = err.message;
  }
}

async function loadList(append = false) {
  const query = new URLSearchParams({ days: $('daysFilter').value });
  if ($('typeFilter').value) query.set('failure_type', $('typeFilter').value);
  if (append && nextBefore) query.set('before', nextBefore);
  const page = await api(`/v1/admin/failures?${query}`);
  if (!append) $('rows').replaceChildren();
  for (const s of page.sessions) {
    const row = el('tr');
    row.append(el('td', new Date(s.last_failure_at).toLocaleString()));
    const kind = el('td', SESSION_TYPES[s.session_type] || s.session_type);
    kind.append(el('br'), el('span', s.session_id.slice(0, 8), 'muted'));
    row.append(kind, el('td', clock(s.duration_ms)));
    const tags = el('td');
    for (const [type, n] of Object.entries(s.counts)) {
      tags.append(el('span', `${TYPES[type] || type}${n > 1 ? ` ×${n}` : ''}`, 'tag'));
    }
    const open = el('button', 'Open');
    open.setAttribute('aria-label', `Open session ${s.session_id.slice(0, 8)}`);
    open.onclick = () => { location.hash = s.session_id; };
    const cell = el('td');
    cell.append(open);
    row.append(tags, cell);
    $('rows').append(row);
  }
  nextBefore = page.next_before;
  $('more').hidden = !nextBefore;
  $('empty').hidden = $('rows').children.length > 0;
}

function commentCell(f) {
  const cell = el('td', f.comment);
  if (f.status === 'partial') cell.append(el('br'), el('span', 'The call ended in the comment.', 'muted'));
  return cell;
}

function appText(s) {
  return [s.app_version, s.app_platform].filter(Boolean).join(', ') || 'unknown';
}

async function loadFeedback(append = false) {
  const query = new URLSearchParams({ days: $('daysFilter').value });
  if (append && nextFeedback) query.set('before', nextFeedback);
  const page = await api(`/v1/admin/feedback?${query}`);
  if (!append) $('feedbackRows').replaceChildren();
  for (const f of page.feedback) {
    const id = f.session_id.slice(0, 8);
    const open = el('button', 'Open');
    open.setAttribute('aria-label', `Open the feedback in session ${id}`);
    open.onclick = () => { location.hash = f.session_id; };
    const cell = el('td');
    cell.append(open);
    const row = el('tr');
    row.append(
      el('td', new Date(f.occurred_at).toLocaleString()), commentCell(f), el('td', appText(f)), el('td', id), cell,
    );
    $('feedbackRows').append(row);
  }
  nextFeedback = page.next_before;
  $('feedbackMore').hidden = !nextFeedback;
  $('feedbackEmpty').hidden = $('feedbackRows').children.length > 0;
}

const loadLists = () => Promise.all([loadList(), loadFeedback()]);

/** "Play" or "Show in transcript" for one moment of the call. */
function momentCell(m) {
  const cell = el('td');
  if (m.recording_id !== null || detail.transcript.length) {
    const button = el('button', m.recording_id !== null ? 'Play' : 'Show in transcript');
    button.onclick = () => {
      if (m.recording_id !== null) play(m.recording_id, m.recording_offset_ms);
      markTranscript(m.session_offset_ms ?? 0);
    };
    cell.append(button);
  }
  return cell;
}

function play(recordingId, offsetMs) {
  const rec = detail.recordings.find((r) => r.id === recordingId);
  if (!rec || !rec.download_url) return;
  const player = $('player');
  const start = Math.max(0, (offsetMs || 0) - LEAD_IN_MS) / 1000;
  $('recordingSelect').value = String(recordingId);
  if (player.dataset.recording !== String(recordingId)) {
    player.dataset.recording = String(recordingId);
    player.src = rec.download_url;
  }
  syncVoice();
  const seek = () => { player.currentTime = start; };
  if (player.readyState >= 1) seek();
  else player.addEventListener('loadedmetadata', seek, { once: true });
}

/**
 * A person's file does not have the AI voice, so its file plays beside it.
 * Both have a start time. The whole-call file has the AI voice already.
 */
function syncVoice() {
  const player = $('player');
  const voice = $('aiVoice');
  const rec = detail?.recordings.find((r) => String(r.id) === player.dataset.recording);
  $('aiVoiceLabel').hidden = !(rec && rec.kind === 'participant' && voices(rec).length);
  if ($('aiVoiceLabel').hidden || !$('aiVoiceOn').checked) {
    voice.pause();
    return;
  }
  const now = Date.parse(rec.started_at) + player.currentTime * 1000;
  // More than one file if the worker restarted in the call: the last one that started.
  const files = voices(rec);
  const file = files.filter((v) => Date.parse(v.started_at) <= now).pop() || files[0];
  if (voice.dataset.recording !== String(file.id)) {
    voice.dataset.recording = String(file.id);
    voice.src = file.download_url;
  }
  const at = (now - Date.parse(file.started_at)) / 1000;
  if (player.paused || player.seeking || player.readyState < 3
      || at < 0 || at >= file.duration_ms / 1000) {
    voice.pause();
    return;
  }
  voice.playbackRate = player.playbackRate;
  voice.volume = player.volume;
  voice.muted = player.muted;
  if (Math.abs(voice.currentTime - at) > 0.2) voice.currentTime = at;
  if (voice.paused) voice.play().catch(() => {});
}

function voices(rec) {
  return detail.recordings
    .filter((v) => v.kind === 'agent_voice' && v.download_url && v.started_at && rec.started_at)
    .sort((a, b) => Date.parse(a.started_at) - Date.parse(b.started_at));
}

function markTranscript(offsetMs) {
  let nearest = null;
  for (const line of $('transcript').children) {
    line.classList.remove('near');
    if (line.dataset.ms !== undefined && Number(line.dataset.ms) <= offsetMs) nearest = line;
  }
  if (nearest) {
    nearest.classList.add('near');
    nearest.scrollIntoView({ block: 'nearest' });
  }
}

function describe(d) {
  const parts = [];
  if (d.elapsed_ms !== undefined && d.elapsed_ms !== null) {
    parts.push(`${(d.elapsed_ms / 1000).toFixed(1)} s (limit ${(d.limit_ms / 1000).toFixed(0)} s)`);
  }
  if (d.kind) parts.push(RECORDING_KINDS[d.kind] || d.kind);
  for (const key of ['role', 'component', 'code']) if (d[key]) parts.push(d[key]);
  return parts.join(', ') || '–';
}

async function showDetail(sessionId) {
  detail = await api(`/v1/admin/failures/${encodeURIComponent(sessionId)}`);
  const s = detail.session;
  $('summary').textContent =
    `${SESSION_TYPES[s.session_type]}. ${new Date(s.created_at).toLocaleString()}. ` +
    `Length ${clock(s.duration_ms)}. App version: ${appText(s)}. Session ${s.session_id}`;

  $('failures').replaceChildren();
  for (const f of detail.failures) {
    const row = el('tr');
    row.append(
      el('td', clock(f.session_offset_ms)),
      el('td', TYPES[f.type] || f.type),
      el('td', describe(f.detail)),
      momentCell(f),
    );
    $('failures').append(row);
  }
  $('failuresSection').hidden = !detail.failures.length;

  $('feedback').replaceChildren();
  for (const f of detail.feedback) {
    const before = el('td');
    if (f.last_question) before.append(el('div', `Caller: ${f.last_question}`));
    if (f.last_answer) before.append(el('div', `AI: ${f.last_answer}`));
    const row = el('tr');
    row.append(
      el('td', clock(f.session_offset_ms)),
      commentCell(f),
      before,
      el('td', `${f.training_allowed ? 'Allowed' : 'Not allowed'} (consent text ${f.consent_text_version || 'none'})`),
      momentCell(f),
    );
    $('feedback').append(row);
  }
  $('feedbackSection').hidden = !detail.feedback.length;

  const playable = detail.recordings.filter((r) => r.download_url);
  $('recordingSelect').replaceChildren(
    ...playable.map((r) => {
      const option = el(
        'option', `${RECORDING_KINDS[r.kind] || r.kind}${r.role ? ` (${r.role})` : ''}${r.own ? ', own recorder' : ''}, ${clock(r.duration_ms)}`,
      );
      option.value = String(r.id);
      return option;
    }),
  );
  const player = $('player');
  player.removeAttribute('src');
  delete player.dataset.recording;
  player.load();
  $('noRecording').hidden = playable.length > 0;
  player.hidden = playable.length === 0;
  $('recordingSelect').parentElement.hidden = playable.length === 0;

  $('transcript').replaceChildren(
    ...detail.transcript.map((u) => {
      const line = el('p');
      line.dataset.ms = u.start_ms;
      line.append(el('span', `${clock(u.start_ms)} ${u.role}: `, 'muted'), u.text);
      return line;
    }),
  );
  if (!detail.transcript.length) $('transcript').append(el('p', 'No transcript.', 'muted'));

  const first = [...detail.failures, ...detail.feedback].find((f) => f.recording_id !== null);
  if (first) play(first.recording_id, first.recording_offset_ms);
  else if (playable.length) play(playable[0].id, 0);
  $('listView').hidden = true;
  $('detailView').hidden = false;
}

function route() {
  const id = location.hash.slice(1);
  $('player').pause();
  $('aiVoice').pause();
  if (id) return guarded(() => showDetail(id));
  $('detailView').hidden = true;
  $('listView').hidden = false;
  return guarded(loadLists);
}

async function start() {
  for (const [value, label] of Object.entries(TYPES)) {
    const option = el('option', label);
    option.value = value;
    $('typeFilter').append(option);
  }
  $('typeFilter').onchange = () => guarded(() => loadList());
  $('daysFilter').onchange = () => guarded(loadLists);
  $('more').onclick = () => guarded(() => loadList(true));
  $('feedbackMore').onclick = () => guarded(() => loadFeedback(true));
  $('back').onclick = () => { location.hash = ''; };
  $('recordingSelect').onchange = (e) => play(Number(e.target.value), 0);
  for (const name of ['play', 'pause', 'playing', 'waiting', 'seeking', 'seeked', 'timeupdate',
    'ended', 'ratechange', 'volumechange']) $('player').addEventListener(name, syncVoice);
  $('aiVoiceOn').onchange = syncVoice;
  $('player').onerror = () => {
    if ($('player').getAttribute('src')) {
      $('message').textContent = 'The file did not load. The link ends after 15 minutes: open the session again. Old files are deleted.';
    }
  };

  const config = await (await fetch(`${BASE}/v1/sessions/public-config`)).json();
  if (!config.firebase_api_key) throw new Error('Google sign-in is not configured on this server.');
  const [{ initializeApp }, mod] = await Promise.all([
    import(`${FIREBASE}/firebase-app.js`),
    import(`${FIREBASE}/firebase-auth.js`),
  ]);
  authMod = mod;
  auth = authMod.getAuth(initializeApp({
    apiKey: config.firebase_api_key,
    authDomain: config.firebase_auth_domain,
    projectId: config.firebase_project_id,
  }));
  $('signIn').onclick = () => guarded(async () => {
    try {
      await authMod.signInWithPopup(auth, new authMod.GoogleAuthProvider());
    } catch (err) {
      throw new Error(`Sign-in failed (${err.code || err.message}).`);
    }
  });
  authMod.onAuthStateChanged(auth, (user) => {
    $('signIn').hidden = !!user;
    $('who').textContent = user ? user.email : '';
    if (user) {
      route();
    } else {
      $('listView').hidden = $('detailView').hidden = true;
      $('message').textContent = 'Sign in with your lgitech.net account to see the sessions.';
    }
  });
  window.addEventListener('hashchange', () => { if (auth.currentUser) route(); });
}

guarded(start);
