// hls.js setup, click-to-seek, and everything else specific to the
// resolver's ephemeral page -- t/line/version deep-link mechanics
// (getQueryParams, updateUrlParams, findActiveSegment, highlightSegment,
// applyDeepLink, segments, autoScrollEnabled, etc.) now live in
// /shared-static/deep_link.js, loaded before this file (see meeting.html),
// shared with the Archive's meeting_page.js.

const sourceUrl = document.body.dataset.sourceUrl;
// Set only when this page was reached by picking a candidate off a
// calendar-page pick-list (renderCalendarPage() below) -- see
// meeting.html's own body_attrs block and ResolveRequest's comment in
// app/main.py for the rest of this chain. Empty string (never populated)
// on every other path, not just undefined -- guard with `|| undefined` so
// an empty hint doesn't ride along in the resolve POST as a real value.
const jurisdictionHint = document.body.dataset.jurisdictionHint || undefined;
const titleHint = document.body.dataset.titleHint || undefined;
const dateHint = document.body.dataset.dateHint || undefined;
// Every caption track that was actually fetched (the chosen one plus any
// alternates -- see ResolvedMeeting.alternate_transcripts), so the language
// picker can switch `segments` client-side with no second /api/resolve call.
let transcriptTracks = [];

// Every other platform hands us a direct m3u8/mp4 URL playable in a plain
// <video>. YouTube doesn't -- playback needs an embedded iframe + the
// YouTube IFrame Player API instead, a structurally different control
// surface (seekTo() instead of currentTime=, no native timeupdate event,
// async player creation). Rather than branching every call site on video
// format, initVideo() wraps whichever one is active behind this same
// {currentTime get/set, play, pause, addEventListener} shape, set once
// the player exists -- so transcript click-to-seek, "Copy link to
// current time", "Go to time", and applyDeepLink() all work unchanged
// against `activeVideoAdapter` regardless of which platform this is.
let activeVideoAdapter = null;

// Guards the video_play GA event (WO-9) against the native adapter's own
// muted play-then-pause warm-up trick (see initNativeVideo below) --
// that trick calls video.play() directly on the same underlying element
// wireSharedControls listens on, so without this flag every page load
// would silently count as "someone played the video" whether or not a
// real visitor ever pressed play. Only the native adapter needs this;
// the YouTube adapter has no equivalent warm-up.
let suppressWarmupPlayTracking = false;

// Drops a leading "City of "/"City " for display -- user request
// 2026-08-12: almost everything archived is a city, so labeling every
// row that way ("City of Napa, CA") reads as redundant. Reserves the
// explicit label for the real exceptions ("County of X"/"X County",
// state-legislature-style body names), left unchanged. JS mirror of
// archive/utils/jurisdiction_format.py's format_jurisdiction_display() --
// this is the resolver's own client-rendered page, which has no server-
// side Jinja pass to apply that Python version through.
function formatJurisdictionDisplay(jurisdiction) {
  if (!jurisdiction) return jurisdiction;
  // Real consolidated city-counties (San Francisco, Denver) must never
  // hit the plain "City " strip below -- see jurisdiction_format.py's
  // Python twin for the live bug this guards against.
  if (jurisdiction.toLowerCase().startsWith('city and county of ')) {
    return jurisdiction;
  }
  for (const prefix of ['The City of ', 'City of ', 'City ']) {
    if (jurisdiction.toLowerCase().startsWith(prefix.toLowerCase())) {
      return jurisdiction.slice(prefix.length);
    }
  }
  return jurisdiction;
}

