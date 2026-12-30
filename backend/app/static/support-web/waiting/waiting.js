/**
 * Support page: callers who wait for a person, and the "on duty" switch (#2666).
 * API: backend/app/routers/support.py. The open page rings by itself. The service
 * worker (sw.js) shows an alert when the page is closed.
 * All values go into the page as text, never as HTML.
 */
const BASE = location.pathname.replace(/\/support-web\/.*$/, '');
const FIREBASE = 'https://www.gstatic.com/firebasejs/10.14.1';
const POLL_MS = 5000;
const RING_MS = 30000; // for each alert

const $ = (id) => document.getElementById(id);
let token = null; // gives the ID token of the signed-in supporter
let pushKey = null;
let onDuty = false;
let signedIn = false;
let visits = 0; // each sign-in and sign-out: the result of older work does not count
let signOutProblem = '';
let changes = 0; // of the duty, on this page: an older answer of the server does not count
let pushReady = false; // this browser gets alerts when the page is closed
let audio = null;
let timer = null;
let ringUntil = 0;
const alertsSeen = new Set();
window.testState = { rings: 0 };

async function api(path, body) {
  const resp = await fetch(`${BASE}${path}`, {
    method: body === undefined ? 'GET' : 'POST',
    headers: { Authorization: `Bearer ${await token()}`, 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: AbortSignal.timeout(10000),
  });
  if (resp.status === 401) throw new Error('Sign in again.');
  if (resp.status === 403) throw new Error('This account cannot see callers. Sign in with your lgitech.net account.');
  if (!resp.ok) throw new Error(`The server gave an error (HTTP ${resp.status}).`);
  return resp.json();
}

/** Shows the error of ``work``, but not after a sign-in or a sign-out in that time. */
async function guarded(work) {
  const visit = visits;
  let message = '';
  try {
    await work();
  } catch (err) {
    message = err.message;
  }
  if (visit === visits) $('message').textContent = message;
}

/* --- sound ------------------------------------------------------------ */

const soundOn = () => audio?.state === 'running';

/** A browser permits sound only after a click on the page, also after a reload. */
function unlockSound() {
  if (audio && audio.state !== 'running') audio.resume().catch(() => {});
}

function showSound() {
  const off = onDuty && !soundOn();
  if ($('sound').hidden === off) $('sound').hidden = !off;
}

function ring() {
  if (!soundOn()) return;
  window.testState.rings += 1;
  [880, 1175, 880, 1175].forEach((freq, i) => {
    const at = audio.currentTime + i * 0.25;
    const osc = audio.createOscillator();
    const gain = audio.createGain();
    osc.frequency.value = freq;
    gain.gain.setValueAtTime(0.0001, at);
    gain.gain.exponentialRampToValueAtTime(0.4, at + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.0001, at + 0.23);
    osc.connect(gain).connect(audio.destination);
    osc.start(at);
    osc.stop(at + 0.24);
  });
}

/* --- alerts when the page is closed ------------------------------------- */

const canPush = () => Boolean(pushKey) && 'serviceWorker' in navigator && 'PushManager' in window
  && 'Notification' in window;

function keyBytes(text) {
  const raw = atob(text.replace(/-/g, '+').replace(/_/g, '/'));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}

const sameKey = (a, b) => a && a.byteLength === b.length
  && new Uint8Array(a).every((v, i) => v === b[i]);

/** The address of this browser at its push service, or null. */
async function pushEndpoint() {
  if (!canPush() || Notification.permission !== 'granted') return null;
  await navigator.serviceWorker.register('sw.js');
  const registration = await navigator.serviceWorker.ready;
  const key = keyBytes(pushKey);
  let subscription = await registration.pushManager.getSubscription();
  if (subscription && !sameKey(subscription.options.applicationServerKey, key)) {
    await subscription.unsubscribe(); // the server has a new key
    subscription = null;
  }
  subscription ||= await registration.pushManager.subscribe({
    userVisibleOnly: true, applicationServerKey: key,
  });
  return subscription.endpoint;
}

/** ``on``: true, false, or null to keep the duty and only store this browser. */
async function setDuty(on) {
  changes += 1;
  let endpoint = null;
  let problem = '';
  if (on !== false) {
    try {
      endpoint = await pushEndpoint();
    } catch (err) {
      problem = ` (${err.message})`;
    }
  }
  const change = changes;
  const answer = await api('/v1/support/duty', { on_duty: on, push_endpoint: endpoint });
  if (change !== changes) return; // a newer change is on its way
  changes += 1;
  onDuty = answer.on_duty;
  pushReady = Boolean(endpoint);
  showDuty(problem);
}

function showDuty(problem = '') {
  $('duty').setAttribute('aria-checked', String(onDuty));
  $('duty').textContent = `On duty: ${onDuty ? 'on' : 'off'}`;
  $('test').hidden = !(onDuty && pushReady);
  let text = 'You get no alerts. Switch "On duty" on to get an alert when a caller needs a person.';
  if (onDuty && pushReady) {
    text = 'You get alerts in this browser, also when this page is closed.';
  } else if (onDuty) {
    text = 'Keep this page open: this browser gets no alert when the page is closed. ';
    if (!pushKey) text += 'The server does not send alerts to closed pages.';
    else if (!canPush()) text += 'It does not support such alerts.';
    else if (Notification.permission === 'granted') text += `The subscription failed${problem}.`;
    else text += 'Permit notifications for this site, then switch "On duty" off and on again.';
  }
  if ($('push').textContent !== text) $('push').textContent = text;
  showSound();
}

/* --- the list --------------------------------------------------------- */

function waitText(caller) {
  const minutes = Math.floor((Date.now() - Date.parse(caller.requested_at)) / 60000);
  if (minutes < 1) return 'asked less than a minute ago';
  return `asked ${minutes} minute${minutes === 1 ? '' : 's'} ago`;
}

function showCallers(callers) {
  const rows = callers.map((c) => {
    const row = document.createElement('li');
    const text = document.createElement('span');
    text.textContent = `${c.caller_name || 'A caller'}, ${waitText(c)}`;
    const join = document.createElement('a');
    join.className = 'join';
    join.href = `${BASE}/?session=${encodeURIComponent(c.session_id)}`;
    join.textContent = 'Join';
    join.setAttribute('aria-label', `Join the call of ${c.caller_name || 'a caller'}`);
    row.append(text, join);
    return row;
  });
  // Keep the rows if nothing changed: the focus of a screen reader stays.
  const html = rows.map((r) => r.outerHTML).join('');
  if ($('callers').dataset.rows !== html) {
    const focused = document.activeElement?.href;
    $('callers').dataset.rows = html;
    $('callers').replaceChildren(...rows);
    if (focused) rows.map((r) => r.querySelector('a')).find((a) => a.href === focused)?.focus();
  }
  const n = callers.length;
  const count = n ? `${n} caller${n === 1 ? ' waits' : 's wait'} for a person.` : 'Nobody waits.';
  if ($('count').textContent !== count) $('count').textContent = count;
  document.title = `${n ? `(${n}) ` : ''}Waiting callers — Remote Support`;
}

async function closeOldNotifications() {
  if (!('serviceWorker' in navigator)) return;
  const registration = await navigator.serviceWorker.getRegistration('./');
  for (const n of (await registration?.getNotifications({ tag: 'waiting' })) || []) n.close();
}

async function poll() {
  clearTimeout(timer);
  if (!signedIn) return;
  const visit = visits;
  await guarded(async () => {
    const before = changes;
    const page = await api(`/v1/support/waiting?rings=${soundOn()}`);
    if (before !== changes) return; // made before the last change of the duty
    pushKey = page.push_public_key;
    showSound();
    if (page.on_duty !== onDuty) {
      onDuty = page.on_duty; // the first answer, or a change on another device
      if (onDuty && !pushReady) await setDuty(null);
      else showDuty();
    }
    showCallers(page.waiting);
    for (const c of page.waiting) {
      const alert = `${c.session_id} ${c.alerts}`;
      if (!alertsSeen.has(alert)) ringUntil = Date.now() + RING_MS;
      alertsSeen.add(alert);
    }
    if (!page.waiting.length) {
      ringUntil = 0;
      await closeOldNotifications();
    }
    if (onDuty && Date.now() < ringUntil) ring();
  });
  if (visit !== visits) return;
  clearTimeout(timer);
  timer = setTimeout(poll, POLL_MS);
}

async function start() {
  audio = new AudioContext();
  audio.onstatechange = () => {
    showSound();
    if (onDuty) poll(); // tell the server that this page rings, or not
  };
  document.addEventListener('pointerdown', unlockSound);
  document.addEventListener('keydown', unlockSound);
  $('duty').onclick = () => guarded(async () => {
    unlockSound();
    // In the click: a browser shows the question only then.
    if (!onDuty && canPush() && Notification.permission === 'default') {
      await Notification.requestPermission();
    }
    await setDuty(!onDuty);
    poll();
  });
  $('test').onclick = () => guarded(async () => {
    const { sent } = await api('/v1/support/push-test', {});
    $('push').textContent = sent
      ? `The server sent the test alert to ${sent} browser${sent === 1 ? '' : 's'} of yours. It looks like a real alert.`
      : 'The test alert did not go out. Switch "On duty" off and on again.';
  });

  const config = await (await fetch(`${BASE}/v1/sessions/public-config`)).json();
  if (!config.firebase_api_key) throw new Error('Google sign-in is not configured on this server.');
  const [{ initializeApp }, authMod] = await Promise.all([
    import(`${FIREBASE}/firebase-app.js`),
    import(`${FIREBASE}/firebase-auth.js`),
  ]);
  const auth = authMod.getAuth(initializeApp({
    apiKey: config.firebase_api_key,
    authDomain: config.firebase_auth_domain,
    projectId: config.firebase_project_id,
  }));
  token = () => authMod.getIdToken(auth.currentUser);
  $('signIn').onclick = () => guarded(async () => {
    try {
      await authMod.signInWithPopup(auth, new authMod.GoogleAuthProvider());
    } catch (err) {
      throw new Error(`Sign-in failed (${err.code || err.message}).`);
    }
  });
  $('signOut').onclick = () => guarded(async () => {
    // Else this person still gets alerts, on a computer that others use.
    signOutProblem = '';
    await setDuty(false).catch(() => {
      signOutProblem = 'You are signed out. The server did not confirm the end of your duty, so your other browsers can still get alerts.';
    });
    try {
      const registration = await navigator.serviceWorker?.getRegistration('./');
      await (await registration?.pushManager?.getSubscription())?.unsubscribe();
    } catch { /* the sign-out is more important */ }
    await authMod.signOut(auth);
  });
  authMod.onAuthStateChanged(auth, (user) => {
    clearTimeout(timer);
    signedIn = !!user;
    visits += 1;
    changes += 1;
    $('signIn').hidden = !!user;
    $('signOut').hidden = !user;
    $('view').hidden = !user;
    $('who').textContent = user ? user.email : '';
    if (user) {
      $('message').textContent = signOutProblem = '';
      showDuty();
      poll();
    } else {
      onDuty = pushReady = false;
      alertsSeen.clear();
      showCallers([]);
      $('message').textContent = signOutProblem || 'Sign in with your lgitech.net account to see the callers.';
    }
  });
}

start().catch((err) => { $('message').textContent = err.message; });
