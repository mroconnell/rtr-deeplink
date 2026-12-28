import html
import re

# Mirrors shared_static/deep_link.js's escapeHtml()/linkifyWarning() plus
# app/static/player.js's renderWarnings() phrase-button behavior -- the
# Archive's own warnings (transcript_warnings, and video_warnings as of
# 2026-08-10, see BACKLOG_DONE.md) are rendered server-side via Jinja2,
# not client-side JS, so they need their own equivalent rather than
# reusing the JS version directly. Kept in sync by hand, same convention
# as every other shared-shape-but-different-runtime pair in this repo.
_URL_RE = re.compile(r"(https?://[^\s<]+)")
_TRANSCRIBE_PHRASE_RE = re.compile(
    r"request a transcript from the audio", re.IGNORECASE
)


# Warnings that say "do not fully trust what you are reading or watching".
# They get the amber caution box. Every other warning just reports what the
# source does or doesn't publish, and is a plain source note. Must cover
# every crud._NOT_GOOD_MARKERS entry, and must equal CAUTION_MARKERS in
# shared_static/deep_link.js; tests/test_render_warnings.py checks both.
CAUTION_MARKERS = (
    "looks garbled at the source",
    "hallucinated by the transcription model",
    "near-empty at the source",
    "36,000 lines, a known limit",
    "the transcription was interrupted",
    "may end before the meeting did",
    "double-check it is the meeting you expected",
    "treat it as best-effort, not confirmed",
)


def is_caution_warning(warning: str) -> bool:
    return any(marker in warning for marker in CAUTION_MARKERS)


def render_warnings_html(warnings: list) -> str:
    """Turns a list of plain warning strings into safe, joined HTML --
    escapes first (warnings are server-generated, not user-submitted, but
    escaped anyway on the same "never trust it" principle the JS side
    already applies), then linkifies bare URLs, then makes the
    standardized "request a transcript from the audio" phrase (see
    generic_fallback.py and friends) a real clickable button --
    archive/static/meeting_page.js wires up `.transcribe-inline-trigger`
    clicks on page load for this exact markup, the same action
    #transcribeToggle's own click handler performs.

    Quality warnings come first in a `.caution-note` box, the rest follow in
    a `.source-note` (both styled in shared_static/meeting_tools.css).

    Returns a plain str, already escaped -- the caller must render it
    with Jinja2's `|safe` (or the `warnings_html` filter registered in
    archive/main.py, which does exactly that) since this function does
    its own escaping internally; passing it back through Jinja2's
    autoescape would double-escape it.
    """
    caution = [w for w in warnings if is_caution_warning(w)]
    notes = [w for w in warnings if not is_caution_warning(w)]
    html_out = ""
    if caution:
        html_out += f'<div class="caution-note">{_render_lines(caution)}</div>'
    if notes:
        html_out += f'<p class="source-note">{_render_lines(notes)}</p>'
    return html_out


def _render_lines(warnings: list) -> str:
    linked = [
        _URL_RE.sub(
            r'<a href="\1" target="_blank" rel="noopener noreferrer">\1</a>',
            html.escape(warning),
        )
        for warning in warnings
    ]
    with_buttons = [
        _TRANSCRIBE_PHRASE_RE.sub(
            lambda m: (
                f'<button type="button" class="transcribe-inline-trigger">{m.group(0)}</button>'
            ),
            line,
        )
        for line in linked
    ]
    return "<br>".join(with_buttons)
