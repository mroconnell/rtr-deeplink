'use strict';

// Sign-up prompts for signed-out visitors (archive/static/welcome_bar.js):
// the meeting-page bar (arrival / reading), the place-page follow box and
// the large box on the 3rd page of a visit. Clerk is faked: these tests
// pin our own logic (when each prompt shows, which Clerk calls we make,
// what we save, which GA steps fire), not Clerk's. The fake's method
// names follow Clerk's documented custom email-code flow (signUp.create /
// prepareEmailAddressVerification / attemptEmailAddressVerification;
// signIn.create / prepareFirstFactor / attemptFirstFactor;
// Clerk.setActive), which the live bar used for real sign-ups on
// 2026-11-30 and 2026-12-04. Markup mirrors archive/templates/
// _signup_forms.html.

const { test, describe } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const path = require('path');
const { JSDOM } = require('jsdom');

const SRC = fs.readFileSync(path.join(__dirname, '..', 'archive', 'static', 'welcome_bar.js'), 'utf8');
const flush = () => new Promise((r) => setTimeout(r, 0));

const forms = (id, button) => `
  <form class="signup-email-form welcome-bar-form"><input type="email" id="${id}Email" class="signup-email">
    <button type="submit" class="signup-cta">${button}</button><button type="button" class="signup-dismiss">Not now</button></form>
  <form class="signup-code-form welcome-bar-form" hidden><input id="${id}Code" class="signup-code">
    <button type="submit">Confirm</button><button type="button" class="signup-dismiss">Cancel</button></form>
  <p class="signup-status"></p>`;

const BAR = `<section id="welcomeBar" hidden data-jurisdiction="Salisbury, NC" data-jurisdiction-display="Salisbury, NC">${forms('welcomeBar', 'Get Updates')}</section>`;
const FOLLOW = `<section id="followBox" hidden data-jurisdiction="Salisbury, NC" data-jurisdiction-display="Salisbury, NC">${forms('followBox', 'Get Updates')}</section>`;
const BOX = `<dialog id="signupBox"><button type="button" class="signup-close">x</button>${forms('signupBox', 'Create Free Account')}</dialog>`;

function makePage({
  url = 'https://example.test/m/x?t=5025', referrer = 'https://chatgpt.com/', page = 'meeting',
  signedIn = false, existingAccount = false, storage = {}, visits = { visitStart: 1000, pagesThisVisit: 1 },
} = {}) {
  const body = (page === 'meeting' ? BAR : FOLLOW) + BOX;
  const dom = new JSDOM(`<!DOCTYPE html><html><body>${body}</body></html>`, {
    url, referrer, runScripts: 'dangerously', pretendToBeVisual: true,
  });
  const { window } = dom;
  for (const [k, v] of Object.entries(storage)) window.localStorage.setItem(k, v);
  const events = [];
  const calls = [];
  const fetches = [];
  window.trackEvent = (name, params) => events.push({ name, ...params });
  window.fetch = async (u, opts) => { fetches.push({ u, body: JSON.parse(opts.body) }); return { ok: true }; };
  window.RTRClerk = { isSignedIn: () => signedIn };
  window.RTRVisits = visits;
  const signUp = {
    create: async (p) => {
      calls.push(['signUp.create', p.emailAddress]);
      if (existingAccount) {
        const err = new Error('exists');
        err.errors = [{ code: 'form_identifier_exists' }];
        throw err;
      }
      return signUp;
    },
    prepareEmailAddressVerification: async (p) => { calls.push(['signUp.prepare', p.strategy]); },
    attemptEmailAddressVerification: async (p) => { calls.push(['signUp.attempt', p.code]); return { status: 'complete', createdSessionId: 'sess_up' }; },
  };
  const signIn = {
    supportedFirstFactors: [{ strategy: 'email_code', emailAddressId: 'idn_1' }],
    create: async (p) => { calls.push(['signIn.create', p.identifier]); return signIn; },
    prepareFirstFactor: async (p) => { calls.push(['signIn.prepare', p.strategy, p.emailAddressId]); },
    attemptFirstFactor: async (p) => { calls.push(['signIn.attempt', p.code]); return { status: 'complete', createdSessionId: 'sess_in' }; },
  };
  window.Clerk = { client: { signUp, signIn }, setActive: async (p) => { calls.push(['setActive', p.session]); } };
  const s = window.document.createElement('script');
  s.textContent = SRC;
  window.document.head.appendChild(s);
  window.document.dispatchEvent(new window.CustomEvent('rtr-clerk-ready'));
  return { window, events, calls, fetches };
}

async function submitEmailThenCode(window, root) {
  root.querySelector('.signup-email').value = 'reader@example.com';
  root.querySelector('.signup-email-form').dispatchEvent(new window.Event('submit', { cancelable: true }));
  for (let i = 0; i < 4; i++) await flush();
  root.querySelector('.signup-code').value = '123456';
  root.querySelector('.signup-code-form').dispatchEvent(new window.Event('submit', { cancelable: true }));
  for (let i = 0; i < 6; i++) await flush();
}

