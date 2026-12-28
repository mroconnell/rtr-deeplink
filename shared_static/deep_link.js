// Shared t/line/version deep-link mechanics for both the resolver's
// ephemeral /meeting page (app/static/player.js) and the Archive's
// permanent /m/{slug} page (archive/static/meeting_page.js). Extracted
// 2026-08-08 -- previously duplicated verbatim in both files, kept in
// sync only by a comment, a real risk given a past fix (t/line seek
// precedence) already had to land in both places by hand. New
// precedent for this repo: served from its own top-level shared_static/
// directory, mounted by *both* app/main.py and archive/main.py at
// /shared-static (see each file's mount call) -- one file on disk, two
// independent StaticFiles mounts, so either service can serve it
// whether reached directly or through the resolver's reverse proxy.
// Must load before player.js / meeting_page.js, which both call these
// functions but no longer define them.

let segments = [];
// Toggled by the "Auto-scroll: On/Off" button (#toggleAutoScrollBtn) on
// both meeting pages. Off by default (Ryan, 2026-10-16): following the
// playhead moved the page under a reader who had not asked for it. It
// gates only the continuous "follow along" scroll; a deliberate jump (a
// deep link, "Go to time") still scrolls -- see highlightSegment().
let autoScrollEnabled = false;

function getQueryParams() {
  return new URLSearchParams(window.location.search);
}

function getDeepLinkTime() {
  const t = getQueryParams().get('t');
  return t !== null ? Number(t) : null;
}

// Builds playerVars for a YouTube IFrame Player embed, folding in the
// current deep-link time (if any) as `start` -- shared by player.js's and
// meeting_page.js's initYouTubeVideo(), previously duplicated logic in
// both. Real bug confirmed live 2026-08-10: a Minneapolis LIMS/YouTube
// meeting's `t=` deep link silently landed at 0:00 instead of the
// requested moment, because the player was only ever cued at 0 by the
// plain videoId constructor call, and a seekTo() issued right after
// onReady (applyDeepLink()'s job, still needed for the line-only case and
// for highlighting) doesn't reliably stick before any buffering/user
// interaction has happened -- a well-known YouTube IFrame API race.
// `start` makes YouTube treat the requested position as part of the
// initial load itself, which is reliable even before the player has been
// touched.
function buildYouTubePlayerVars(baseVars) {
  const playerVars = Object.assign({}, baseVars);
  const deepLinkTime = getDeepLinkTime();
  if (deepLinkTime !== null) playerVars.start = Math.max(0, Math.floor(deepLinkTime));
  return playerVars;
}

function getDeepLinkLine() {
  const raw = getQueryParams().get('line');
  if (!raw) return null;
  if (/^seg-\d+$/.test(raw)) return raw;
  if (/^\d+$/.test(raw)) return `seg-${raw}`;
  return null;
}

// Only ever meaningful on the Archive's permanent page (a TranscriptVersion
// id) -- the resolver's ephemeral page has no version concept, so this is
// always null there, which applyDeepLink() below treats as "no version
// info available, trust `line` as-is" rather than a mismatch.
function getDeepLinkVersion() {
  return getQueryParams().get('version');
}

function updateUrlParams({ t = null, line = null }) {
  const params = getQueryParams();
  if (t !== null) params.set('t', String(Math.floor(t)));
  if (line !== null) params.set('line', line);
  // document.body.dataset.versionId is set server-side by the Archive's
  // meeting_page.html (from active_version.id) -- absent on the resolver's
  // meeting.html, so `params.set` is simply skipped there. Automatic on
  // every call site rather than something each caller has to remember to
  // pass, so a future new "copy link" button can't forget it.
  const versionId = document.body.dataset.versionId;
  if (versionId) params.set('version', versionId);
  const newUrl = `${window.location.pathname}?${params.toString()}`;
  window.history.replaceState({}, '', newUrl);
}

function findActiveSegment(currentTime) {
  for (let i = segments.length - 1; i >= 0; i--) {
    if (segments[i].start <= currentTime) return `seg-${i}`;
  }
  return null;
}

