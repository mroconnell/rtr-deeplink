/* Free sign-up prompts for signed-out visitors (2026-11-24, widened
 * 2026-12-29).
 *
 * Why: from Nov 25 to Dec 28 the shared-moment bar was shown to 482 GA
 * users and produced 2 new accounts; 3 entered an email. It only showed
 * on links with t= in them. Ryan asked to show it to more people, in
 * four ways (mockup https://claude.ai/artifact/1nrnTNpB8u98HfWxdstT3H):
 *
 *   variant   where                 when
 *   arrival   meeting page bar      visitor came from another site or
 *                                   typed the link (any meeting, t= or not)
 *   reading   meeting page bar      visitor came from inside the site:
 *                                   after 20 s or their first scroll
 *   follow    place page (/j/...)   at once, as a box above the meetings
 *   signup_box  any Archive page    the 3rd page of one visit: a large
 *                                   box over the page (once per visit)
 *
 * None of them ever shows to a signed-in visitor. The bar and the follow
 * box hide for good in this browser after "Not now" or a sign-up; the
 * large box comes back at most once a visit, never within 7 days of a
 * "Not now". When the large box shows, the bar does not.
 *
 * Each uses the same flow: email -> Clerk emails a 6-digit code -> the
 * code creates a free account (or signs in an existing one) -> where the
 * page has a jurisdiction, we save a search for it, so the existing
 * saved-search alert email (archive/search_alerts.py) tells them about
 * new meetings. No password. Anything this flow cannot finish in place
 * (a second factor, a device check) falls back to /sign-in or /sign-up.
 *
 * GA: one event, welcome_bar, with low-cardinality params:
 *   step       shown, email_submitted, code_sent, verified, saved,
 *              dismissed, error
 *   variant    arrival | reading | follow | signup_box
 *   page_type  meeting | place | other
 * plus `path` (sign_up | sign_in) on code_sent/verified and `stage` on
 * error. GA's own page_location says which page.
 */