function formatTime(seconds) {
  seconds = Math.floor(seconds || 0);
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  const pad = (n) => String(n).padStart(2, '0');
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

// Live playhead readout shown where the transcript would be, for
// meetings with no transcript/agenda to click through -- makes clear
// we're still tracking the exact moment even with nothing to scan.
// A no-op when #noTranscriptTime doesn't exist (transcript present, or
// not on the meeting page at all), so callers don't need to guard.
function updateNoTranscriptTime(adapter) {
  const el = document.getElementById('noTranscriptTime');
  if (el) el.textContent = formatTime(adapter.currentTime);
}

const LINK_ICON_SVG = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path fill="currentColor" d="M6.5 9.5a.75.75 0 0 0 1 .06l.06-.06 3-3a.75.75 0 0 0-1-1.12l-.06.06-3 3a.75.75 0 0 0 0 1.06z"/><path fill="currentColor" d="M5.72 11.03a2.5 2.5 0 0 1 0-3.54l1.5-1.5a.75.75 0 0 1 1.06 1.06l-1.5 1.5a1 1 0 0 0 1.42 1.42l1.5-1.5a.75.75 0 1 1 1.06 1.06l-1.5 1.5a2.5 2.5 0 0 1-3.54 0z"/><path fill="currentColor" d="M9.72 4.97a2.5 2.5 0 0 1 3.54 3.54l-1.5 1.5a.75.75 0 1 1-1.06-1.06l1.5-1.5a1 1 0 0 0-1.42-1.42l-1.5 1.5A.75.75 0 1 1 8.22 6.5l1.5-1.5z"/></svg>';

const CASSETTE_REEL_SVG = '<svg width="18" height="18" viewBox="0 0 18 18" aria-hidden="true"><circle cx="9" cy="9" r="7" fill="#fff" stroke="#bbb" stroke-width="2"/><circle cx="9" cy="9" r="2.2" fill="#bbb"/></svg>';

// data.transcript_language / alternate_transcripts[].language are ISO
// 639-1 codes (e.g. "es"), not display names -- Intl.DisplayNames gives a
// real language name in the browser's own locale; falls back to the raw
// code on an unrecognized/unsupported one rather than throwing.
function languageDisplayName(code) {
  if (!code) return 'Unknown language';
  try {
    return new Intl.DisplayNames([navigator.language || 'en'], { type: 'language' }).of(code) || code;
  } catch (e) {
    return code;
  }
}

// Builds the "Language: [ ]" picker next to the Transcript heading from
// the chosen track plus any alternates the resolver found but didn't pick
// (see ResolvedMeeting.alternate_transcripts) -- hidden entirely when
// there's nothing to switch between, the common case.
function setupTranscriptLanguagePicker(primaryLanguage, primarySegments, alternates) {
  transcriptTracks = [{ language: primaryLanguage, segments: primarySegments }, ...alternates];
  const picker = document.getElementById('transcriptLanguagePicker');
  const select = document.getElementById('transcriptLanguageSelect');
  if (transcriptTracks.length < 2) {
    picker.hidden = true;
    return;
  }

  select.innerHTML = transcriptTracks
    .map((track, index) => `<option value="${index}">${escapeHtml(languageDisplayName(track.language))}</option>`)
    .join('');
  select.value = '0';
  picker.hidden = false;

  select.onchange = () => {
    const track = transcriptTracks[Number(select.value)];
    segments = track.segments;
    renderTranscript(segments);
    // Old matches belong to the DOM this just replaced; let the user
    // re-search rather than showing a stale count against the new track.
    const searchInput = document.getElementById('transcriptSearchInput');
    if (searchInput && searchInput.value) {
      searchInput.value = '';
      searchInput.dispatchEvent(new Event('input'));
    }
  };
}

function renderTranscript(segs) {
  const container = document.getElementById('transcriptList');
  container.innerHTML = '';
  segs.forEach((seg, index) => {
    const segId = `seg-${index}`;
    const div = document.createElement('div');
    div.className = 'transcript-segment';
    div.id = segId;
    div.dataset.start = seg.start;
    div.innerHTML = `<a href="#${segId}" class="segment-timestamp" data-start="${seg.start}" data-seg-id="${segId}">[${formatTime(seg.start)}]</a>` +
      `<button class="segment-link-btn" data-start="${seg.start}" data-seg-id="${segId}" title="Copy link to this line" aria-label="Copy link to this line">${LINK_ICON_SVG}</button>` +
      ` <span class="segment-text">${escapeHtml(seg.text)}</span>`;
    container.appendChild(div);
  });

  container.querySelectorAll('.segment-timestamp').forEach((a) => {
    a.addEventListener('click', (e) => {
      e.preventDefault();
      const start = Number(a.dataset.start || '0');
      const segId = a.dataset.segId;
      if (activeVideoAdapter) activeVideoAdapter.currentTime = Math.max(0, start - 1);
      highlightSegment(segId, false);
      updateUrlParams({ t: start, line: segId });
      trackEvent('transcript_seek');
    });
  });

  // A dedicated "copy link" affordance next to each line -- the timestamp
  // link already jumps + copies, but that dual behavior wasn't discoverable
  // (only the timestamp itself was clickable, no visual hint it copies a
  // link). This button is copy-only, doesn't move playback, so it's safe
  // to click while listening without interrupting anything.
  container.querySelectorAll('.segment-link-btn').forEach((btn) => {
    btn.addEventListener('click', async (e) => {
      e.preventDefault();
      const start = Number(btn.dataset.start || '0');
      const segId = btn.dataset.segId;
      updateUrlParams({ t: start, line: segId });
      try {
        await navigator.clipboard.writeText(window.location.href);
        btn.classList.add('copied');
        setTimeout(() => btn.classList.remove('copied'), 1200);
      } catch (err) {
        // clipboard API unavailable; URL is already updated in the address bar
      }
    });
  });
}

// Agenda items (chapter markers) get the same click-to-seek + copy-link
// interactions as transcript lines, reusing the same markup/CSS classes
// for visual consistency, but deliberately don't participate in
// findActiveSegment()/highlightSegment()'s "currently playing" tracking
// or the `line=` deep-link param -- those are transcript-specific
// (segments are short/fine-grained, agenda items are coarse chapters,
// less suited to continuous "which one is active right now" tracking),
// and agenda_items is a separate list from `segments` so id collisions
// aren't a concern (agenda-N vs seg-N).
function renderAgenda(items, hasVideo = true) {
  const container = document.getElementById('agendaList');
  container.innerHTML = '';

  // Some sources (confirmed: several CivicClerk cities' eventBookmarks)
  // report every agenda item at the exact same instant -- 26 different
  // items can't all genuinely start at 0:00. Rendering those as normal
  // clickable [0:00] links falsely implies real per-item navigation, so
  // fall back to a plain, unlinked outline instead. A single item at
  // 0:00 is normal (the first topic starting at the top of the video) --
  // only suppress when there's more than one item and they're all
  // identical.
  // An item can also be flagged `untimed` on its own (WO-2056): it is shown
  // as plain text while its timed neighbours keep their links.
  const unreliableTimestamps = items.every((item) => item.untimed)
    || (items.length > 1 && items.every((item) => item.start === items[0].start));

  if (unreliableTimestamps && hasVideo) {
    const note = document.createElement('p');
    note.className = 'source-note';
    note.textContent = "This source doesn't provide real per-item timestamps, so these agenda items aren't clickable.";
    // Above the list box, not inside it, same as the Archive's page.
    container.before(note);
  }

  items.forEach((item, index) => {
    const itemId = `agenda-${index}`;
    const div = document.createElement('div');
    div.className = 'transcript-segment';
    div.id = itemId;
    if (unreliableTimestamps || item.untimed) {
      div.innerHTML = `<span class="segment-text">${escapeHtml(item.text)}</span>`;
    } else {
      div.dataset.start = item.start;
      div.innerHTML = `<a href="#${itemId}" class="segment-timestamp" data-start="${item.start}">[${formatTime(item.start)}]</a>` +
        `<button class="segment-link-btn" data-start="${item.start}" title="Copy link to this item" aria-label="Copy link to this item">${LINK_ICON_SVG}</button>` +
        ` <span class="segment-text">${escapeHtml(item.text)}</span>`;
    }
    container.appendChild(div);
  });

  if (unreliableTimestamps) {
    return;
  }

  container.querySelectorAll('.segment-timestamp').forEach((a) => {
    a.addEventListener('click', (e) => {
      e.preventDefault();
      const start = Number(a.dataset.start || '0');
      if (activeVideoAdapter) activeVideoAdapter.currentTime = Math.max(0, start - 1);
      updateUrlParams({ t: start });
    });
  });

  container.querySelectorAll('.segment-link-btn').forEach((btn) => {
    btn.addEventListener('click', async (e) => {
      e.preventDefault();
      const start = Number(btn.dataset.start || '0');
      updateUrlParams({ t: start });
      try {
        await navigator.clipboard.writeText(window.location.href);
        btn.classList.add('copied');
        setTimeout(() => btn.classList.remove('copied'), 1200);
      } catch (err) {
        // clipboard API unavailable; URL is already updated in the address bar
      }
    });
  });
}

// Mirrors archive/utils/transcript_export.py's to_srt()/to_txt() -- this
// page has no server-side persistence to download from (no accounts/DB is
// the whole point of the resolver, per README), so export has to happen
// client-side from the `segments` array already in memory.
let currentMeetingTitle = 'meeting';

function srtTimestamp(seconds) {
  const totalMs = Math.round(seconds * 1000);
  const hours = Math.floor(totalMs / 3600000);
  const minutes = Math.floor((totalMs % 3600000) / 60000);
  const secs = Math.floor((totalMs % 60000) / 1000);
  const ms = totalMs % 1000;
  const pad = (n, len) => String(n).padStart(len, '0');
  return `${pad(hours, 2)}:${pad(minutes, 2)}:${pad(secs, 2)},${pad(ms, 3)}`;
}

function segmentsToSrt(segs) {
  return segs.map((seg, i) =>
    `${i + 1}\n${srtTimestamp(seg.start)} --> ${srtTimestamp(seg.end)}\n${seg.text}\n`
  ).join('\n');
}

function segmentsToTxt(segs) {
  return segs.map((seg) => `[${formatTime(seg.start)}] ${seg.text}`).join('\n');
}

function downloadTranscript(format) {
  if (!segments.length) return;
  const body = format === 'srt' ? segmentsToSrt(segments) : segmentsToTxt(segments);
  const slug = currentMeetingTitle.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || 'meeting';
  const blob = new Blob([body], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `${slug}.${format}`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

function wireTranscriptExport() {
  document.getElementById('exportTxtBtn').addEventListener('click', () => downloadTranscript('txt'));
  document.getElementById('exportSrtBtn').addEventListener('click', () => downloadTranscript('srt'));
}

function wireTranscribeForm() {
  const toggleWrap = document.getElementById('transcribeToggleWrap');
  const toggle = document.getElementById('transcribeToggle');
  const form = document.getElementById('transcribeForm');
  const checkStatusEl = document.getElementById('transcribeCheckStatus');
  const emailStep = document.getElementById('transcribeEmailStep');
  const noteEl = document.getElementById('transcribeNote');
  const cancelBtn = document.getElementById('transcribeCancel');
  const statusEl = document.getElementById('transcribeStatus');
  if (!toggle || !form) return;

  let feasibilityOk = false;

  function signedInEmail() {
    return window.RTRClerk && window.RTRClerk.isSignedIn() && window.Clerk.user && window.Clerk.user.primaryEmailAddress
      ? window.Clerk.user.primaryEmailAddress.emailAddress
      : null;
  }

  function setNote(text) {
    if (!noteEl) return;
    noteEl.textContent = text || '';
    noteEl.hidden = !text;
  }

  function resetForm() {
    form.hidden = true;
    toggleWrap.hidden = false;
    checkStatusEl.textContent = '';
    checkStatusEl.className = 'transcribe-status';
    emailStep.hidden = true;
    setNote('');
    statusEl.textContent = '';
    statusEl.className = 'transcribe-status';
    feasibilityOk = false;
  }

  // Shared by both the manual email-form submit handler and (previously)
  // an auto-submit path for signed-in visitors -- kept as its own
  // function since it's still the one real submit path.
  async function submitRequest(email) {
    const submitBtn = form.querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
    statusEl.className = 'transcribe-status';
    // Real gap fixed 2026-08-11: this request re-runs the whole
    // feasibility check server-side (see /api/transcription/submit's own
    // docstring -- never trusts a client-supplied "it passed" flag), so
    // it can genuinely take several seconds on a real meeting, not the
    // instant round-trip the previous blank statusEl implied. Reuses the
    // same spinning-reel loading state init() already shows during the
    // real resolve fetch, so a long-running request reads as "working,"
    // not "hung."
    statusEl.innerHTML = '<span class="status-loading">' +
      `<span class="cassette-reel spinning">${CASSETTE_REEL_SVG}</span>` +
      `<span class="cassette-reel spinning">${CASSETTE_REEL_SVG}</span>` +
      '<span>Requesting your transcript — this can take a few seconds.</span>' +
      '</span>';

    try {
      const res = await fetch('/api/transcription/submit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url: sourceUrl, email }),
      });
      const data = await res.json();
      if (res.ok) {
        emailStep.hidden = true;
        checkStatusEl.textContent = '';
        statusEl.className = 'transcribe-status success';
        statusEl.textContent = data.status === 'pending_confirmation'
          ? 'Check your email to confirm — first-time requests need one click.'
          : `Request received — we'll email you at ${email} when it's ready. This can take a while for long meetings.`;
      } else {
        statusEl.textContent = data.message || 'Something went wrong — please try again.';
        statusEl.className = 'transcribe-status error';
      }
    } catch (err) {
      statusEl.textContent = 'Something went wrong — please try again.';
      statusEl.className = 'transcribe-status error';
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  }

  // User request 2026-08-11, corrected same day: the sign-in *prompt*
  // (a button that opened Clerk's modal from this spot) is gone for good
  // -- that's the part that proved unreliable across several rounds of
  // fixing Clerk's own redirect behavior. But a visitor who's *already*
  // signed in when they click the toggle should still skip re-entering
  // their email entirely, same as before that whole redirect saga --
  // this was never meant to go, only the modal-opening shortcut was.
  // primaryEmailAddress can be null (phone-only or some OAuth-only
  // sign-ups), so this still falls back to the manual field rather than
  // submitting a blank email in that case.
  //
  // Friction is intentional (see BACKLOG.md's abuse-control notes): the
  // feasibility check always fires immediately on toggle, before any email
  // field appears, so a request that can't actually be transcribed never
  // gets that far.
  async function runFeasibilityCheck() {
    form.hidden = false;
    toggleWrap.hidden = true;
    emailStep.hidden = true;
    setNote('');
    checkStatusEl.textContent = 'Checking for a usable audio or video source…';
    checkStatusEl.className = 'transcribe-status';

    try {
      const res = await fetch('/api/transcription/check-feasibility', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url: sourceUrl }),
      });
      const data = await res.json();
      if (res.status === 429) {
        // Real bug fixed 2026-08-12: slowapi's rate-limit response has no
        // `ok`/`message` keys (its body is `{"error": "Rate limit
        // exceeded: ..."}`), so this used to fall through to the generic
        // "couldn't find a usable audio or video source" message below --
        // reading exactly like a real resolution failure with no hint the
        // actual cause was "you've already requested several transcripts
        // this hour." Checked before `data.ok` specifically so a real
        // rate limit is never mistaken for that.
        //
        // Signed-in visitors are exempt from this limit, so offer a plain
        // link to the /sign-in page (never Clerk's modal -- see BACKLOG_DONE
        // .md's accounts phase-1 saga). rtrMarkSignInReturn (clerk_nav.js)
        // brings the visitor back to this page afterwards.
        checkStatusEl.textContent = "You've hit the transcript request limit for now — please try again in about an hour, or ";
        const signInLink = document.createElement('a');
        signInLink.href = '/sign-in';
        signInLink.className = 'transcribe-rate-limit-sign-in';
        signInLink.textContent = 'sign in';
        signInLink.addEventListener('click', () => {
          if (window.rtrMarkSignInReturn) window.rtrMarkSignInReturn();
        });
        checkStatusEl.append(signInLink, ' to request without the limit.');
        checkStatusEl.className = 'transcribe-status error';
      } else if (data.ok) {
        feasibilityOk = true;
        const clerkEmail = signedInEmail();
        if (clerkEmail) {
          checkStatusEl.textContent = '';
          await submitRequest(clerkEmail);
        } else {
          checkStatusEl.textContent = 'We found a workable audio file — share your email so we can notify you when the transcript is complete.';
          emailStep.hidden = false;
        }
      } else if (data.queued) {
        // WO-2093: a YouTube or Vimeo meeting. The press is already recorded.
        // Ask for an email so we can say when the transcript is complete, and
        // say separately that these take extra time. Same copy in player.js
        // and meeting_page.js.
        feasibilityOk = true;
        setNote(data.note);
        const readyEmail = signedInEmail();
        if (readyEmail) {
          checkStatusEl.textContent = '';
          await submitRequest(readyEmail);
        } else {
          checkStatusEl.textContent = "Share your email and we'll notify you when the transcript is complete.";
          emailStep.hidden = false;
        }
      } else {
        checkStatusEl.innerHTML = linkifyWarning(data.message || "We couldn't find a usable audio or video source for this meeting.");
        checkStatusEl.className = 'transcribe-status error';
      }
    } catch (err) {
      checkStatusEl.textContent = 'Something went wrong — please try again.';
      checkStatusEl.className = 'transcribe-status error';
    }
  }

  toggle.addEventListener('click', runFeasibilityCheck);

  cancelBtn.addEventListener('click', resetForm);

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!feasibilityOk) return;
    await submitRequest(document.getElementById('transcribeEmail').value);
  });
}