const isOpen = (el) => el.hasAttribute('open');

describe('welcome_bar.js: meeting-page bar', () => {
  test('arrival from another site: shows at once, with or without t=', () => {
    for (const url of ['https://example.test/m/x?t=5025', 'https://example.test/m/x']) {
      const { window, events } = makePage({ url });
      assert.equal(window.document.getElementById('welcomeBar').hidden, false, url);
      assert.deepEqual(events, [{ name: 'welcome_bar', step: 'shown', variant: 'arrival', page_type: 'meeting' }]);
    }
  });

  test('visitor already on the site: waits, then shows on a scroll as "reading"', async () => {
    const { window, events } = makePage({ referrer: 'https://example.test/meetings' });
    const bar = window.document.getElementById('welcomeBar');
    assert.equal(bar.hidden, true);
    assert.equal(events.length, 0);
    window.dispatchEvent(new window.Event('scroll'));
    assert.equal(bar.hidden, false);
    assert.deepEqual(events.map((e) => [e.step, e.variant]), [['shown', 'reading']]);
    window.close(); // stops the 20-second timer
  });

  test('signed in: no bar, no follow box, no large box', () => {
    for (const page of ['meeting', 'place']) {
      const { window, events } = makePage({ page, signedIn: true, visits: { visitStart: 1, pagesThisVisit: 5 } });
      const d = window.document;
      if (page === 'meeting') assert.equal(d.getElementById('welcomeBar').hidden, true);
      else assert.equal(d.getElementById('followBox').hidden, true);
      assert.equal(isOpen(d.getElementById('signupBox')), false);
      assert.equal(events.length, 0);
    }
  });

  test('new email: sign-up code, session, then a saved search for the jurisdiction', async () => {
    const { window, events, calls, fetches } = makePage();
    await submitEmailThenCode(window, window.document.getElementById('welcomeBar'));
    assert.deepEqual(calls, [
      ['signUp.create', 'reader@example.com'],
      ['signUp.prepare', 'email_code'],
      ['signUp.attempt', '123456'],
      ['setActive', 'sess_up'],
    ]);
    assert.deepEqual(fetches.map((f) => [f.u, f.body.search_params.jurisdiction]), [['/api/account/save-search', 'Salisbury, NC']]);
    assert.deepEqual(events.map((e) => e.step), ['shown', 'email_submitted', 'code_sent', 'verified', 'saved']);
    assert.ok(events.every((e) => e.variant === 'arrival' && e.page_type === 'meeting'));
    assert.equal(window.localStorage.getItem('rtrWelcomeBarDone'), 'verified');
    // clerk_nav.js adds this to GA's sign_up event.
    assert.deepEqual({ ...window.rtrSignUpSource }, { variant: 'arrival', page_type: 'meeting' });
    assert.match(window.document.querySelector('#welcomeBar .signup-status').textContent, /all set/);
  });

  test('existing account: the same email gets a sign-in code instead', async () => {
    const { window, events, calls } = makePage({ existingAccount: true });
    await submitEmailThenCode(window, window.document.getElementById('welcomeBar'));
    assert.deepEqual(calls.slice(1, 3), [['signIn.create', 'reader@example.com'], ['signIn.prepare', 'email_code', 'idn_1']]);
    assert.equal(events.find((e) => e.step === 'verified').path, 'sign_in');
    assert.equal(window.rtrSignUpSource, undefined);
  });

  test('"Not now" hides it for good and records a dismiss', () => {
    const { window, events } = makePage();
    window.document.querySelector('#welcomeBar .signup-dismiss').click();
    assert.equal(window.document.getElementById('welcomeBar').hidden, true);
    assert.equal(window.localStorage.getItem('rtrWelcomeBarDone'), 'dismissed');
    assert.deepEqual(events.map((e) => e.step), ['shown', 'dismissed']);
    const again = makePage({ storage: { rtrWelcomeBarDone: 'dismissed' } });
    assert.equal(again.window.document.getElementById('welcomeBar').hidden, true);
  });
});

describe('welcome_bar.js: follow box on place pages', () => {
  test('shows at once and saves a search for the place', async () => {
    const { window, events, fetches } = makePage({ page: 'place', url: 'https://example.test/j/salisbury-nc', referrer: 'https://example.test/' });
    const box = window.document.getElementById('followBox');
    assert.equal(box.hidden, false);
    await submitEmailThenCode(window, box);
    assert.deepEqual(fetches.map((f) => f.body.search_params.jurisdiction), ['Salisbury, NC']);
    assert.ok(events.every((e) => e.variant === 'follow' && e.page_type === 'place'));
    assert.equal(window.localStorage.getItem('rtrFollowBoxDone'), 'verified');
  });
});