function highlightSegment(segId, scrollIntoView, scrollBlock = 'center') {
  document.querySelectorAll('.transcript-segment.playing').forEach((el) => el.classList.remove('playing'));
  const el = document.getElementById(segId);
  if (!el) return;
  el.classList.add('playing');
  if (scrollIntoView) {
    // 'center' (the default) is for deliberate one-time jumps -- a
    // deep-link on page load, a "Go to time" submit, a transcript-line
    // click -- where recentering the target is exactly what was asked
    // for. The continuous timeupdate-driven "follow along as it plays"
    // callers pass 'nearest' instead: a real no-op when the active line
    // is already visible (per the scrollIntoView spec), so it stops
    // firing a forceful re-center on every tick and only moves the page
    // when the line has genuinely scrolled out of view. Real complaint
    // (2026-08-08): 'center' on every tick made the page jerk down to
    // the transcript continuously during normal playback, even when the
    // reader had deliberately scrolled elsewhere to read the agenda.
    // The auto-scroll toggle is checked by those 'nearest' callers
    // themselves, not here, so a deep link still scrolls with it off.
    el.scrollIntoView({ behavior: 'smooth', block: scrollBlock });
  }
}

function getOffsetSeconds() {
  return 0; // reserved for future offset calibration, per rtr-transcripts PDR
}

function applyDeepLink(video) {
  const line = getDeepLinkLine();
  const t = getDeepLinkTime();
  const linkVersion = getDeepLinkVersion();
  const currentVersion = document.body.dataset.versionId || null;

  // A `line` (raw segment index) is only trustworthy against the exact
  // TranscriptVersion it was generated from -- if that version was later
  // replaced, index N could now point at a completely different line (see
  // BACKLOG.md's deep-link versioning entry). No version info on either
  // side (an old link generated before this fix, or the resolver's page,
  // which has no version concept at all) is treated as trusting `line` --
  // only an explicit mismatch between the URL's version and the page's
  // current one triggers the time-proximity fallback below.
  const lineTrustworthy = !!line && (!linkVersion || !currentVersion || linkVersion === currentVersion);

  // `t` (exact seconds) always wins for the actual seek position -- `line`
  // only decides which row to highlight. Previously `line`, when present,
  // seeked to that segment's *start* and silently discarded a more precise
  // `t` in the same URL -- see BACKLOG_DONE.md for that fix's history.
  if (t !== null) {
    video.currentTime = t;
    // findActiveSegment(t) is the time-proximity fallback: the segment
    // whose own start is closest at-or-before `t`, used both when `line`
    // is untrustworthy and when it's simply absent.
    const segId = lineTrustworthy ? line : findActiveSegment(t);
    if (segId) highlightSegment(segId, true);
    return;
  }
  if (line && lineTrustworthy) {
    const el = document.getElementById(line);
    if (el) {
      const start = Number(el.dataset.start || '0');
      video.currentTime = Math.max(0, start - getOffsetSeconds());
      highlightSegment(line, true);
    }
  }
  // `line` present, untrustworthy, and no `t` to fall back on: nothing
  // reliable to seek to (no time-proximity target without a real `t`) --
  // leave playback at its default start rather than jumping to a possibly
  // wrong old index.
}

// Moved here from player.js (2026-08-10) -- meeting_page.js needed the same
// safe-linkify behavior for /api/transcription/check-feasibility's message
// (a real bug: a delegated-YouTube meeting's copy now includes a real
// clickable watch-on-YouTube link, previously rendered as inert plain text
// via .textContent), so this belongs here rather than being duplicated a
// second time.
function escapeHtml(text) {
  const div = document.createElement('div');
  div.textContent = text || '';
  return div.innerHTML;
}

// Warning/status messages are plain server-generated text, but some (e.g. a
// Granicus agenda fallback link, or the YouTube-delegated unreadable-media
// message) include a bare URL meant to be clickable -- escape first for
// safety, then linkify on the escaped text so this never introduces raw
// HTML from message content itself.
function linkifyWarning(text) {
  return escapeHtml(text).replace(
    /(https?:\/\/[^\s<]+)/g,
    '<a href="$1" target="_blank" rel="noopener noreferrer">$1</a>'
  );
}

// Warnings that say "do not fully trust what you are reading or watching".
// They get the amber caution box; every other warning is a plain source
// note. Mirrors CAUTION_MARKERS in archive/utils/render_warnings.py --
// tests/test_render_warnings.py fails if the two lists differ.
const CAUTION_MARKERS = [
  'looks garbled at the source',
  'hallucinated by the transcription model',
  'near-empty at the source',
  '36,000 lines, a known limit',
  'the transcription was interrupted',
  'may end before the meeting did',
  'double-check it is the meeting you expected',
  'treat it as best-effort, not confirmed',
];

function isCautionWarning(text) {
  return CAUTION_MARKERS.some((marker) => String(text).includes(marker));
}