function wireReportProblemForm() {
  const toggleWrap = document.getElementById('reportProblemToggleWrap');
  const toggle = document.getElementById('reportProblemToggle');
  const form = document.getElementById('reportProblemForm');
  const cancelBtn = document.getElementById('reportProblemCancel');
  if (!toggle || !form) return;

  toggle.addEventListener('click', () => {
    form.hidden = false;
    toggleWrap.hidden = true;
  });
  cancelBtn.addEventListener('click', () => {
    form.hidden = true;
    toggleWrap.hidden = false;
  });

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const statusEl = document.getElementById('reportProblemStatus');
    const submitBtn = form.querySelector('button[type="submit"]');
    const issueType = document.getElementById('reportProblemType').value;
    if (!issueType) return;

    submitBtn.disabled = true;
    statusEl.textContent = '';
    statusEl.className = 'report-problem-status';

    try {
      const res = await fetch('/api/report-problem', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          url: sourceUrl,
          issue_type: issueType,
          details: document.getElementById('reportProblemDetails').value,
        }),
      });
      const data = await res.json();
      if (res.ok) {
        statusEl.textContent = 'Thanks — we’ll take a look.';
        statusEl.className = 'report-problem-status success';
        form.reset();
        setTimeout(() => { form.hidden = true; toggleWrap.hidden = false; }, 2000);
      } else {
        statusEl.textContent = data.message || 'Something went wrong — please try again.';
        statusEl.className = 'report-problem-status error';
      }
    } catch (err) {
      statusEl.textContent = 'Something went wrong — please try again.';
      statusEl.className = 'report-problem-status error';
    } finally {
      submitBtn.disabled = false;
    }
  });
}

// A meeting recorded as several video files (ResolvedMeeting.video_segments,
// WO-79's Swagit per-agenda-item clips) plays every file in order through
// /shared-static/multi_part_player.js. Only for media files this page
// plays itself -- an embedded player page (YouTube, Vimeo...) can't be
// swapped file by file. [] for an ordinary one-file meeting, or when the
// shared script failed to load.
const IFRAME_VIDEO_FORMATS = new Set(['youtube', 'vimeo', 'viebit', 'champds']);

function playableVideoParts(data) {
  if (!data.video_url || IFRAME_VIDEO_FORMATS.has(data.video_format)) return [];
  if (typeof orderedVideoParts !== 'function') return [];
  return orderedVideoParts(data.video_segments);
}

function initVideo(videoUrl, videoFormat, videoWarnings, videoParts = []) {
  const section = document.getElementById('videoSection');

  if (!videoUrl) {
    section.hidden = true;
    return;
  }
  section.hidden = false;

  if (driveViewUrl(videoUrl)) {
    renderDriveFallback(videoUrl);
    return;
  }

  // Marker already known from this resolve (WO-135) -- skip the iframe
  // entirely rather than attempting a load we already know will fail.
  // See renderYouTubeEmbedFallback()'s own comment for why this must
  // render identically to the onError path below.
  if (videoFormat === 'youtube' && (videoWarnings || []).includes(EMBEDDING_DISABLED_VIDEO_WARNING)) {
    renderYouTubeEmbedFallback(videoUrl);
    return;
  }

  if (videoFormat === 'youtube') {
    initYouTubeVideo(videoUrl);
  } else if (videoFormat === 'vimeo') {
    initVimeoVideo(videoUrl);
  } else if (videoFormat === 'viebit') {
    initViebitVideo(videoUrl);
  } else if (videoFormat === 'champds') {
    initChampdsVideo(videoUrl);
  } else if (videoParts.length > 1) {
    initMultiPartNativeVideo(videoParts, videoUrl, videoFormat);
  } else {
    initNativeVideo(videoUrl, videoFormat);
  }
}

// The speed control lives in /shared-static/playback_speed.js, loaded as a
// separate <script>. These two helpers keep it strictly optional: if that
// file fails to load, the page loses its speed chip and nothing else.
// wireSharedControls() also drives transcript highlighting and deep links
// -- the core of the product -- so it must not throw over a nice-to-have.
function speedLadder() {
  return typeof PLAYBACK_RATE_LADDER !== 'undefined' ? PLAYBACK_RATE_LADDER : [];
}

function wirePlaybackSpeed(adapter) {
  if (typeof initPlaybackSpeed === 'function') initPlaybackSpeed(adapter);
}

function createNativeAdapter(videoEl) {
  return {
    get currentTime() { return videoEl.currentTime; },
    set currentTime(t) { videoEl.currentTime = t; },
    play: () => videoEl.play(),
    pause: () => videoEl.pause(),
    addEventListener: (evt, handler) => videoEl.addEventListener(evt, handler),
    // The only adapter with no vendor ceiling -- HTMLMediaElement.playbackRate
    // took every rate from 1.5 to 16 when measured against a real archived
    // page (2026-08-24), so the shared ladder applies unmodified. Anything
    // above 3x is unusable for following speech, so the ladder stops there
    // rather than at what the element would technically accept.
    speedRates: speedLadder(),
    get playbackRate() { return videoEl.playbackRate; },
    set playbackRate(rate) {
      videoEl.playbackRate = rate;
      // Keeps voices intelligible instead of chipmunked. Standard and on
      // by default in current browsers; set explicitly because it is the
      // whole reason 2x is usable on a three-hour hearing, and a browser
      // that defaults it off would silently ruin the feature.
      if ('preservesPitch' in videoEl) videoEl.preservesPitch = true;
    },
  };
}

function initNativeVideo(videoUrl, videoFormat) {
  const video = document.getElementById('meetingVideo');
  const errorEl = document.getElementById('videoError');
  const bigPlayBtn = document.getElementById('bigPlayButton');

  try {
    if (videoFormat === 'm3u8' && window.Hls && Hls.isSupported()) {
      const hls = new Hls();
      hls.loadSource(videoUrl);
      hls.attachMedia(video);
      hls.on(Hls.Events.ERROR, (_evt, data) => {
        if (data.fatal) {
          errorEl.textContent = 'Video failed to load; source link only.';
          errorEl.hidden = false;
        }
      });
    } else if (videoFormat === 'm3u8' && video.canPlayType('application/vnd.apple.mpegurl')) {
      video.src = videoUrl; // Safari native HLS
    } else {
      video.src = videoUrl;
    }
  } catch (e) {
    document.getElementById('videoSection').hidden = true;
    return;
  }

  // The native <video> control bar's play triangle is small and easy to
  // miss, especially against a busy poster-frame image (a real complaint
  // from live review). Show a large, obvious overlay play button instead;
  // it defers to the native controls once playback has started. YouTube's
  // embedded player has its own play button, so this is native-only.
  bigPlayBtn.hidden = false;
  bigPlayBtn.addEventListener('click', () => video.play());
  video.addEventListener('play', () => { bigPlayBtn.hidden = true; });
  video.addEventListener('pause', () => { bigPlayBtn.hidden = false; });

  // Warm up playback once metadata is available: briefly muted-play-then-
  // pause forces the browser to decode and render the first real frame
  // (instead of a blank black box) and pre-buffers the initial segments,
  // so the *next* play the user actually triggers starts instantly instead
  // of visibly waiting to buffer -- addresses the "awkward pause after
  // clicking play" complaint from live review.
  //
  // Careful: applyDeepLink() (called below) sets currentTime before
  // metadata is loaded, which per spec just queues it as the "default
  // playback position" and takes effect once metadata is ready -- so by
  // the time this fires, currentTime may already reflect a pending
  // deep-link seek. Capture and restore that value rather than resetting
  // to 0, or a deep link would get silently clobbered back to the start.
  video.addEventListener('loadedmetadata', () => {
    const targetTime = video.currentTime;
    const wasMuted = video.muted;
    video.muted = true;
    suppressWarmupPlayTracking = true;
    const playPromise = video.play();
    if (playPromise && playPromise.then) {
      playPromise.then(() => {
        video.pause();
        video.currentTime = targetTime;
        video.muted = wasMuted;
        suppressWarmupPlayTracking = false;
      }).catch(() => {
        video.muted = wasMuted; // autoplay blocked -- nothing to undo, just restore mute state
        suppressWarmupPlayTracking = false;
      });
    } else {
      // Some browsers return undefined from play() instead of a promise
      // -- nothing to await, so the warm-up (and the flag) is already
      // effectively done by the time this line runs.
      suppressWarmupPlayTracking = false;
    }
  }, { once: true });

  const adapter = createNativeAdapter(video);
  activeVideoAdapter = adapter;
  wireSharedControls(adapter);
  applyDeepLink(adapter);
}

