/**
 * Utah Avy Weather Report: reliable scheduler + "Refresh now" button for the GitHub workflow.
 *
 * GitHub's own schedule runs hours late, so this Google Apps Script starts the workflow
 * instead (a manual "workflow_dispatch" run, which GitHub starts within about a minute).
 *
 *   tick()   runs every 10 minutes (time trigger). After each report slot in SLOTS (5:30 AM,
 *            7:30 AM and 7:30 PM Mountain; 5:30 PM is a follow-on-only slot, see below)
 *            it starts a run if that slot's reports aren't
 *            published yet, and retries once if the run had a failed section. Each slot
 *            says whether its run emails the reports.
 *   hourlyTick()  runs every 5 minutes. Once an hour, from HOURLY_MINUTE past, it starts the
 *            PCMV - Hourly report (hourly-report.yml; website only, never emailed).
 *   doGet()  the web app behind the report page's "Refresh now" button. It starts a run
 *            only if the published reports are more than REFRESH_AFTER_HOURS old, so the
 *            button can't be used to spam runs. ?action=dl&f=pc counts a report download
 *            (one counter per report per day; nothing about the visitor is kept); run
 *            downloadStats() from the editor to see the counts.
 *   doPost() the contact form (contact.html): emails Name, Email, Subject and Comments to
 *            Script property CONTACT_TO (default: this script's own Google account), with
 *            the subject "Utah Weather Report Response - <subject>". At most CONTACT_PER_HOUR a hour.
 *
 * Optional follow-on workflow: set Script properties FOLLOW_REPO ("owner/name") and
 * FOLLOW_WORKFLOW (e.g. "loading.yml"), and tick() also starts that workflow once in each
 * slot marked follow: true, right after the slot's reports are published (or
 * FOLLOW_GIVE_UP_HOURS after the slot if they never are). A slot with report: false only
 * starts the follow-on workflow, at the slot time, and leaves the weather reports alone. The token needs Actions read/write on that repo too. The
 * names live in Script properties, not here, so they stay out of this public file.
 *
 * Setup (once): see "Reliable schedule and Refresh button" in the repository README.
 * The GitHub token is kept in Project Settings > Script properties as GITHUB_TOKEN,
 * never in this file.
 */

const REPO = 'jmstrnthl/AvyWeatherReport';
const WORKFLOW = 'daily-report.yml';
const HOURLY_WORKFLOW = 'hourly-report.yml';
const HOURLY_MINUTE = 15;            // start the hourly report this many minutes past the hour
const BRANCH = 'main';
const STATUS_URL = 'https://jmstrnthl.github.io/AvyWeatherReport/status.json';
const TZ = 'America/Denver';
// Report times, Mountain time. email: email the weather reports; follow: also start the
// follow-on workflow (see above) once this slot's reports are published; report: false =
// no weather report at this slot, only the follow-on workflow (started right away).
const SLOTS = [
  { h: 5,  m: 30, email: false, follow: true  },
  { h: 7,  m: 30, email: true,  follow: false },
  { h: 17, m: 30, email: false, follow: true,  report: false },
  { h: 19, m: 30, email: true,  follow: false },
];
const RETRY_AFTER_MIN = 60;          // start the slot's run again if nothing new after this
                                     // (a run with a failed section is retried once, 20 min later)
const MAX_TRIES_PER_SLOT = 3;        // ...at most this many times per slot
const REFRESH_AFTER_HOURS = 7;       // the button only works when reports are older than this
const BUTTON_COOLDOWN_MIN = 30;      // and at most once per this many minutes
const BUTTON_SENDS_EMAIL = false;    // button runs update the website; set true to email too
const CONTACT_PER_HOUR = 10;         // contact form emails allowed per hour (spam guard)
const DOWNLOAD_KEEP_DAYS = 400;      // daily download counts kept this long
const FOLLOW_GIVE_UP_HOURS = 1;      // start the follow-on run anyway this long after the slot


