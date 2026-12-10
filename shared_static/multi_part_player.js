// A meeting recorded as several video files, played in order by one
// <video> element. Shared by the Archive's permanent page
// (archive/static/meeting_page.js, parts from MeetingPage.video_parts) and
// the resolver's own page (app/static/player.js, parts from
// ResolvedMeeting.video_segments). Load it before either page script.
//
// Each page script defines speedLadder() (the shared speed ladder,
// optional); this file calls it when it exists.
//
// The adapter
// speaks MEETING time, the same clock as the transcript: reading
// currentTime adds the playing file's start, and setting it loads
// whichever file holds that moment. So deep links, transcript clicks and
// "Share video at" work past the first file with no other change.
function isHlsUrl(url, pageFormat) {
  if (/\.m3u8(\?|#|$)/i.test(url)) return true;
  if (/\.(mp4|m4v|mov|webm|mp3|m4a|wav)(\?|#|$)/i.test(url)) return false;
  return pageFormat === 'm3u8';
}

// hls.js wherever the browser has Media Source Extensions, the same rule
// as both pages' one-file player (initNativeVideo()). Recent Chrome also
// plays HLS natively, but its native player fetches a playlist's first
// segments before seeking, which is what made a late link slow; hls.js
// starts loading at the offset (startLoad). Native HLS only where hls.js
// can't run (iPhone Safari).
function useHlsJs() {
  return !!(window.Hls && Hls.isSupported());
}

// A file's length in seconds, read from its metadata only (no media
// download beyond the header / playlist). Rejects after `timeoutMs`.
function probeMediaDuration(url, pageFormat, timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    let done = false;
    let hls = null;
    const probe = document.createElement('video');
    probe.preload = 'metadata';
    probe.muted = true;
    const finish = (duration, error) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      if (hls) hls.destroy();
      probe.removeAttribute('src');
      probe.load();
      if (error || !Number.isFinite(duration) || duration <= 0) {
        reject(error || new Error(`no duration for ${url}`));
      } else {
        resolve(duration);
      }
    };
    const timer = setTimeout(() => finish(null, new Error(`timed out reading ${url}`)), timeoutMs);
    if (isHlsUrl(url, pageFormat) && useHlsJs()) {
      hls = new Hls({ autoStartLoad: false });
      hls.on(Hls.Events.LEVEL_LOADED, (_evt, data) => finish(data.details.totalduration));
      hls.on(Hls.Events.MANIFEST_PARSED, () => hls.startLoad());
      hls.on(Hls.Events.ERROR, (_evt, data) => { if (data.fatal) finish(null, new Error(data.details)); });
      hls.loadSource(url);
      hls.attachMedia(probe);
    } else {
      probe.addEventListener('loadedmetadata', () => finish(probe.duration));
      probe.addEventListener('error', () => finish(null, new Error(`could not read ${url}`)));
      probe.src = url;
    }
  });
}

// Fills in each part's `start` (meeting seconds where its file begins).
// Stored values are used as they are; when any is missing, every file's
// length is read from its metadata and the starts are added up.
async function resolvePartStarts(parts, pageFormat) {
  if (parts.every((p) => Number.isFinite(p.start))) return parts;
  let cursor = 0;
  const resolved = [];
  for (const part of parts) {
    const duration = Number.isFinite(part.duration) && part.duration > 0
      ? part.duration
      : await probeMediaDuration(part.url, pageFormat);
    resolved.push({ ...part, start: cursor, duration });
    cursor += duration;
  }
  return resolved;
}

function markActivePart(index) {
  document.querySelectorAll('#videoParts .video-part-btn').forEach((btn) => {
    const active = Number(btn.dataset.partIndex) === index;
    btn.classList.toggle('active', active);
    if (active) btn.setAttribute('aria-current', 'true');
    else btn.removeAttribute('aria-current');
  });
}

function createMultiPartAdapter(videoEl, parts, pageFormat, initialTime = 0) {
  let current = 0;
  let hls = null;
  // Seconds into the file being loaded, applied once its metadata
  // arrives. While set, currentTime reports it, so a "Share" press
  // mid-switch never copies a link to the old file's position.
  let pendingOffset = null;

  function partIndexAt(t) {
    let index = 0;
    for (let i = 0; i < parts.length; i += 1) {
      if (t >= parts[i].start) index = i;
    }
    return index;
  }

  // Loads `url` so that the browser fetches from `offset` seconds, not
  // from the start and then again from the seek target. A link into the
  // middle of a long second file used to download that file's opening
  // first (measured live, 2026-12-10: 10-15 s on Broward's Sep 8 page).
  //   - hls.js: hold loading until the playlist is read, then start at
  //     the offset (startLoad(offset)).
  //   - a plain file, or Safari's own HLS: a `#t=` media fragment, which
  //     makes the browser's first request land at the offset.
  function setSource(url, offset) {
    if (isHlsUrl(url, pageFormat) && useHlsJs()) {
      if (!hls) {
        hls = new Hls({ autoStartLoad: false });
        hls.attachMedia(videoEl);
        hls.on(Hls.Events.MANIFEST_PARSED, () => {
          hls.startLoad(pendingOffset !== null && pendingOffset > 0 ? pendingOffset : -1);
        });
      }
      hls.loadSource(url);
    } else {
      if (hls) {
        hls.destroy();
        hls = null;
      }
      videoEl.src = offset > 0 ? `${url}#t=${offset.toFixed(3)}` : url;
    }
  }

  function loadPart(index, offset, resume) {
    current = index;
    pendingOffset = Math.max(0, offset || 0);
    const rate = videoEl.playbackRate;
    const onReady = () => {
      videoEl.removeEventListener('loadedmetadata', onReady);
      if (pendingOffset && Math.abs(videoEl.currentTime - pendingOffset) > 0.5) {
        videoEl.currentTime = pendingOffset;
      }
      pendingOffset = null;
      // Loading a new file resets the speed; keep the reader's choice.
      videoEl.playbackRate = rate;
      if ('preservesPitch' in videoEl) videoEl.preservesPitch = true;
      if (resume) videoEl.play().catch(() => {});
    };
    videoEl.addEventListener('loadedmetadata', onReady);
    setSource(parts[index].url, pendingOffset);
    markActivePart(index);
  }

  videoEl.addEventListener('ended', () => {
    if (current < parts.length - 1) loadPart(current + 1, 0, true);
  });

  const adapter = {
    get currentTime() {
      const offset = pendingOffset !== null ? pendingOffset : videoEl.currentTime;
      return parts[current].start + (offset || 0);
    },
    set currentTime(t) {
      const target = Math.max(0, Number(t) || 0);
      const index = partIndexAt(target);
      const offset = target - parts[index].start;
      if (index !== current) {
        loadPart(index, offset, !videoEl.paused);
      } else if (pendingOffset !== null) {
        pendingOffset = offset;
      } else {
        videoEl.currentTime = offset;
      }
    },
    play: () => videoEl.play(),
    pause: () => videoEl.pause(),
    addEventListener: (evt, handler) => videoEl.addEventListener(evt, handler),
    speedRates: typeof speedLadder === 'function' ? speedLadder() : [],
    get playbackRate() { return videoEl.playbackRate; },
    set playbackRate(rate) {
      videoEl.playbackRate = rate;
      if ('preservesPitch' in videoEl) videoEl.preservesPitch = true;
    },
    get partIndex() { return current; },
  };

  // The Archive page ships this <video> with preload="none" so it doesn't
  // download part 1 before this script picks the right part. Now that the
  // right part is chosen, let the browser load it.
  videoEl.preload = 'auto';
  // Open on the file a deep link points into, so a link to part 2 never
  // starts by loading part 1.
  const start = Math.max(0, Number(initialTime) || 0);
  const first = partIndexAt(start);
  loadPart(first, start - parts[first].start, false);
  return adapter;
}

function wirePartButtons(adapter, parts) {
  document.querySelectorAll('#videoParts .video-part-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      const part = parts[Number(btn.dataset.partIndex)];
      if (part) adapter.currentTime = part.start;
    });
  });
}