// Several files played in order (see playableVideoParts()). The adapter
// speaks meeting time, so deep links, transcript clicks, "Go to time" and
// "Share video at" work past the first file with no other change.
async function initMultiPartNativeVideo(parts, videoUrl, videoFormat) {
  let timedParts;
  try {
    timedParts = await resolvePartStarts(parts, videoFormat);
  } catch (e) {
    // Without every file's length, meeting time can't be mapped to a
    // file: play the first one the ordinary way, with no parts list.
    console.warn('Could not read the length of every video part:', e);
    initNativeVideo(parts[0].url || videoUrl, videoFormat);
    return;
  }
  const video = document.getElementById('meetingVideo');
  const bigPlayBtn = document.getElementById('bigPlayButton');
  // Same large overlay play button as initNativeVideo().
  bigPlayBtn.hidden = false;
  bigPlayBtn.addEventListener('click', () => video.play());
  video.addEventListener('play', () => { bigPlayBtn.hidden = true; });
  video.addEventListener('pause', () => { bigPlayBtn.hidden = false; });

  const nav = document.getElementById('videoParts');
  if (nav) renderVideoPartsList(nav, timedParts);
  const adapter = createMultiPartAdapter(video, timedParts, videoFormat, getDeepLinkTime());
  activeVideoAdapter = adapter;
  wirePartButtons(adapter, timedParts);
  wireSharedControls(adapter);
  applyDeepLink(adapter);
}

// --- YouTube (PrimeGov delegates here too) -- no direct video file URL
// exists, so playback goes through an embedded iframe + the YouTube
// IFrame Player API instead of the native <video>/hls.js pathway above.

// Exact string WO-135 writes into video_warnings when a channel has
// disabled embedding outside YouTube -- must match
// app/platforms/youtube.py's YOUTUBE_EMBED_DISABLED_MARKER (also
// independently re-declared as archive/db/crud.py's
// _YOUTUBE_EMBED_DISABLED_MARKER -- WO-135's own "duplicate with a
// cross-reference comment" convention across the app/archive service
// boundary, same as is_likely_garbled()/_GARBLED_MARKER) byte-for-byte,
// or a page carrying it silently falls back to the generic onError
// message below
// instead of renderYouTubeEmbedFallback().
const EMBEDDING_DISABLED_VIDEO_WARNING =
  'YouTube: embedding is disabled by the channel; watch on YouTube';

let _youtubeApiLoadPromise = null;

function loadYouTubeIframeApi() {
  if (window.YT && window.YT.Player) return Promise.resolve();
  if (_youtubeApiLoadPromise) return _youtubeApiLoadPromise;
  _youtubeApiLoadPromise = new Promise((resolve) => {
    const previous = window.onYouTubeIframeAPIReady;
    window.onYouTubeIframeAPIReady = () => {
      if (typeof previous === 'function') previous();
      resolve();
    };
    const tag = document.createElement('script');
    tag.src = 'https://www.youtube.com/iframe_api';
    document.head.appendChild(tag);
  });
  return _youtubeApiLoadPromise;
}

function extractYouTubeVideoId(embedUrl) {
  const match = /\/embed\/([A-Za-z0-9_-]{11})/.exec(embedUrl || '');
  return match ? match[1] : null;
}

// Drive's own viewing page for a Google Drive file, else null. A Drive file
// never plays on our page: Drive answers with `Cross-Origin-Resource-Policy:
// same-site`, so the browser refuses it here whatever the file type
// (WO-2083). Copy of archive/utils/video_formats.py's drive_view_url(); keep
// the two alike.
function driveViewUrl(videoUrl) {
  let url;
  try {
    url = new URL(videoUrl);
  } catch (e) {
    return null;
  }
  if (!['drive.google.com', 'drive.usercontent.google.com'].includes(url.hostname)) return null;
  const inPath = /\/file\/d\/([\w-]+)/.exec(url.pathname);
  const fileId = inPath ? inPath[1] : (url.searchParams.get('id') || '');
  return /^[\w-]+$/.test(fileId) ? `https://drive.google.com/file/d/${fileId}/view` : null;
}

// Links to the file on Drive in place of a player that cannot load it. The
// markup matches meeting_page.html's server-rendered #driveLinkContainer.
function renderDriveFallback(videoUrl) {
  document.getElementById('meetingVideo').hidden = true;
  document.getElementById('bigPlayButton').hidden = true;
  // No player adapter exists, so nothing wires these controls. Inline
  // display, not `hidden`: both bars set `display: flex` in style.css, which
  // beats the attribute.
  document.querySelectorAll(
    '#videoSection .toolbar, #videoSection .video-subtoolbar, #noTranscriptLive, #noTranscriptManual'
  ).forEach((el) => { el.style.display = 'none'; });
  // Those two were the no-transcript panel's only content when the resolve
  // gave no transcript warning. Unseen when there is a transcript.
  const missing = document.getElementById('transcriptMissingWarnings');
  if (missing && !missing.textContent.trim()) {
    missing.textContent = 'No transcript available for this meeting yet.';
  }

  const container = document.getElementById('youtubePlayerContainer');
  container.hidden = false;
  container.innerHTML = '';
  const note = document.createElement('p');
  note.className = 'youtube-embed-disabled-note';
  note.textContent = "This recording only plays on Google Drive. Open it there, then go to the time you want.";
  container.appendChild(note);
  const link = document.createElement('a');
  link.href = driveViewUrl(videoUrl);
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  link.className = 'watch-on-youtube-link';
  link.textContent = 'Open on Google Drive ↗';
  container.appendChild(link);
}

// Renders a "Watch on YouTube" link in place of the dead iframe -- used
// both proactively (initVideo(), when EMBEDDING_DISABLED_VIDEO_WARNING is
// already present in video_warnings from the resolve itself) and
// reactively (initYouTubeVideo()'s onError, when a channel disables
// embedding sometime after WO-135's own oEmbed check last ran). Both
// paths call this same function so the page reads identically either
// way, per WO-136. youtube.com/watch?v=...&t=NNs honors the deep-linked
// moment (getDeepLinkTime(), shared_static/deep_link.js) the same way
// buildYouTubePlayerVars() does for a working embed, so a shared link
// still lands the reader at the right point in the meeting.
function renderYouTubeEmbedFallback(embedUrl) {
  document.getElementById('meetingVideo').hidden = true;
  document.getElementById('bigPlayButton').hidden = true;
  let container = document.getElementById('youtubePlayerContainer');
  if (!container) return;
  if (container.tagName === 'IFRAME') {
    // Live-verified 2026-09-09 against a real embedding-disabled video
    // (WO-136): by the time onError fires, YT.Player has already replaced
    // the original <div id="youtubePlayerContainer"> with an <iframe>
    // carrying the same id (its normal construction behavior, not
    // specific to an error). Appending content into an <iframe> element
    // only ever produces invisible "browser doesn't support iframes"
    // fallback nodes -- YouTube's own in-frame "Video unavailable...
    // disabled by the video owner" placard still renders on top,
    // unchanged, which is what a real browser check caught that reading
    // the resolve JSON alone would not have. Swap the dead iframe out for
    // a fresh element instead of writing into it.
    const replacement = document.createElement('div');
    replacement.id = 'youtubePlayerContainer';
    replacement.className = container.className;
    container.replaceWith(replacement);
    container = replacement;
  }
  container.hidden = false;
  container.innerHTML = '';

  const note = document.createElement('p');
  note.className = 'youtube-embed-disabled-note';
  note.textContent = 'This channel has disabled embedding outside YouTube, so playback only works on youtube.com.';
  container.appendChild(note);

  const videoId = extractYouTubeVideoId(embedUrl);
  if (videoId) {
    const deepLinkTime = getDeepLinkTime();
    const watchUrl = `https://www.youtube.com/watch?v=${videoId}`
      + (deepLinkTime !== null ? `&t=${Math.max(0, Math.floor(deepLinkTime))}s` : '');
    const link = document.createElement('a');
    link.href = watchUrl;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.className = 'watch-on-youtube-link';
    link.textContent = 'Watch on YouTube ↗';
    container.appendChild(link);
  }

  // No live adapter exists once this has run, whether that was known in
  // advance (the proactive initVideo() check) or only just discovered
  // (this onError callback firing). handleResolveResponse() already
  // decided noTranscriptLive vs. noTranscriptManual before initVideo()
  // ever runs, using data.video_warnings alone -- which the reactive
  // case has no way to have anticipated -- so this corrects it
  // unconditionally rather than trusting that earlier decision. Live-
  // verified 2026-09-09: a real embedding-disabled video reached exactly
  // this reactive path (no marker in video_warnings yet, a genuine
  // runtime onError) and would otherwise have left a frozen "0:00" and a
  // "Copy link to this moment" button with no click handler wired.
  const noTranscriptLive = document.getElementById('noTranscriptLive');
  const noTranscriptManual = document.getElementById('noTranscriptManual');
  if (noTranscriptLive && noTranscriptManual) {
    noTranscriptLive.hidden = true;
    noTranscriptManual.hidden = false;
  }
}