// ------------------------------------------------------------------ scheduler
function tick() {
  const now = new Date();
  const { time: slot, cfg } = latestSlot_(now);
  const props = PropertiesService.getScriptProperties();
  const key = 'slot ' + slot.toISOString();
  const state = JSON.parse(props.getProperty(key) || '{"tries":0,"retried":false,"last":0}');

  const st = readStatus_();
  const generated = st ? new Date(st.generated) : null;
  const fresh = generated && generated >= slot;

  if (cfg.report === false) {                             // follow-on only: no weather report
    if (cfg.follow) followOn_(props, slot, true, now);
    return;
  }
  if (cfg.follow) followOn_(props, slot, fresh, now);
  if (fresh && st.complete) return;                       // this slot is done
  if (runActive_()) return;                               // a run is going; wait for it

  if (!fresh) {
    const sinceLast = (now - state.last) / 60000;
    if (state.tries >= MAX_TRIES_PER_SLOT || (state.tries > 0 && sinceLast < RETRY_AFTER_MIN)) return;
    dispatch_({ subject_suffix: state.tries ? '(updated)' : '', email: String(cfg.email) });
    state.tries += 1; state.last = now.getTime();
  } else if (!state.retried && (now - generated) / 60000 >= 20) {  // published, but a section failed
    dispatch_({ subject_suffix: '(updated)', email: String(cfg.email) });
    state.retried = true; state.last = now.getTime();
  } else {
    return;
  }
  props.setProperty(key, JSON.stringify(state));
  cleanup_(props, slot);
}

// The PCMV - Hourly report: one run per clock hour, started 15-20 minutes past.
function hourlyTick() {
  const now = new Date();
  if (now.getUTCMinutes() < HOURLY_MINUTE) return;
  const props = PropertiesService.getScriptProperties();
  const hour = now.toISOString().slice(0, 13);            // e.g. 2026-12-27T02 (UTC)
  if (props.getProperty('hourly last') === hour) return;  // already started this hour
  dispatch_({}, null, HOURLY_WORKFLOW);                   // throws if refused; tried again in 5 min
  props.setProperty('hourly last', hour);
}

// The optional follow-on workflow (Script properties FOLLOW_REPO, FOLLOW_WORKFLOW): once
// per slot, after the slot's reports are published, so it uses the newest data.
function followOn_(props, slot, fresh, now) {
  const repo = props.getProperty('FOLLOW_REPO');
  const workflow = props.getProperty('FOLLOW_WORKFLOW');
  if (!repo || !workflow) return;
  const key = 'follow ' + slot.toISOString();
  if (props.getProperty(key)) return;                     // already started for this slot
  const late = (now - slot) / 3600000 >= FOLLOW_GIVE_UP_HOURS;
  if (!fresh && !late) return;                            // wait for the reports
  if (runActive_(repo, workflow)) return;
  dispatch_({ email: 'true' }, repo, workflow);
  props.setProperty(key, String(now.getTime()));
}

// Most recent report time at or before `now` (Mountain time, DST-aware), with its settings.
function latestSlot_(now) {
  let best = null;
  for (let d = 0; d <= 1; d++) {
    const day = new Date(now.getTime() - d * 86400000);
    const ymd = Utilities.formatDate(day, TZ, 'yyyy-MM-dd');
    for (const cfg of SLOTS) {
      const t = mountainTime_(ymd, cfg.h, cfg.m);
      if (t <= now && (!best || t > best.time)) best = { time: t, cfg: cfg };
    }
  }
  return best;
}

function mountainTime_(ymd, h, m) {
  const guess = new Date(ymd + 'T' + pad_(h) + ':' + pad_(m) + ':00Z');
  const off = Utilities.formatDate(guess, TZ, 'XXX');      // e.g. -07:00
  return new Date(ymd + 'T' + pad_(h) + ':' + pad_(m) + ':00' + off);
}

function pad_(n) { return (n < 10 ? '0' : '') + n; }

function cleanup_(props, keep) {   // forget slots older than two days
  const cutoff = keep.getTime() - 2 * 86400000;
  for (const k of props.getKeys()) {
    const at = k.indexOf('slot ') === 0 ? k.slice(5) : k.indexOf('follow ') === 0 ? k.slice(7) : null;
    if (at && new Date(at).getTime() < cutoff) props.deleteProperty(k);
  }
}