(function () {
  const BAR_DONE_KEY = 'rtrWelcomeBarDone';
  const FOLLOW_DONE_KEY = 'rtrFollowBoxDone';
  const HAD_ACCOUNT_KEY = 'rtrHadAccount'; // set by clerk_nav.js when signed in
  const BOX_KEY = 'rtrSignupBox'; // {visit: <visit start ms>, dismissedAt: ms}
  const BOX_PAGE = 3;
  const BOX_QUIET_MS = 7 * 24 * 60 * 60 * 1000;
  const READING_DELAY_MS = 20 * 1000;
  const BOX_DONE_CLOSE_MS = 6 * 1000;

  function track(step, ctx, extra) {
    if (typeof window.trackEvent === 'function') {
      window.trackEvent('welcome_bar', Object.assign(
        { step: step, variant: ctx.variant, page_type: ctx.pageType },
        extra || {}
      ));
    }
  }

  function getItem(key) {
    try { return window.localStorage.getItem(key); } catch (e) { return null; }
  }
  function setItem(key, value) {
    try { window.localStorage.setItem(key, value); } catch (e) { /* storage blocked: harmless */ }
  }
  function readJSON(key) {
    try { return JSON.parse(getItem(key) || 'null'); } catch (e) { return null; }
  }

  function cameFromElsewhere() {
    if (!document.referrer) return true;
    try {
      return new URL(document.referrer).host !== window.location.host;
    } catch (e) {
      return true;
    }
  }

  function signedOut() {
    if (!window.Clerk || !window.Clerk.client) return false;
    // This browser has been signed in before: an account holder whose
    // session ended. Never pitch an account to them.
    if (getItem(HAD_ACCOUNT_KEY)) return false;
    if (window.RTRClerk && window.RTRClerk.isSignedIn && window.RTRClerk.isSignedIn()) return false;
    return true;
  }

  function pageType() {
    if (document.getElementById('welcomeBar')) return 'meeting';
    if (document.getElementById('followBox')) return 'place';
    return 'other';
  }

  function clerkErrorCode(err) {
    return (err && err.errors && err.errors[0] && err.errors[0].code) || '';
  }
  function clerkErrorMessage(err) {
    const first = err && err.errors && err.errors[0];
    return (first && (first.longMessage || first.message)) || '';
  }

  /* Wires one prompt's email form, code form and status line. `root`
   * holds elements with these classes: .signup-email-form,
   * .signup-email, .signup-code-form, .signup-code, .signup-status,
   * .signup-dismiss. `onDone(how)` runs after a sign-up or a dismiss. */
  function wire(root, ctx, opts) {
    const emailForm = root.querySelector('.signup-email-form');
    const codeForm = root.querySelector('.signup-code-form');
    const emailInput = root.querySelector('.signup-email');
    const codeInput = root.querySelector('.signup-code');
    const statusEl = root.querySelector('.signup-status');
    const jurisdiction = opts.jurisdiction || '';
    const display = opts.display || jurisdiction;
    let attempt = null;
    let finished = false;

    const setStatus = (text, isError) => {
      statusEl.textContent = text || '';
      statusEl.classList.toggle('error', !!isError);
    };
    const setBusy = (form, busy) => {
      form.querySelectorAll('button, input').forEach((el) => { el.disabled = busy; });
    };
    const fallback = (stage, page) => {
      track('error', ctx, { stage: stage });
      if (typeof window.rtrMarkSignInReturn === 'function') window.rtrMarkSignInReturn();
      setStatus('');
      const link = document.createElement('a');
      link.href = page;
      link.textContent = page === '/sign-up' ? 'finish on the sign-up page' : 'finish on the sign-in page';
      statusEl.append('Almost there: please ', link, '.');
    };

    async function startSignIn(email) {
      const signIn = await window.Clerk.client.signIn.create({ identifier: email });
      const factor = (signIn.supportedFirstFactors || []).find((f) => f.strategy === 'email_code');
      if (!factor) return null;
      await signIn.prepareFirstFactor({ strategy: 'email_code', emailAddressId: factor.emailAddressId });
      return { path: 'sign_in', resource: signIn };
    }
    async function startSignUp(email) {
      const signUp = await window.Clerk.client.signUp.create({ emailAddress: email });
      await signUp.prepareEmailAddressVerification({ strategy: 'email_code' });
      return { path: 'sign_up', resource: signUp };
    }
    async function saveAlert() {
      const res = await fetch('/api/account/save-search', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ search_params: { jurisdiction: jurisdiction } }),
      });
      return res.ok;
    }

    emailForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const email = emailInput.value.trim();
      if (!email || !emailInput.checkValidity()) {
        setStatus('Please enter a valid email address.', true);
        return;
      }
      track('email_submitted', ctx);
      setBusy(emailForm, true);
      setStatus('Sending your code…');
      try {
        try {
          attempt = await startSignUp(email);
        } catch (err) {
          // Already has an account: send a sign-in code instead.
          if (clerkErrorCode(err) === 'form_identifier_exists') {
            attempt = await startSignIn(email);
          } else {
            throw err;
          }
        }
        if (!attempt) {
          fallback('no_email_code', '/sign-in');
          return;
        }
        track('code_sent', ctx, { path: attempt.path });
        emailForm.hidden = true;
        codeForm.hidden = false;
        if (opts.onCodeSent) opts.onCodeSent();
        setStatus(`We sent a code to ${email}. It can take a minute to arrive.`);
        codeInput.focus();
      } catch (err) {
        track('error', ctx, { stage: 'send_code' });
        setStatus(clerkErrorMessage(err) || 'Something went wrong. Please try again.', true);
      } finally {
        setBusy(emailForm, false);
      }
    });

    codeForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const code = codeInput.value.replace(/\D/g, '');
      if (code.length !== 6 || !attempt) {
        setStatus('Please enter the 6-digit code from the email.', true);
        return;
      }
      setBusy(codeForm, true);
      setStatus('Checking…');
      try {
        const result = attempt.path === 'sign_up'
          ? await attempt.resource.attemptEmailAddressVerification({ code: code })
          : await attempt.resource.attemptFirstFactor({ strategy: 'email_code', code: code });
        if (result.status !== 'complete' || !result.createdSessionId) {
          fallback('not_complete', attempt.path === 'sign_up' ? '/sign-up' : '/sign-in');
          return;
        }
        if (attempt.path === 'sign_up') {
          // clerk_nav.js sends GA's sign_up event as soon as Clerk reports
          // the new account, and adds these so it says which prompt.
          window.rtrSignUpSource = { variant: ctx.variant, page_type: ctx.pageType };
        }
        await window.Clerk.setActive({ session: result.createdSessionId });
        track('verified', ctx, { path: attempt.path });
        setItem(HAD_ACCOUNT_KEY, '1');
        finished = true;
        opts.onDone('verified');
        codeForm.hidden = true;
        if (!jurisdiction) {
          setStatus("You're all set. Your free account is ready.");
        } else if (await saveAlert()) {
          track('saved', ctx);
          setStatus(`You're all set. We'll email you when ${display} posts a new meeting.`);
        } else {
          track('error', ctx, { stage: 'save' });
          setStatus('You are signed in, but the alert did not save. Use "Save this search" on the meetings page to try again.', true);
        }
        if (opts.onFinished) opts.onFinished();
      } catch (err) {
        track('error', ctx, { stage: 'verify' });
        setStatus(clerkErrorMessage(err) || 'That code did not work. Please check it and try again.', true);
      } finally {
        setBusy(codeForm, false);
      }
    });

    const dismiss = () => {
      track('dismissed', ctx);
      opts.onDone('dismissed');
      opts.hide();
    };
    root.querySelectorAll('.signup-dismiss').forEach((btn) => {
      btn.addEventListener('click', dismiss);
    });
    // The x in the corner: "Not now" before a sign-up, plain close after.
    root.querySelectorAll('.signup-close').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (finished) opts.hide();
        else dismiss();
      });
    });
  }

  // ---- The bar on meeting pages (variants arrival and reading) ----

  function padBodyFor(bar) {
    const pad = () => {
      document.body.style.paddingBottom = bar.hidden ? '' : (bar.offsetHeight + 24) + 'px';
    };
    pad();
    window.addEventListener('resize', pad);
    return pad;
  }

  function setupBar(bar) {
    if (!bar || getItem(BAR_DONE_KEY)) return;
    const variant = cameFromElsewhere() ? 'arrival' : 'reading';
    const ctx = { variant: variant, pageType: 'meeting' };
    let pad = () => {};
    wire(bar, ctx, {
      jurisdiction: bar.dataset.jurisdiction,
      display: bar.dataset.jurisdictionDisplay,
      onDone: (how) => setItem(BAR_DONE_KEY, how),
      hide: () => { bar.hidden = true; pad(); },
    });
    let shown = false;
    const show = () => {
      if (shown || boxIsOpen()) return;
      shown = true;
      window.removeEventListener('scroll', onScroll);
      bar.hidden = false;
      pad = padBodyFor(bar);
      track('shown', ctx);
    };
    const onScroll = () => show();
    if (variant === 'arrival') {
      show();
    } else {
      // Inside the site: wait until they have read a while. A deep-link
      // scroll on load fires before this listener exists.
      window.setTimeout(show, READING_DELAY_MS);
      window.addEventListener('scroll', onScroll, { passive: true });
    }
  }

  // ---- The follow box on place pages ----

  function setupFollow(box) {
    if (!box || getItem(FOLLOW_DONE_KEY)) return;
    const ctx = { variant: 'follow', pageType: 'place' };
    wire(box, ctx, {
      jurisdiction: box.dataset.jurisdiction,
      display: box.dataset.jurisdictionDisplay,
      onDone: (how) => setItem(FOLLOW_DONE_KEY, how),
      hide: () => { box.hidden = true; },
    });
    box.hidden = false;
    track('shown', ctx);
  }

  // ---- The large box on the 3rd page of a visit ----

  let boxOpen = false;
  function boxIsOpen() { return boxOpen; }

  function boxDue(now) {
    const visits = window.RTRVisits;
    if (!visits || !visits.visitStart || (visits.pagesThisVisit || 0) < BOX_PAGE) return false;
    const state = readJSON(BOX_KEY) || {};
    if (state.visit === visits.visitStart) return false; // once a visit
    if (state.dismissedAt && now - state.dismissedAt < BOX_QUIET_MS) return false;
    if (state.done === 'verified') return false;
    return true;
  }

  function setupBox(dialog, now) {
    if (!dialog || !boxDue(now)) return;
    const ctx = { variant: 'signup_box', pageType: pageType() };
    const source = document.getElementById('welcomeBar') || document.getElementById('followBox');
    const close = () => {
      boxOpen = false;
      if (typeof dialog.close === 'function' && dialog.open) dialog.close();
      dialog.removeAttribute('open');
    };
    wire(dialog, ctx, {
      jurisdiction: source ? source.dataset.jurisdiction : '',
      display: source ? source.dataset.jurisdictionDisplay : '',
      onDone: (how) => {
        const state = readJSON(BOX_KEY) || {};
        if (how === 'dismissed') state.dismissedAt = Date.now();
        else state.done = how;
        setItem(BOX_KEY, JSON.stringify(state));
        // A sign-up here also retires the bar and the follow box.
        if (how === 'verified') {
          setItem(BAR_DONE_KEY, 'verified');
          setItem(FOLLOW_DONE_KEY, 'verified');
        }
      },
      hide: close,
      // Once the code is on its way, shrink to a small card in the corner
      // and give the page back: no dimming, the page scrolls and clicks.
      onCodeSent: () => {
        if (typeof dialog.close === 'function' && dialog.open) dialog.close();
        dialog.classList.add('signup-box-compact');
        if (typeof dialog.show === 'function') dialog.show();
        else dialog.setAttribute('open', '');
      },
      // Signed up: close by itself after a few seconds.
      onFinished: () => { window.setTimeout(close, BOX_DONE_CLOSE_MS); },
    });
    // Esc counts as "Not now".
    dialog.addEventListener('cancel', (e) => {
      e.preventDefault();
      dialog.querySelector('.signup-dismiss').click();
    });
    const state = readJSON(BOX_KEY) || {};
    state.visit = window.RTRVisits.visitStart;
    setItem(BOX_KEY, JSON.stringify(state));
    boxOpen = true;
    if (typeof dialog.showModal === 'function') dialog.showModal();
    else dialog.setAttribute('open', '');
    // Start in the email field, not on the x in the corner.
    const email = dialog.querySelector('.signup-email');
    if (email) email.focus();
    track('shown', ctx);
  }

  function init() {
    if (!signedOut()) return;
    const bar = document.getElementById('welcomeBar');
    // The large box first: when it shows, the bar waits behind it and
    // never appears on this page.
    setupBox(document.getElementById('signupBox'), Date.now());
    if (boxOpen) return;
    setupBar(bar);
    setupFollow(document.getElementById('followBox'));
  }

  document.addEventListener('rtr-clerk-ready', init);

  window.RTRWelcomeBar = { init: init, boxDue: boxDue };
})();