function createYouTubeAdapter(ytPlayer) {
  const listeners = { play: [], pause: [], timeupdate: [] };
  let pollHandle = null;
  const fire = (name) => listeners[name].forEach((fn) => fn());

  ytPlayer.addEventListener('onStateChange', (e) => {
    if (e.data === YT.PlayerState.PLAYING) {
      fire('play');
      if (!pollHandle) pollHandle = setInterval(() => fire('timeupdate'), 250);
    } else {
      fire('pause');
      if (pollHandle) { clearInterval(pollHandle); pollHandle = null; }
    }
  });

  // Asked of the player rather than hardcoded, because YouTube's ceiling
  // is YouTube's to state: getAvailablePlaybackRates() returned
  // [0.25,0.5,0.75,1,1.25,1.5,1.75,2] on a real meeting video when this
  // was built (2026-08-24), and setPlaybackRate() silently ignores any
  // value not on that list. So a hardcoded 3x here would render a button
  // that does nothing. The intersection with our own ladder keeps the
  // menu identical in shape to every other player's, just shorter.
  // (The <video> inside YouTube's iframe does accept 3x, but it is
  // cross-origin and unreachable from this page -- don't chase it.)
  const availableRates = typeof ytPlayer.getAvailablePlaybackRates === 'function'
    ? ytPlayer.getAvailablePlaybackRates()
    : [1];
  const speedRates = speedLadder().filter((r) => availableRates.indexOf(r) !== -1);

  return {
    get currentTime() { return ytPlayer.getCurrentTime(); },
    set currentTime(t) { ytPlayer.seekTo(t, true); },
    play: () => ytPlayer.playVideo(),
    pause: () => ytPlayer.pauseVideo(),
    addEventListener: (evt, handler) => { if (listeners[evt]) listeners[evt].push(handler); },
    speedRates: speedRates.length > 1 ? speedRates : null,
    get playbackRate() { return ytPlayer.getPlaybackRate(); },
    set playbackRate(rate) { ytPlayer.setPlaybackRate(rate); },
  };
}

async function initYouTubeVideo(embedUrl) {
  const videoId = extractYouTubeVideoId(embedUrl);
  const container = document.getElementById('youtubePlayerContainer');
  const errorEl = document.getElementById('videoError');
  if (!videoId || !container) {
    errorEl.textContent = 'Could not load this YouTube video.';
    errorEl.hidden = false;
    return;
  }

  document.getElementById('meetingVideo').hidden = true;
  document.getElementById('bigPlayButton').hidden = true;
  container.hidden = false;

  try {
    await loadYouTubeIframeApi();
  } catch (e) {
    errorEl.textContent = 'Video failed to load; source link only.';
    errorEl.hidden = false;
    return;
  }

  new YT.Player(container, {
    videoId,
    // buildYouTubePlayerVars() (shared_static/deep_link.js) folds in the
    // deep-link time as `start` -- see its own comment for why this
    // matters. applyDeepLink() below still runs in onReady regardless --
    // still needed for the line-only case (no t) and for highlighting
    // the matching transcript row -- its own seekTo() call in the
    // t-present case is now redundant but harmless (the position is
    // already correctly cued by then).
    playerVars: buildYouTubePlayerVars({ rel: 0, playsinline: 1 }),
    events: {
      // Unlike the native <video> path (where currentTime can be set,
      // queued, before metadata loads), the player isn't usable at all
      // until onReady fires -- the adapter, shared control wiring, and
      // deep-link seek all wait for it.
      onReady: (event) => {
        const adapter = createYouTubeAdapter(event.target);
        activeVideoAdapter = adapter;
        wireSharedControls(adapter);
        applyDeepLink(adapter);
      },
      // A live YT.PlayerError -- most commonly the channel disabling
      // embedding sometime after this page's own data was last resolved
      // (WO-135's oEmbed check runs periodically, not on every view).
      // Same fallback as the proactive marker-present case above, per
      // this file's "must render identically either way" rule.
      onError: () => {
        renderYouTubeEmbedFallback(embedUrl);
      },
    },
  });
}

// --- Vimeo (Chicago ELMS delegates here too, and generic_fallback.py
// picks up any city page that just links out to a Vimeo video) -- like
// YouTube, no direct media file URL exists (see vimeo.py's module
// docstring: player.vimeo.com/video/{id}/config 403s to anything but the
// player itself), so playback is an iframe + Vimeo's own Player SDK.
//
// This is deliberately the *full* integration (`wireSharedControls` with
// liveTracking left on), not the degraded Viebit shape below. That
// distinction was checked, not assumed: Viebit runs degraded because its
// real player bundle was pulled and read and provably has no
// postMessage-reachable seek API at all, whereas Vimeo's postMessage API
// was confirmed live 2026-08-21 against a real *showcase*-embedded
// government meeting (Chicago's 2026-07-16 Budget Committee,
// player.vimeo.com/video/1210310337) -- `ready()`, `getDuration()`
// (19958s, the real meeting length), `setCurrentTime(125)`,
// `getCurrentTime()` and real `play`/`timeupdate` events all worked, and
// again on Salisbury NC's channel-hosted meeting. A showcase embed
// behaves exactly like an ordinary one.
let _vimeoSdkLoadPromise = null;

function loadVimeoPlayerSdk() {
  if (window.Vimeo && window.Vimeo.Player) return Promise.resolve();
  if (_vimeoSdkLoadPromise) return _vimeoSdkLoadPromise;
  _vimeoSdkLoadPromise = new Promise((resolve, reject) => {
    const tag = document.createElement('script');
    tag.src = 'https://player.vimeo.com/api/player.js';
    tag.onload = () => resolve();
    tag.onerror = () => reject(new Error('Vimeo Player SDK failed to load'));
    document.head.appendChild(tag);
  });
  return _vimeoSdkLoadPromise;
}

// vimeo.py always builds video_url as player.vimeo.com/video/{id}, with
// `?h={privacy-hash}` when the video needs one (Sebastopol CA's real
// shape). Validated here rather than trusted so a malformed/unexpected
// URL shows the same honest "couldn't load" message every other branch
// does, instead of silently rendering a broken iframe.
function isVimeoEmbedUrl(embedUrl) {
  return /^https:\/\/player\.vimeo\.com\/video\/\d+(?:\?|$)/.test(embedUrl || '');
}

// Folds the deep-link time into the iframe URL itself as Vimeo's own
// documented `#t={n}s` fragment, for exactly the reason
// buildYouTubePlayerVars() folds it in as `start` (see deep_link.js): a
// seek issued right after the player becomes ready, before any buffering
// or user interaction, is the unreliable case. applyDeepLink() still
// runs below regardless -- needed for the line-only case and for
// highlighting the matching transcript row.
function buildVimeoEmbedUrl(embedUrl) {
  const deepLinkTime = getDeepLinkTime();
  if (deepLinkTime === null) return embedUrl;
  return `${embedUrl}#t=${Math.max(0, Math.floor(deepLinkTime))}s`;
}

// Vimeo's getCurrentTime() is a Promise, but every shared control here
// (the "Share video at" label, "Copy link to this moment", the active
// transcript line) reads `adapter.currentTime` synchronously. So the
// adapter keeps its own cached position, refreshed from the player's own
// real `timeupdate`/`seeked` events (~4/sec during playback) -- a real
// live position, unlike the Viebit adapter's "last thing we told it to
// do", which is why this one is safe to wire with liveTracking on.
function createVimeoAdapter(player) {
  const listeners = { play: [], pause: [], timeupdate: [] };
  const fire = (name) => listeners[name].forEach((fn) => fn());
  let lastKnownTime = 0;
  // Cached for the same reason lastKnownTime is: the SDK's getters are
  // promise-based, and the speed chip reads playbackRate synchronously.
  let lastKnownRate = 1;

  const track = (data) => {
    if (data && typeof data.seconds === 'number') lastKnownTime = data.seconds;
  };
  player.on('play', () => fire('play'));
  player.on('pause', () => fire('pause'));
  player.on('ended', () => fire('pause'));
  player.on('timeupdate', (data) => { track(data); fire('timeupdate'); });
  player.on('seeked', (data) => { track(data); fire('timeupdate'); });

  return {
    get currentTime() { return lastKnownTime; },
    set currentTime(t) {
      lastKnownTime = Math.max(0, t);
      // Rejections here are ordinary (a seek issued before the video's
      // metadata is ready), not errors worth surfacing -- the `#t=`
      // fragment above already covers the initial deep-link case.
      player.setCurrentTime(lastKnownTime).catch(() => {});
    },
    play: () => player.play().catch(() => {}),
    pause: () => player.pause().catch(() => {}),
    addEventListener: (evt, handler) => { if (listeners[evt]) listeners[evt].push(handler); },
    // Vimeo's SDK documents setPlaybackRate as 0.5-2, so the ladder is
    // capped rather than queried -- unlike YouTube, the SDK exposes no
    // "what rates do you support" call to ask. Rejections are swallowed
    // the same way seeks are above: Vimeo rejects setPlaybackRate on some
    // account tiers, and a thrown error mid-playback is worse than a chip
    // that visibly didn't take.
    speedRates: speedLadder().filter((r) => r <= 2),
    get playbackRate() { return lastKnownRate; },
    set playbackRate(rate) {
      lastKnownRate = rate;
      player.setPlaybackRate(rate).catch(() => {});
    },
  };
}

async function initVimeoVideo(embedUrl) {
  const container = document.getElementById('vimeoPlayerContainer');
  const errorEl = document.getElementById('videoError');
  if (!isVimeoEmbedUrl(embedUrl) || !container) {
    errorEl.textContent = 'Could not load this Vimeo video.';
    errorEl.hidden = false;
    return;
  }

  document.getElementById('meetingVideo').hidden = true;
  document.getElementById('bigPlayButton').hidden = true;
  container.hidden = false;

  try {
    await loadVimeoPlayerSdk();
  } catch (e) {
    errorEl.textContent = 'Video failed to load; source link only.';
    errorEl.hidden = false;
    return;
  }

  // The iframe is built here rather than left to the SDK's own
  // `{ url: ... }` constructor so the `#t=` fragment above is guaranteed
  // to survive into the real src -- the SDK re-derives its own embed URL
  // from oEmbed otherwise.
  const iframe = document.createElement('iframe');
  iframe.src = buildVimeoEmbedUrl(embedUrl);
  iframe.setAttribute('allow', 'autoplay; fullscreen; picture-in-picture');
  iframe.setAttribute('allowfullscreen', '');
  iframe.setAttribute('title', 'Meeting video');
  container.replaceChildren(iframe);

  let player;
  try {
    player = new Vimeo.Player(iframe);
    await player.ready();
  } catch (e) {
    errorEl.textContent = 'Video failed to load; source link only.';
    errorEl.hidden = false;
    return;
  }

  const adapter = createVimeoAdapter(player);
  activeVideoAdapter = adapter;
  wireSharedControls(adapter);
  applyDeepLink(adapter);
}