// The parts as the page should play them: in the source's own `seq`
// order where there is one, else list order; each address once. Mirrors
// archive/db/crud.py's normalize_video_parts(). [] for fewer than two.
function orderedVideoParts(raw) {
  if (!Array.isArray(raw)) return [];
  const seen = new Set();
  const parts = [];
  raw.forEach((item, index) => {
    if (!item || typeof item.url !== 'string' || !item.url || seen.has(item.url)) return;
    seen.add(item.url);
    parts.push({
      url: item.url,
      title: item.title || null,
      seq: Number.isInteger(item.seq) ? item.seq : null,
      start: Number.isFinite(item.start) ? item.start : null,
      duration: Number.isFinite(item.duration) ? item.duration : null,
      order: index,
    });
  });
  parts.sort((a, b) => (a.seq === null) - (b.seq === null) || (a.seq || 0) - (b.seq || 0) || a.order - b.order);
  return parts.length > 1 ? parts : [];
}

// Builds the "This meeting was recorded in N parts" list into `nav`
// (an empty element) for a page that does not render it on the server.
function renderVideoPartsList(nav, parts) {
  nav.innerHTML = '';
  const label = document.createElement('span');
  label.className = 'video-parts-label';
  label.textContent = `This meeting was recorded in ${parts.length} parts:`;
  const list = document.createElement('ol');
  list.className = 'video-parts-list';
  parts.forEach((part, index) => {
    const item = document.createElement('li');
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'video-part-btn' + (index === 0 ? ' active' : '');
    btn.dataset.partIndex = String(index);
    if (index === 0) btn.setAttribute('aria-current', 'true');
    btn.textContent = `Part ${index + 1}` + (part.title ? `: ${part.title}` : '');
    btn.title = btn.textContent;
    item.appendChild(btn);
    list.appendChild(item);
  });
  nav.appendChild(label);
  nav.appendChild(list);
  nav.hidden = false;
}
