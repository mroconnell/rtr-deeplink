'use strict';

// WO-2083: no browser plays a Google Drive file on our page, so the
// resolver's page (app/static/player.js) links to the file on Drive in place
// of the player. Server-rendered twin: tests/test_drive_player_link.py.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const path = require('path');
const { JSDOM } = require('jsdom');

const read = (...parts) => fs.readFileSync(path.join(__dirname, '..', ...parts), 'utf8');
const ID = '1wTmxlcMak0A3kh5H8Ri06yI3nGtly3HY';
const VIEW = `https://drive.google.com/file/d/${ID}/view`;
const DOWNLOAD = `https://drive.usercontent.google.com/download?id=${ID}&export=download&confirm=t`;

function makePage() {
  const { window } = new JSDOM(
    `<!DOCTYPE html><html><body>
      <div id="meta"></div><div id="statusMessage"></div>
      <div id="videoSection" class="video-section" hidden>
        <div class="toolbar"></div>
        <div id="videoWrapper">
          <video id="meetingVideo"></video>
          <div id="youtubePlayerContainer" class="youtube-player-container" hidden></div>
          <button id="bigPlayButton" hidden></button>
        </div>
        <div class="video-subtoolbar"></div>
      </div>
      <div id="transcriptMissingWarnings"></div>
      <div id="noTranscriptLive"></div><div id="noTranscriptManual"></div>
    </body></html>`,
    { url: 'https://redtaperecordings.com/meeting', runScripts: 'dangerously' }
  );
  window.trackEvent = () => {};
  for (const src of [read('shared_static', 'deep_link.js'), read('app', 'static', 'player.js')]) {
    const s = window.document.createElement('script');
    s.textContent = src;
    window.document.head.appendChild(s);
  }
  return window;
}

test('driveViewUrl reads every file link shape and nothing else', () => {
  const w = makePage();
  for (const url of [DOWNLOAD, `${VIEW}?usp=sharing`, `https://drive.google.com/uc?id=${ID}`]) {
    assert.equal(w.driveViewUrl(url), VIEW);
  }
  for (const url of [
    null, '', 'https://example.gov/a.mp4?id=abc',
    'https://drive.google.com.example.com/file/d/abc/view',
    'https://drive.google.com/drive/folders/1v23fsd63XBvAsuOBrXO_cGyoJ4bLiiPr',
    'https://drive.google.com/uc?id=%22%3E%3Cscript%3E',
  ]) {
    assert.equal(w.driveViewUrl(url), null);
  }
});

test('a Drive file shows the link, no player and no dead controls', () => {
  const w = makePage();
  const doc = w.document;
  w.initVideo(DOWNLOAD, 'wav', []);
  const link = doc.querySelector('#youtubePlayerContainer a');
  assert.equal(link.href, VIEW);
  assert.match(link.textContent, /Open on Google Drive/);
  assert.equal(doc.getElementById('meetingVideo').hidden, true);
  assert.equal(doc.getElementById('meetingVideo').getAttribute('src'), null);
  for (const sel of ['.toolbar', '.video-subtoolbar', '#noTranscriptLive', '#noTranscriptManual']) {
    assert.equal(doc.querySelector(sel).style.display, 'none');
  }
  assert.match(doc.getElementById('transcriptMissingWarnings').textContent, /No transcript available/);
});

test('the two pages use the same note', () => {
  const note = /note\.textContent = "([^"]*Google Drive[^"]*)"/;
  const [, inJs] = note.exec(read('app', 'static', 'player.js'));
  assert.ok(read('archive', 'templates', 'meeting_page.html').includes(inJs));
});