// Viebit (NYC Council, via Legistar delegation) -- iframe-embedded, not
// native <video>/hls.js (see viebit.py's module docstring for why: the
// raw master.m3u8 is CDN-gated). Genuinely no cross-frame API exists on
// Viebit's embed page at all (confirmed by pulling its real player
// bundle directly -- no postMessage, nothing) -- the *only* control
// available is the `?t={seconds}` query param the embed page itself
// reads once on load, seeking there after playback starts. That means
// "seeking" here is really "reload the iframe with a new t=", and
// there's no way to read the iframe's actual current playback position
// from outside it -- see wireSharedControls' liveTracking option, which
// this adapter is built to be used with as `{ liveTracking: false }`.
function createViebitAdapter(iframeEl, baseEmbedUrl) {
  // Tracks only "the last position we explicitly told the iframe to seek
  // to", never real playback position -- correct for the getter's one
  // legitimate use (the initial "Share video at" label before
  // wireSharedControls hides that control entirely for liveTracking:false),
  // and irrelevant everywhere else since nothing else reads it.
  let lastSetTime = 0;
  return {
    get currentTime() { return lastSetTime; },
    set currentTime(t) {
      lastSetTime = Math.max(0, Math.floor(t));
      const url = new URL(baseEmbedUrl);
      url.searchParams.set('t', String(lastSetTime));
      iframeEl.src = url.toString();
    },
    // No cross-frame control exists for either -- iframe playback can
    // only be paused/played via its own visible native controls.
    play: () => {},
    pause: () => {},
    // No events are observable from outside the iframe either -- a
    // silent no-op rather than throwing, so wireSharedControls' calls
    // (harmless, liveTracking:false skips the ones that would matter)
    // don't need their own Viebit-specific guard.
    addEventListener: () => {},
    // Same root cause as play/pause above: no cross-frame API exists, so
    // speed cannot be set at all. null (rather than a no-op setter) is
    // what makes initPlaybackSpeed skip rendering the chip entirely --
    // a visible control that silently does nothing would read as a bug,
    // the same reasoning as the hidden share button above.
    speedRates: null,
  };
}

// ChampDS VOD2-only meetings (A9, 2026-10-17): ChampDS's own event page in
// an iframe. Like Viebit there is no cross-frame API; the page reads a
// start time from a `/s/{seconds}` path segment once on load, so a seek
// reloads the iframe at that path. The reader presses play inside it.
function champdsUrlAt(baseEmbedUrl, seconds) {
  const base = baseEmbedUrl.replace(/\/s\/\d+\/?$/, '').replace(/\/$/, '');
  return seconds > 0 ? `${base}/s/${seconds}` : base;
}

function createChampdsAdapter(iframeEl, baseEmbedUrl) {
  let lastSetTime = 0;
  return {
    get currentTime() { return lastSetTime; },
    set currentTime(t) {
      lastSetTime = Math.max(0, Math.floor(t));
      iframeEl.src = champdsUrlAt(baseEmbedUrl, lastSetTime);
    },
    play: () => {},
    pause: () => {},
    addEventListener: () => {},
    speedRates: null,
  };
}

function initChampdsVideo(embedUrl) {
  const iframe = document.getElementById('champdsFrame');
  const errorEl = document.getElementById('videoError');
  if (!iframe) {
    errorEl.textContent = 'Could not load this video.';
    errorEl.hidden = false;
    return;
  }

  document.getElementById('meetingVideo').hidden = true;
  document.getElementById('bigPlayButton').hidden = true;
  iframe.hidden = false;
  iframe.src = champdsUrlAt(embedUrl, 0);

  const adapter = createChampdsAdapter(iframe, embedUrl);
  activeVideoAdapter = adapter;
  wireSharedControls(adapter, { liveTracking: false });
  applyDeepLink(adapter);
}

function initViebitVideo(embedUrl) {
  const iframe = document.getElementById('viebitFrame');
  const errorEl = document.getElementById('videoError');
  if (!iframe) {
    errorEl.textContent = 'Could not load this video.';
    errorEl.hidden = false;
    return;
  }

  document.getElementById('meetingVideo').hidden = true;
  document.getElementById('bigPlayButton').hidden = true;
  iframe.hidden = false;
  iframe.src = embedUrl;

  const adapter = createViebitAdapter(iframe, embedUrl);
  activeVideoAdapter = adapter;
  wireSharedControls(adapter, { liveTracking: false });
  // Still needed for the initial seek (applyDeepLink sets adapter.currentTime,
  // which reloads the iframe with ?t=) and the one-time highlight of the
  // matching transcript line -- neither depends on live position reading.
  applyDeepLink(adapter);
}

// Controls shared by both the native <video> and YouTube adapters --
// "Copy link to current time", auto-scroll toggle, the "Go to time" box,
// and highlighting the active transcript line as playback advances. Each
// initializer builds its own adapter (native wraps <video> directly;
// YouTube polls getCurrentTime() since there's no native timeupdate
// event) and calls this once, so this logic only needs to be written once.
// liveTracking=false (Viebit only, see createViebitAdapter -- there's no
// cross-frame API of any kind, so adapter.currentTime can't reflect real
// playback position once playback has moved past whatever time it was
// last explicitly set to) skips every affordance that would read
// adapter.currentTime to construct or display a link -- "currently
// playing" transcript highlighting, the live playhead readout, and
// "copy link to current time"/"copy link to this moment" -- rather than
// silently showing/copying a stale position. Explicit seeks (a
// transcript-line click, "Go to time") still work fully either way,
// since those only ever need a known target time, never a read.
function wireSharedControls(adapter, { liveTracking = true } = {}) {
  // Driven by the adapter's own declared capability, not by liveTracking:
  // the two happen to coincide today (Viebit is the only adapter lacking
  // both), but they are different questions, and an adapter that could
  // set speed without exposing a live position shouldn't lose the chip.
  wirePlaybackSpeed(adapter);

  // Gently suggests the current transcript line is deep-linkable (its
  // link icon shows without a hover) when paused -- suppressed during
  // playback so it doesn't flicker from line to line as the highlighted
  // segment advances.
  adapter.addEventListener('play', () => document.body.classList.remove('video-at-rest'));
  adapter.addEventListener('pause', () => document.body.classList.add('video-at-rest'));
  // Every adapter type (native, YouTube, Viebit) funnels through this one
  // shared 'play' event, so this is the single place that covers all of
  // them -- see createNativeAdapter/createYouTubeAdapter's own comments
  // for why they're unified behind this common shape. suppressWarmupPlayTracking
  // filters out the native adapter's own muted warm-up play (see
  // initNativeVideo) -- without it every page load would count as a real
  // play regardless of whether a visitor ever pressed play.
  adapter.addEventListener('play', () => {
    if (suppressWarmupPlayTracking) return;
    trackEvent('video_play');
  });

  const linkToCurrentLabel = document.getElementById('linkToCurrentLabel');
  const linkToCurrentBtn = document.getElementById('linkToCurrentBtn');
  const noTranscriptLinkBtn = document.getElementById('noTranscriptLinkBtn');

  if (!liveTracking) {
    // Hide rather than wire-but-disable -- a visible-but-broken "Share
    // video at 0:00" that never updates would look like a bug, not a
    // deliberate limitation.
    if (linkToCurrentBtn) linkToCurrentBtn.hidden = true;
    if (noTranscriptLinkBtn) noTranscriptLinkBtn.hidden = true;
  } else {
    adapter.addEventListener('timeupdate', () => {
      const segId = findActiveSegment(adapter.currentTime);
      if (segId) highlightSegment(segId, autoScrollEnabled, 'nearest');
      updateNoTranscriptTime(adapter);
      // Live "Share video at X:XX" -- reads more naturally than a static
      // "Copy link to current time" label, and doubles as a real-time
      // playhead readout even before anyone clicks it.
      if (linkToCurrentLabel) linkToCurrentLabel.textContent = `Share video at ${formatTime(adapter.currentTime)}`;
    });

    // linkToCurrentBtn's label is now a live timestamp (above), so it can't
    // also be borrowed for "Copied!" text the way it used to be -- a
    // separate fading toast confirms the copy instead. noTranscriptLinkBtn
    // has no live label to protect, so it keeps the simpler swap-the-text
    // behavior unchanged.
    if (linkToCurrentBtn) {
      const toast = document.getElementById('linkToCurrentToast');
      let toastTimer = null;
      linkToCurrentBtn.addEventListener('click', async () => {
        const t = adapter.currentTime;
        const segId = findActiveSegment(t) || null;
        updateUrlParams({ t, line: segId });
        trackEvent('copy_link_to_time');
        try {
          await navigator.clipboard.writeText(window.location.href);
          if (toast) {
            toast.textContent = 'Copied to clipboard';
            toast.classList.add('visible');
            clearTimeout(toastTimer);
            toastTimer = setTimeout(() => toast.classList.remove('visible'), 5000);
          }
        } catch (e) {
          // clipboard API unavailable; URL is already updated in the address bar
        }
      });
    }

    if (noTranscriptLinkBtn) {
      const label = noTranscriptLinkBtn.querySelector('.cassette-label');
      const defaultText = label.textContent;
      noTranscriptLinkBtn.addEventListener('click', async () => {
        const t = adapter.currentTime;
        const segId = findActiveSegment(t) || null;
        updateUrlParams({ t, line: segId });
        trackEvent('copy_link_to_time');
        try {
          await navigator.clipboard.writeText(window.location.href);
          label.textContent = 'Copied!';
          setTimeout(() => { label.textContent = defaultText; }, 1500);
        } catch (e) {
          // clipboard API unavailable; URL is already updated in the address bar
        }
      });
    }

    // Reflects the initial position immediately (deep-linked or not),
    // rather than waiting for the first timeupdate -- matters most for
    // YouTube, where timeupdate is only polled while actually playing, so
    // a paused/autoplay-blocked load would otherwise show a stale "0:00".
    updateNoTranscriptTime(adapter);
    if (linkToCurrentLabel) linkToCurrentLabel.textContent = `Share video at ${formatTime(adapter.currentTime)}`;
  }

  const toggleBtn = document.getElementById('toggleAutoScrollBtn');
  const stateSpan = document.getElementById('autoScrollState');
  toggleBtn.addEventListener('click', () => {
    autoScrollEnabled = !autoScrollEnabled;
    stateSpan.textContent = autoScrollEnabled ? 'On' : 'Off';
  });

  // Deep-linking to an exact moment is this app's primary goal -- the
  // transcript is a nice-to-have -- so jumping to a timestamp must work
  // even when there's no transcript to click a line in.
  const seekForm = document.getElementById('seekForm');
  const seekInput = document.getElementById('seekInput');
  seekForm.addEventListener('submit', (e) => {
    e.preventDefault();
    const t = parseTimeInput(seekInput.value);
    if (t === null) {
      seekInput.setCustomValidity('Enter a time like 1:23:45, 12:34, or seconds');
      seekInput.reportValidity();
      return;
    }
    seekInput.setCustomValidity('');
    adapter.currentTime = t;
    const segId = findActiveSegment(t);
    if (segId) highlightSegment(segId, true);
    updateUrlParams({ t, line: segId || null });
  });
}

