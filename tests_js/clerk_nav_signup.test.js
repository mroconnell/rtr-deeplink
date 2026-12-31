'use strict';

// GA's sign_up event (shared_static/clerk_nav.js, trackNewSignUp). Clerk
// is faked: loading its script is replaced by setting window.Clerk, and
// addListener follows Clerk's documented behavior (the callback runs on
// every change of the signed-in user). Pins when our event fires.

const { test, describe } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const path = require('path');
const { JSDOM } = require('jsdom');

const SRC = fs.readFileSync(path.join(__dirname, '..', 'shared_static', 'clerk_nav.js'), 'utf8');
const flush = () => new Promise((r) => setTimeout(r, 0));

async function makePage({ user = null } = {}) {
  const dom = new JSDOM(
    '<!DOCTYPE html><html><head></head><body data-clerk-publishable-key="pk_test" data-clerk-fapi-url="clerk.example.test"></body></html>',
    { url: 'https://example.test/m/x', runScripts: 'outside-only' }
  );
  const { window } = dom;
  const events = [];
  const listeners = [];
  window.trackEvent = (name, params) => events.push({ name, ...params });
  const append = window.document.head.appendChild.bind(window.document.head);
  window.document.head.appendChild = (el) => {
    if (el.tagName !== 'SCRIPT') return append(el);
    window.Clerk = { user, load: async () => {}, addListener: (fn) => listeners.push(fn) };
    setTimeout(() => el.onload(), 0);
    return el;
  };
  window.eval(SRC);
  if (window.document.readyState !== 'loading') {
    window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
  }
  for (let i = 0; i < 6; i++) await flush();
  const change = (u) => { window.Clerk.user = u; listeners.forEach((fn) => fn({ user: u })); };
  return { window, change, signUps: () => events.filter((e) => e.name === 'sign_up') };
}

const newUser = () => ({ id: 'user_new', createdAt: new Date() });

describe('clerk_nav.js: GA sign_up event', () => {
  test('a sign-up on the page counts at once, with the prompt, and only once', async () => {
    const { window, change, signUps } = await makePage();
    assert.equal(signUps().length, 0);
    window.rtrSignUpSource = { variant: 'signup_box', page_type: 'meeting' };
    change(newUser());
    change(newUser()); // Clerk reports several changes per sign-in
    assert.deepEqual(signUps(), [
      { name: 'sign_up', method: 'clerk', variant: 'signup_box', page_type: 'meeting' },
    ]);
  });

  test('a sign-up seen on the next page load still counts, without a prompt', async () => {
    const { signUps } = await makePage({ user: newUser() });
    assert.deepEqual(signUps(), [{ name: 'sign_up', method: 'clerk' }]);
  });

  test('an older account signing in does not count', async () => {
    const { change, signUps } = await makePage();
    change({ id: 'user_old', createdAt: new Date(Date.now() - 24 * 60 * 60 * 1000) });
    assert.equal(signUps().length, 0);
  });
});