// ------------------------------------------------------------------ refresh button
function doGet(e) {
  const action = (e && e.parameter && e.parameter.action) || 'status';
  if (action === 'dl') return countDownload_(String(e.parameter.f || ''));
  const st = readStatus_();
  const ageH = st ? (Date.now() - new Date(st.generated).getTime()) / 3600000 : null;
  const out = { age_hours: ageH === null ? null : Math.round(ageH * 10) / 10,
                refresh_after_hours: REFRESH_AFTER_HOURS };

  if (action === 'refresh') {
    const props = PropertiesService.getScriptProperties();
    const lastPress = Number(props.getProperty('button last') || 0);
    if (ageH !== null && ageH < REFRESH_AFTER_HOURS) {
      out.started = false; out.message = 'Reports are up to date.';
    } else if (runActive_()) {
      out.started = false; out.message = 'A refresh is already running. Check back in about 10 minutes.';
    } else if ((Date.now() - lastPress) / 60000 < BUTTON_COOLDOWN_MIN) {
      out.started = false; out.message = 'A refresh was just started. Check back in about 10 minutes.';
    } else {
      dispatch_({ subject_suffix: '(updated)', email: BUTTON_SENDS_EMAIL ? 'true' : 'false' });
      props.setProperty('button last', String(Date.now()));
      out.started = true; out.message = 'Refresh started. New reports in about 10 minutes.';
    }
  }
  return ContentService.createTextOutput(JSON.stringify(out))
      .setMimeType(ContentService.MimeType.JSON);
}


// ------------------------------------------------------------------ download counts
function countDownload_(f) {
  const ok = ['alta', 'pc', 'bcc', 'hourly', 'other'];
  if (ok.indexOf(f) >= 0) {
    const lock = LockService.getScriptLock();
    if (lock.tryLock(5000)) {
      try {
        const props = PropertiesService.getScriptProperties();
        const key = 'dl ' + Utilities.formatDate(new Date(), TZ, 'yyyy-MM-dd');
        const c = JSON.parse(props.getProperty(key) || '{}');
        c[f] = (c[f] || 0) + 1;
        props.setProperty(key, JSON.stringify(c));
      } finally {
        lock.releaseLock();
      }
    }
  }
  return ContentService.createTextOutput('{}').setMimeType(ContentService.MimeType.JSON);
}

/** Run from the editor: logs report downloads per day (newest first) and totals. */
function downloadStats() {
  const props = PropertiesService.getScriptProperties();
  const cutoff = Utilities.formatDate(new Date(Date.now() - DOWNLOAD_KEEP_DAYS * 86400000), TZ, 'yyyy-MM-dd');
  const days = props.getKeys().filter(k => k.indexOf('dl ') === 0).sort().reverse();
  const total = {};
  const lines = [];
  for (const k of days) {
    if (k.slice(3) < cutoff) { props.deleteProperty(k); continue; }
    const c = JSON.parse(props.getProperty(k));
    let sum = 0;
    for (const f in c) { total[f] = (total[f] || 0) + c[f]; sum += c[f]; }
    lines.push(k.slice(3) + '  total ' + sum + '  ' + JSON.stringify(c));
  }
  console.log(lines.length ? lines.join('\n') : 'No downloads counted yet');
  console.log('All days: ' + JSON.stringify(total));
}


// ------------------------------------------------------------------ contact form
function doPost(e) {
  const reply = (ok, message) => ContentService.createTextOutput(JSON.stringify({ ok: ok, message: message }))
      .setMimeType(ContentService.MimeType.JSON);
  let d;
  try { d = JSON.parse(e.postData.contents); } catch (err) { return reply(false, 'Bad request.'); }
  const clip = (v, n) => String(v || '').trim().slice(0, n);
  const name = clip(d.name, 100), email = clip(d.email, 200), subject = clip(d.subject, 150).replace(/[\r\n]+/g, ' ');
  const comments = clip(d.comments, 5000);
  if (clip(d.website, 100)) return reply(true, 'Sent. Thanks!');            // honeypot: a bot filled it
  if (!name || !email || !subject || !comments) return reply(false, 'Please fill in all four boxes.');
  if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) return reply(false, 'Please check the email address.');

  const props = PropertiesService.getScriptProperties();
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(10000)) return reply(false, 'Busy. Try again in a minute.');
  try {
    const hourAgo = Date.now() - 3600000;
    const sent = JSON.parse(props.getProperty('contact sent') || '[]').filter(t => t > hourAgo);
    if (sent.length >= CONTACT_PER_HOUR) return reply(false, 'Too many messages right now. Try again later.');
    const to = props.getProperty('CONTACT_TO') || Session.getEffectiveUser().getEmail();
    MailApp.sendEmail({
      to: to,
      replyTo: email,
      subject: 'Utah Weather Report Response - ' + subject,
      body: 'From: ' + name + '\nEmail: ' + email + '\nSent: '
            + Utilities.formatDate(new Date(), TZ, 'yyyy-MM-dd HH:mm z')
            + '\n\n' + comments + '\n\n(Sent from the Utah Avy Weather Reports contact form.)',
    });
    sent.push(Date.now());
    props.setProperty('contact sent', JSON.stringify(sent));
  } finally {
    lock.releaseLock();
  }
  return reply(true, 'Sent. Thanks! Jonah will get back to you by email.');
}