function parseTimeInput(raw) {
  const value = (raw || '').trim();
  if (!value) return null;
  if (/^\d+$/.test(value)) return Number(value);
  const parts = value.split(':').map((p) => p.trim());
  if (parts.length < 2 || parts.length > 3 || parts.some((p) => !/^\d+$/.test(p))) return null;
  const nums = parts.map(Number);
  let seconds = 0;
  for (const n of nums) seconds = seconds * 60 + n;
  return seconds;
}

function renderCalendarPage(data) {
  const statusEl = document.getElementById('statusMessage');
  const metaEl = document.getElementById('meta');
  document.getElementById('pageTitle').textContent = 'This is a calendar, not a meeting | Red Tape Recordings';
  statusEl.textContent = '';
  metaEl.innerHTML = `<h1>This looks like a calendar page</h1>` +
    `<p>${escapeHtml(data.message || 'This URL lists multiple meetings rather than pointing to one specific meeting.')}` +
    ` Pick a meeting below, or paste a link to a specific meeting instead.</p>`;

  const candidates = data.candidates || [];
  const section = document.getElementById('transcriptSection');
  section.hidden = false;
  document.getElementById('transcriptWarnings').innerHTML = '';
  const list = document.getElementById('transcriptList');
  document.querySelector('#transcriptSection h2').textContent = 'Meetings found on this page';

  if (!candidates.length) {
    list.innerHTML = '<p>No individual meeting links could be found on this page.</p>';
    return;
  }

  // Carry this listing page's own known context forward to whichever
  // candidate gets picked -- otherwise it's gone the moment the next
  // request is just a bare single-video URL with no memory of where it
  // came from (real, confirmed-live gap: a CivicPlus tenant's own
  // subdomain already disambiguates its jurisdiction, e.g.
  // "Westminster, MD", but the picked YouTube video's own channel name
  // alone can't -- "Westminster" is real in five different states -- see
  // BACKLOG_DONE.md's 2026-08-27 CivicPlus entries). jurisdiction_hint is
  // page-level (data.jurisdiction_hint, same for every candidate);
  // title_hint/date_hint are per-candidate, straight from this listing
  // page's own row.
  const jurisdictionHintParam = data.jurisdiction_hint
    ? `&jurisdiction_hint=${encodeURIComponent(data.jurisdiction_hint)}`
    : '';
  list.innerHTML = candidates.map((c) => {
    const titleHintParam = c.title ? `&title_hint=${encodeURIComponent(c.title)}` : '';
    const dateHintParam = c.date ? `&date_hint=${encodeURIComponent(c.date)}` : '';
    const href = `/meeting?url=${encodeURIComponent(c.url)}${jurisdictionHintParam}${titleHintParam}${dateHintParam}`;
    return `<div class="calendar-candidate"><a href="${href}">${escapeHtml(c.title || 'Untitled meeting')}</a>` +
      (c.date ? ` <span class="calendar-candidate-date">${escapeHtml(c.date)}</span>` : '') +
      `</div>`;
  }).join('');
}

async function init() {
  const statusEl = document.getElementById('statusMessage');
  const metaEl = document.getElementById('meta');

  if (!sourceUrl) {
    statusEl.textContent = 'No meeting URL provided.';
    return;
  }

  wireTranscriptExport();
  wireReportProblemForm();
  wireTranscribeForm();
  wireNoTranscriptManualLink();
  // shared_static/meeting_tools.js: find bar, theater mode, player resize.
  initMeetingTools();

  statusEl.innerHTML = '<span class="status-loading">' +
    `<span class="cassette-reel spinning">${CASSETTE_REEL_SVG}</span>` +
    `<span class="cassette-reel spinning">${CASSETTE_REEL_SVG}</span>` +
    '<span>Please wait while we fetch the video and transcript from the government page. This usually takes less than 20 seconds.</span>' +
    '</span>';

  let data;
  try {
    const res = await fetch('/api/resolve', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        url: sourceUrl,
        jurisdiction_hint: jurisdictionHint,
        title_hint: titleHint,
        date_hint: dateHint,
      }),
    });
    data = await res.json();
  } catch (e) {
    statusEl.textContent = `Failed to reach the resolver: ${e}`;
    return;
  }

  // This meeting already has a permanent Archive page -- send the browser
  // there instead of rendering here, preserving any deep-link params so a
  // shared /meeting?...&t=630&line=seg-4 link still lands on the right
  // moment. .replace() (not .href) so this transient page doesn't sit in
  // back-history between the referrer and the permanent page.
  if (data.redirect_url) {
    // No data.platform here -- the redirect response never carries it
    // (see app/main.py's archive_redirect branch). Status alone is still
    // useful signal (WO-9): this is a real resolve outcome distinct from
    // a fresh success, and the UTM params riding along in `params` below
    // survive into the redirect target unchanged, so attribution isn't
    // lost even without a platform value here.
    trackEvent('resolve_result', { status: 'redirect' });
    const params = getQueryParams();
    params.delete('url');
    const target = params.toString() ? `${data.redirect_url}?${params.toString()}` : data.redirect_url;
    window.location.replace(target);
    return;
  }

  if (data.error === 'calendar_page') {
    trackEvent('resolve_result', { status: 'calendar_page', platform: data.platform });
    renderCalendarPage(data);
    return;
  }

  if (data.error) {
    // Keep params low-cardinality (WO-9) -- data.error itself (a small
    // fixed set: blocked_url/unsupported_platform/resolve_failed) is the
    // status, never data.message (free text, could be anything).
    trackEvent('resolve_result', { status: data.error, platform: data.platform });
    statusEl.textContent = data.message || 'This meeting could not be resolved.';
    // Still worth letting someone report this -- "it wouldn't resolve at
    // all" is itself a useful signal, arguably more so than a report on a
    // meeting that resolved fine.
    document.getElementById('reportProblemToggleWrap').hidden = false;
    return;
  }

  trackEvent('resolve_result', { status: 'success', platform: data.platform });
  statusEl.textContent = '';
  currentMeetingTitle = data.title || 'meeting';
  document.getElementById('reportProblemToggleWrap').hidden = false;
  document.getElementById('transcribeToggleWrap').hidden = false;
  // Viebit serves many jurisdictions. Only its confirmed Council tenant
  // should show the New York City Council project link.
  let isNycCouncilVideo = false;
  try {
    isNycCouncilVideo = new URL(data.video_url).hostname === 'councilnyc.viebit.com';
  } catch (_) {
    // A missing or invalid video URL cannot identify a Council meeting.
  }
  document.getElementById('nycCrosslink').hidden = !isNycCouncilVideo;
  document.getElementById('pageTitle').textContent = `${data.title || 'Meeting'} | Red Tape Recordings`;

  // Not data.platform === 'unknown' -- a best-effort result that delegated
  // to YouTubeAssetFinder carries platform: "youtube" (that finder's own
  // identity, unchanged regardless of caller), which is actually the most
  // common real outcome here. best_effort is the backend's real signal for
  // "nothing on this page is guaranteed" -- see ResolvedMeeting's own
  // docstring.
  const bestEffort = !!data.best_effort;
  // WO-136: no player adapter is ever created for this page (see
  // initVideo()'s own check above) -- used below to keep the
  // no-transcript block from claiming a live playhead it doesn't have.
  // Same for a Google Drive file (WO-2083).
  const videoEmbeddingDisabled = !!driveViewUrl(data.video_url)
    || (data.video_warnings || []).includes(EMBEDDING_DISABLED_VIDEO_WARNING);

  metaEl.innerHTML = `<h1>${escapeHtml(data.title || 'Meeting')}</h1>` +
    `<p class="source-link"><a href="${escapeHtml(data.source_url)}" target="_blank" rel="noopener noreferrer">View original source &#8599;</a></p>` +
    (bestEffort ? `<p>This government website isn't supported yet, so we're going to try our best.</p>` : '') +
    `<p>${escapeHtml(formatJurisdictionDisplay(data.jurisdiction) || '')}${data.date ? ' &middot; ' + escapeHtml(data.date) : ''}</p>`;

  if (bestEffort) {
    renderBestEffortVideoPointer(data);
  } else {
    // #videoError (inside #videoSection, below the player) is where this
    // rendered when a video exists -- kept exactly as-is for that case. But
    // #videoSection gets hidden entirely when there's no video_url (initVideo()
    // below), which previously took this message down with it even though it
    // exists specifically to explain *why* there's no video -- #videoWarnings
    // (a sibling, always independently visible) is only for that no-video
    // case. #videoError itself stays reserved as before for genuine native-
    // <video>/HLS playback failures on top of that, a narrower case set later
    // by initVideo() where a video legitimately exists but failed to load.
    let videoWarnings = data.video_warnings || [];
    if (playableVideoParts(data).length) {
      // swagit.py's WO-79 warning says only the first clip plays. With the
      // multi-part player that stops being true, so it isn't shown.
      videoWarnings = videoWarnings.filter((w) => !String(w).startsWith('This meeting is split into '));
    }
    if (videoWarnings.length) {
      const target = document.getElementById(data.video_url ? 'videoError' : 'videoWarnings');
      renderWarnings(target, videoWarnings);
    }
  }

  const agendaItems = data.agenda_items || [];
  if (bestEffort) {
    // Always shown for a best-effort result, even with nothing found --
    // an honest "[No agenda found]" beats silently omitting the heading.
    document.getElementById('agendaSection').hidden = false;
    renderSourceGuess('agendaGuess', 'We think we found an agenda here: ', data.agenda_link, '[No agenda found]');
    if (agendaItems.length) renderAgenda(agendaItems, Boolean(data.video_url));
  } else if (agendaItems.length || data.agenda_link) {
    // WO-1984: a confirmed agenda link sits beside the heading, small,
    // like "View original source" under the title. It used to be dropped
    // here entirely unless the result was best-effort.
    document.getElementById('agendaSection').hidden = false;
    if (data.agenda_link) {
      const linkEl = document.getElementById('agendaSourceLink');
      linkEl.querySelector('a').href = data.agenda_link;
      linkEl.hidden = false;
    }
    if (agendaItems.length) {
      renderAgenda(agendaItems, Boolean(data.video_url));
    } else {
      document.getElementById('agendaList').hidden = true;
    }
  }

  const transcriptWarnings = data.transcript_warnings || [];
  segments = data.segments || [];
  // shared_static/meeting_tools.js: one find bar over the agenda and the
  // transcript, shown once either has lines to search.
  if (segments.length || agendaItems.length) {
    document.getElementById('transcriptSearch').hidden = false;
  }
  if (segments.length) {
    document.getElementById('transcriptSection').hidden = false;
    renderWarnings(document.getElementById('transcriptWarnings'), transcriptWarnings);
    setupTranscriptLanguagePicker(data.transcript_language, segments, data.alternate_transcripts || []);
    renderTranscript(segments);
  } else if (transcriptWarnings.length || data.video_url) {
    // WO-1110: a playable video with no transcript AND no warning used to
    // leave this whole column empty (Pierre SD's TelVue meetings,
    // 2026-09-26: no caption track listed at all, so the adapter wrote no
    // warning). The archived page already shows this panel regardless;
    // the live page now does too whenever there is a video to link into.
    document.getElementById('transcriptMissing').hidden = false;
    if (bestEffort) {
      // No live playhead to honestly show here -- deep-link reliability
      // isn't confirmed on an unsupported platform, and there may be no
      // video at all to track in the first place. Let the reader type
      // the moment they want instead of implying we're tracking one.
      document.getElementById('noTranscriptLive').hidden = true;
      document.getElementById('noTranscriptManual').hidden = false;
    } else {
      renderWarnings(document.getElementById('transcriptMissingWarnings'), transcriptWarnings);
      if (videoEmbeddingDisabled) {
        // Same "no live playhead" problem as the best-effort case above,
        // a different reason (WO-136): initVideo() never creates a player
        // adapter for a dead YouTube embed either, so #noTranscriptTime
        // would sit frozen at 0:00 and "Copy link to this moment" would
        // have no click handler at all (both only ever wired from a real
        // adapter's onReady, via wireSharedControls()).
        document.getElementById('noTranscriptLive').hidden = true;
        document.getElementById('noTranscriptManual').hidden = false;
      }
    }
  }

  initVideo(data.video_url, data.video_format, data.video_warnings, playableVideoParts(data));
}

