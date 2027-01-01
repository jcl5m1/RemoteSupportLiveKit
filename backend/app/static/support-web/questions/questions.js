/**
 * Support page: questions of callers with the answers of the AI (#2907).
 * API: backend/app/routers/questions.py.
 * All values go into the page as text, never as HTML.
 */
const BASE = location.pathname.replace(/\/support-web\/.*$/, '');
const FIREBASE = 'https://www.gstatic.com/firebasejs/10.14.1';
const RISK = {
  accepted: 'Responsibility accepted',
  not_accepted: 'Responsibility not accepted',
  no_record: 'Record missing',
};

const $ = (id) => document.getElementById(id);
let auth = null;
let authMod = null;
let show = 'review';
let nextCursor = null;
let newest = 0; // number of the newest request for the list

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function api(path) {
  const token = await authMod.getIdToken(auth.currentUser);
  const resp = await fetch(`${BASE}${path}`, { headers: { Authorization: `Bearer ${token}` } });
  if (resp.status === 401) throw new Error('Sign in again.');
  if (resp.status === 403) throw new Error('This account cannot see the questions. Sign in with your lgitech.net account.');
  if (resp.status === 503) throw new Error('There are too many calls to search. Set the dates, then search again.');
  if (!resp.ok) throw new Error(`The server gave an error (HTTP ${resp.status}).`);
  return resp;
}

async function guarded(work) {
  $('message').textContent = '';
  try {
    await work();
  } catch (err) {
    $('message').textContent = err.message;
  }
}

/** Midnight in the time zone of the reader, ``days`` after the chosen date. */
function midnight(value, days) {
  const [y, m, d] = value.split('-').map(Number);
  return new Date(y, m - 1, d + days).toISOString();
}

function filters() {
  const query = new URLSearchParams({ show });
  const search = $('search').value.trim();
  if (search) query.set('q', search);
  if ($('from').value) query.set('since', midnight($('from').value, 0));
  if ($('to').value) query.set('until', midnight($('to').value, 1));
  return query;
}

function said(who, text) {
  const line = el('p', undefined, 'said');
  line.append(el('b', `${who}: `), text);
  return line;
}

function entry(q) {
  const item = el('li');
  const top = el('div', undefined, 'top');
  top.append(el('span', new Date(q.asked_at).toLocaleString()));
  if (q.emergency) top.append(el('span', 'Emergency (declined)', 'tag emergency'));
  if (q.risk) top.append(el('span', RISK[q.risk] || q.risk, `tag ${q.risk}`));
  if (q.no_answer) top.append(el('span', 'No answer', 'tag'));
  if (q.supporter_spoke) top.append(el('span', 'A supporter spoke', 'tag'));
  const id = q.session_id.slice(0, 8);
  if (q.has_call_page) {
    const link = el('a', `Call ${id}: transcript`);
    link.href = `../failures/#${encodeURIComponent(q.session_id)}`;
    top.append(link);
  } else {
    top.append(el('span', `Call ${id}`));
  }
  item.append(top, said('Caller', q.question));
  if (q.answer !== null) item.append(said('AI', q.answer));
  for (const line of q.follow_up) item.append(said(line.role === 'caller' ? 'Caller' : 'AI', line.text));
  const r = q.responsibility;
  if (r) {
    item.append(el('p', `${RISK[q.risk]}, ${new Date(r.occurred_at).toLocaleString()}, text ${r.text_version}. Exact words: “${r.words}”`, 'record'));
  }
  return item;
}

const EMAIL = { pending: 'Email pending', sent: 'Email sent', failed: 'Email failed' };

function appointment(a) {
  const item = el('li');
  const top = el('div', undefined, 'top');
  top.append(el('span', new Date(a.occurred_at).toLocaleString()));
  top.append(el('span', EMAIL[a.email_state] || a.email_state, `tag ${a.email_state}`));
  top.append(el('span', `Call ${a.session_id.slice(0, 8)}`));
  item.append(
    top, said('Name', a.caller_name || 'unknown'), said('Preferred time', a.preferred_time),
    said('Contact', a.contact), said('Question', a.question || '–'),
  );
  if (a.email_error) {
    const next = {
      pending: 'The server tries again.',
      failed: a.email_error === 'result_unknown'
        ? 'The email possibly arrived: look in the support mailbox.'
        : 'No email arrived. Contact the caller from this list.',
    }[a.email_state] || '';
    item.append(el('p', `Tries: ${a.attempts}. Last error: ${a.email_error}. ${next}`, 'said muted'));
  }
  return item;
}

async function load(append = false) {
  const request = ++newest;
  const query = filters();
  const booked = show === 'appointments';
  if (append && nextCursor) query.set(booked ? 'before_id' : 'cursor', nextCursor);
  const page = await (await api(`/v1/admin/${booked ? 'appointments' : 'questions'}?${query}`)).json();
  if (request !== newest) return; // the filter changed since
  const items = booked ? page.appointments.map(appointment) : page.questions.map(entry);
  $('csv').hidden = $('riskNote').hidden = booked;
  $('emailOff').hidden = !booked || page.email_on;
  if (append) $('list').append(...items);
  else $('list').replaceChildren(...items);
  nextCursor = booked ? page.next_before_id : page.next_cursor;
  $('more').hidden = !nextCursor;
  $('empty').hidden = $('list').children.length > 0;
}

async function download() {
  const resp = await api(`/v1/admin/questions/export.csv?${filters()}`);
  const url = URL.createObjectURL(await resp.blob());
  const link = el('a');
  link.href = url;
  link.download = 'questions.csv';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
  if (resp.headers.get('X-Truncated') === 'true') {
    $('message').textContent = 'The file has only the newest 5000 questions. Set the dates to get the others.';
  }
}

function choose(button) {
  show = button.dataset.show;
  for (const b of $('show').children) b.setAttribute('aria-pressed', String(b === button));
}

async function start() {
  for (const button of $('show').children) {
    button.onclick = () => { choose(button); guarded(load); };
    // The link in the email about an appointment.
    if (button.dataset.show === new URLSearchParams(location.search).get('show')) choose(button);
  }
  $('form').onsubmit = (e) => { e.preventDefault(); guarded(load); };
  $('from').onchange = $('to').onchange = () => guarded(load);
  $('more').onclick = () => guarded(() => load(true));
  $('csv').onclick = () => guarded(download);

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
    $('view').hidden = !user;
    if (user) {
      guarded(load);
    } else {
      newest += 1; // an answer that comes now must not show
      $('list').replaceChildren();
      $('message').textContent = 'Sign in with your lgitech.net account to see the questions.';
    }
  });
}

guarded(start);