describe('welcome_bar.js: large box on the 3rd page of a visit', () => {
  test('opens on page 3 and keeps the bar hidden', () => {
    const { window, events } = makePage({ visits: { visitStart: 1000, pagesThisVisit: 3 } });
    assert.equal(isOpen(window.document.getElementById('signupBox')), true);
    assert.equal(window.document.getElementById('welcomeBar').hidden, true);
    assert.deepEqual(events.map((e) => [e.step, e.variant, e.page_type]), [['shown', 'signup_box', 'meeting']]);
  });

  test('not before page 3, and once a visit', () => {
    const early = makePage({ visits: { visitStart: 1000, pagesThisVisit: 2 } });
    assert.equal(isOpen(early.window.document.getElementById('signupBox')), false);
    const seen = JSON.stringify({ visit: 1000 });
    const same = makePage({ visits: { visitStart: 1000, pagesThisVisit: 4 }, storage: { rtrSignupBox: seen } });
    assert.equal(isOpen(same.window.document.getElementById('signupBox')), false);
    const next = makePage({ visits: { visitStart: 2000, pagesThisVisit: 3 }, storage: { rtrSignupBox: seen } });
    assert.equal(isOpen(next.window.document.getElementById('signupBox')), true);
  });

  test('"Not now" closes it and keeps it away for 7 days', () => {
    const { window, events } = makePage({ visits: { visitStart: 1000, pagesThisVisit: 3 } });
    const dialog = window.document.getElementById('signupBox');
    dialog.querySelector('.signup-dismiss').click();
    assert.equal(isOpen(dialog), false);
    assert.equal(events[events.length - 1].step, 'dismissed');
    const stored = window.localStorage.getItem('rtrSignupBox');
    const later = makePage({ visits: { visitStart: 5000, pagesThisVisit: 3 }, storage: { rtrSignupBox: stored } });
    assert.equal(isOpen(later.window.document.getElementById('signupBox')), false);
  });

  test('a sign-up in the box saves the page\'s place and retires the other prompts', async () => {
    const { window, fetches } = makePage({ visits: { visitStart: 1000, pagesThisVisit: 3 } });
    await submitEmailThenCode(window, window.document.getElementById('signupBox'));
    assert.deepEqual(fetches.map((f) => f.body.search_params.jurisdiction), ['Salisbury, NC']);
    assert.equal(window.localStorage.getItem('rtrWelcomeBarDone'), 'verified');
    assert.equal(window.localStorage.getItem('rtrFollowBoxDone'), 'verified');
  });
});

describe('welcome_bar.js: fixes from Ryan\'s first live look (2026-12-29)', () => {
  test('a browser that has been signed in before sees no prompt while signed out', () => {
    for (const page of ['meeting', 'place']) {
      const { window, events } = makePage({ page, storage: { rtrHadAccount: '1' }, visits: { visitStart: 1, pagesThisVisit: 5 } });
      const d = window.document;
      if (page === 'meeting') assert.equal(d.getElementById('welcomeBar').hidden, true);
      else assert.equal(d.getElementById('followBox').hidden, true);
      assert.equal(isOpen(d.getElementById('signupBox')), false);
      assert.equal(events.length, 0);
    }
  });

  test('the box shrinks to a corner card once the code is sent', async () => {
    const { window } = makePage({ visits: { visitStart: 2000, pagesThisVisit: 3 } });
    const box = window.document.getElementById('signupBox');
    let modal = 0;
    let plain = 0;
    box.showModal = () => { modal += 1; box.setAttribute('open', ''); };
    box.show = () => { plain += 1; box.setAttribute('open', ''); };
    box.close = () => box.removeAttribute('open');
    box.querySelector('.signup-email').value = 'reader@example.com';
    box.querySelector('.signup-email-form').dispatchEvent(new window.Event('submit', { cancelable: true }));
    for (let i = 0; i < 4; i++) await flush();
    assert.ok(box.classList.contains('signup-box-compact'));
    assert.equal(plain, 1, 'reopened without the modal backdrop');
    assert.equal(isOpen(box), true);
  });

  test('after a sign-up the x closes the box, and it is not counted as a dismiss', async () => {
    const { window, events } = makePage({ visits: { visitStart: 3000, pagesThisVisit: 3 } });
    const box = window.document.getElementById('signupBox');
    await submitEmailThenCode(window, box);
    assert.equal(window.localStorage.getItem('rtrHadAccount'), '1');
    box.querySelector('.signup-close').click();
    assert.equal(isOpen(box), false);
    assert.ok(!events.some((e) => e.step === 'dismissed'));
    window.close(); // stops the auto-close timer
  });

  test('before a sign-up the x works like "Not now"', () => {
    const { window, events } = makePage({ visits: { visitStart: 4000, pagesThisVisit: 3 } });
    const box = window.document.getElementById('signupBox');
    box.querySelector('.signup-close').click();
    assert.equal(isOpen(box), false);
    assert.deepEqual(events.map((e) => e.step), ['shown', 'dismissed']);
  });
});