// The best-effort page's video line: a plain, tentative "here's what we
// think we found" instead of a declarative warning box -- nothing here is
// confirmed on a platform we don't actually support, so the framing
// shouldn't imply otherwise. Three real outcomes, in the order the backend
// produces them (generic_fallback.py's video tiers):
//
//   1. A real playable video (`video_url`) -> render NOTHING here. The
//      player itself is already the answer, and #videoSourceGuess sits
//      directly ABOVE #videoSection in meeting.html, so a "we think the
//      video is here: <url>" line just pushed the working player down the
//      page to restate it. Worse, that URL is never a page a human would
//      want: every real case is a machine artifact -- a Vimeo embed shell
//      (`player.vimeo.com/video/1152708575?h=db9859a2aa`, Sebastopol CA),
//      a YouTube embed shell (`youtube.com/embed/Awrb74sMXyM`, Tarrant
//      County TX), or a raw CDN media file
//      (`otv.ocfl.net/.../BCC071626AA.mp4`, Orange County FL). All three
//      confirmed live 2026-08-22 (WO-43). The link a reader actually wants
//      -- the city's own page -- is already rendered above as "View
//      original source", from `data.source_url`, which
//      generic_fallback.py's `_try_delegate_to_known_platform()`
//      deliberately resets back to the city page after delegating.
//   2. Nothing playable, but a pointer to where the video probably lives
//      (`video_link`) -> the two-tier pointer below. This one genuinely
//      carries information the page has nowhere else, and its URL IS a
//      human page (confirmed live on Birmingham MI:
//      `vimeo.com/showcase/11598114/embed`).
//   3. Neither -> the honest "No video was found for this meeting." line.
function renderBestEffortVideoPointer(data) {
  // Case 1 -- see above. Deliberately not `renderSourceGuess(...)`: the
  // absence of a line is the fix, not a shorter line.
  if (data.video_url) return;

  if (data.video_link) {
    // Two confidence tiers with distinct copy (the user's own framing,
    // 2026-08-14): a recognized video host gets a confident line, a loose
    // video-shaped guess gets a cautionary one. Never fed to initVideo()
    // -- a page URL in the player breaks the native <video> path silently.
    let host = '';
    try { host = new URL(data.video_link).hostname.replace(/^www\./, ''); } catch (e) { /* leave blank */ }
    const suffix = data.video_link_recognized
      ? ` — we recognize ${host} as a regular video host, but can't embed it here yet.`
      : ` — but we don't recognize ${host} as a supported video host, so proceed with caution.`;
    const el = document.getElementById('videoLinkGuess');
    el.innerHTML = escapeHtml('We think the video is here: ')
      + `<a href="${escapeHtml(data.video_link)}" target="_blank" rel="noopener noreferrer">${escapeHtml(data.video_link)}</a>`
      + escapeHtml(suffix);
    el.hidden = false;
    return;
  }

  // Case 3 -- deliberately its own sentence, not renderSourceGuess() with a
  // '[No video found]' fallback: that reused the "We think the video is
  // here: " label from case 2 and produced one broken-sounding line
  // ("We think the video is here: [No video found]") -- there's nothing to
  // point at here, so don't frame it as a pointer.
  const el = document.getElementById('videoSourceGuess');
  el.textContent = 'No video was found for this meeting.';
  el.hidden = false;
}

// Renders "<label><a>url</a>" or "<label>[fallback]" into #<id> -- the
// shared shape behind both the video and agenda "we think we found this"
// lines on a best-effort result page.
function renderSourceGuess(id, label, url, fallbackText) {
  const el = document.getElementById(id);
  el.innerHTML = escapeHtml(label) + (url
    ? `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(url)}</a>`
    : escapeHtml(fallbackText));
  el.hidden = false;
}

// The live-tracking "Copy link to this moment" (wireSharedControls, wired
// only when a real video adapter exists) has a manual-entry counterpart
// for best-effort results, wired unconditionally here since it must work
// even when no video was found at all (no adapter to read a time from).
function wireNoTranscriptManualLink() {
  const btn = document.getElementById('noTranscriptManualLinkBtn');
  const input = document.getElementById('noTranscriptManualInput');
  if (!btn || !input) return;
  const label = btn.querySelector('.cassette-label');
  const defaultText = label.textContent;
  btn.addEventListener('click', async () => {
    const t = parseTimeInput(input.value);
    if (t === null) {
      input.setCustomValidity('Enter a time like 1:23:45, 12:34, or seconds');
      input.reportValidity();
      return;
    }
    input.setCustomValidity('');
    updateUrlParams({ t, line: null });
    trackEvent('copy_link_to_time');
    try {
      await navigator.clipboard.writeText(window.location.href);
      label.textContent = 'Copied!';
      setTimeout(() => { label.textContent = defaultText; }, 1500);
    } catch (e) {
      // clipboard API unavailable; URL is already updated in the address bar
    }
  });
}

// Some warning messages (video, agenda, or transcript) mention requesting a
// transcript from the audio -- makes that phrase itself a real trigger for
// the same "Request Transcript from Audio" action, instead of leaving it as
// dead text next to a button elsewhere on the page the reader has to go
// find themselves.
const _TRANSCRIBE_PHRASE_RE = /request a transcript from the audio/i;

function renderWarnings(container, warnings) {
  const block = (tag, cls, items) => (items.length
    ? `<${tag} class="${cls}">` + items.map(linkifyWarning).map((html) => html.replace(
      _TRANSCRIBE_PHRASE_RE,
      (match) => `<button type="button" class="transcribe-inline-trigger">${match}</button>`
    )).join('<br>') + `</${tag}>`
    : '');
  // Same two looks as the Archive's render_warnings_html().
  container.innerHTML = block('div', 'caution-note', warnings.filter(isCautionWarning))
    + block('p', 'source-note', warnings.filter((w) => !isCautionWarning(w)));
  container.hidden = false;
  container.querySelectorAll('.transcribe-inline-trigger').forEach((btn) => {
    btn.addEventListener('click', () => document.getElementById('transcribeToggle').click());
  });
}

init();