// ------------------------------------------------------------------ GitHub + status helpers
function readStatus_() {
  try {
    const r = UrlFetchApp.fetch(STATUS_URL + '?t=' + Date.now(), { muteHttpExceptions: true });
    return r.getResponseCode() === 200 ? JSON.parse(r.getContentText()) : null;
  } catch (err) {
    return null;
  }
}

function github_(path, method, body, repo) {
  const token = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
  if (!token) throw new Error('Set GITHUB_TOKEN in Project Settings > Script properties');
  const opts = {
    method: method || 'get',
    headers: { Authorization: 'Bearer ' + token, Accept: 'application/vnd.github+json',
               'X-GitHub-Api-Version': '2022-11-28' },
    muteHttpExceptions: true,
  };
  if (body) { opts.contentType = 'application/json'; opts.payload = JSON.stringify(body); }
  return UrlFetchApp.fetch('https://api.github.com/repos/' + (repo || REPO) + path, opts);
}

function runActive_(repo, workflow) {
  for (const status of ['queued', 'in_progress']) {
    const r = github_('/actions/workflows/' + (workflow || WORKFLOW) + '/runs?per_page=1&status='
                      + status, 'get', null, repo);
    if (r.getResponseCode() === 200 && JSON.parse(r.getContentText()).total_count > 0) return true;
  }
  return false;
}

function dispatch_(inputs, repo, workflow) {
  const r = github_('/actions/workflows/' + (workflow || WORKFLOW) + '/dispatches', 'post',
                    { ref: BRANCH, inputs: inputs }, repo);
  if (r.getResponseCode() !== 204) {
    throw new Error('GitHub refused the run (' + r.getResponseCode() + '): ' + r.getContentText());
  }
  console.log('Started a run' + (repo ? ' of the follow-on workflow' : '') + ': '
              + JSON.stringify(inputs));
}


// ------------------------------------------------------------------ setup helpers
/** Run once from the editor: adds the triggers for tick() and hourlyTick(). */
function installTrigger() {
  for (const t of ScriptApp.getProjectTriggers()) {
    if (['tick', 'hourlyTick'].indexOf(t.getHandlerFunction()) >= 0) ScriptApp.deleteTrigger(t);
  }
  ScriptApp.newTrigger('tick').timeBased().everyMinutes(10).create();
  ScriptApp.newTrigger('hourlyTick').timeBased().everyMinutes(5).create();
  console.log('tick() will run every 10 minutes, hourlyTick() every 5');
}

/** Run from the editor to check the token and settings without starting anything. */
function checkSetup() {
  const st = readStatus_();
  console.log('status.json: ' + (st ? 'generated ' + st.generated + ', complete ' + st.complete : 'not readable'));
  const r = github_('/actions/workflows/' + WORKFLOW);
  console.log('GitHub workflow lookup: HTTP ' + r.getResponseCode()
              + (r.getResponseCode() === 200 ? ' (token works)' : ' ' + r.getContentText()));
  console.log('Run in progress: ' + runActive_());
  const hr = github_('/actions/workflows/' + HOURLY_WORKFLOW);
  console.log('Hourly workflow lookup: HTTP ' + hr.getResponseCode());
  console.log('Hourly trigger installed: ' + ScriptApp.getProjectTriggers()
              .some(t => t.getHandlerFunction() === 'hourlyTick'));
  const ls = latestSlot_(new Date());
  console.log('Latest report slot: ' + ls.time + ' (email ' + ls.cfg.email
              + ', follow-on ' + ls.cfg.follow + ')');
  const props = PropertiesService.getScriptProperties();
  const repo = props.getProperty('FOLLOW_REPO'), wf = props.getProperty('FOLLOW_WORKFLOW');
  if (repo && wf) {
    const f = github_('/actions/workflows/' + wf, 'get', null, repo);
    console.log('Follow-on workflow lookup: HTTP ' + f.getResponseCode()
                + (f.getResponseCode() === 200 ? ' (token works)' : ' ' + f.getContentText()));
  } else {
    console.log('No follow-on workflow set (FOLLOW_REPO / FOLLOW_WORKFLOW)');
  }
  console.log('Contact form emails go to: ' + (props.getProperty('CONTACT_TO')
              || Session.getEffectiveUser().getEmail() + ' (this account; set CONTACT_TO to change)'));
  console.log('Contact form emails left today (Google quota): ' + MailApp.getRemainingDailyQuota());
}
