"""The hands. Playwright, wrapped so the rest of Dejo never touches it directly.

Three things here matter more than the rest:

1. **A snapshot is a short list of controls, not the page HTML.** Handing a host AI 200 kB
   of markup is exactly the cost Dejo exists to remove. `snapshot()` returns the handful
   of things you can actually act on, with four different ways to find each one.

2. **There are two browser modes, and the difference is deliberate.**

   *Profile mode* (the default in real use) keeps one Chrome profile at
   `~/.dejo/browser-profile`, so you stay signed in between runs exactly as you do in
   your own browser. Some logins — Google, Microsoft, anything with a one-time code —
   cannot be automated at all, and should not be: you sign in once by hand and the session
   is kept.

   *Clean mode* (`profile=None`) throws the browser away every time. Tests use it, and so
   does any demo where the login itself must be shown happening rather than assumed.

3. **Being signed in is not the same as remembering.** The profile holds who you are. Sibyl
   memory holds what Dejo knows about a site. Delete the memory and Dejo is still logged
   in, but has no idea what to click and has to explore again — the deletion test is
   untouched by any of this.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator as PWLocator
from playwright.sync_api import Page, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from . import emulation
from . import snapshot as aria
from .home import HOME, PROFILE_OWNER, setting, switched_on
from .locks import ProfileHeld, ProfileLock
from .models import ENTER_FRAME, Locator
from .popups import PRESS_ESCAPE
from .snapshot import Element, Snapshot
from .waits import DEFAULT_WAIT_MS, LOCATOR_WAIT_MS, QUIET_WAIT_MS

# Nothing is granted unless a caller asks for it. A site that wants notifications or
# your location puts a prompt over the page, and a prompt over the page blocks the run.
# Denying is silent, and silence is what an unattended agent needs.
NO_PERMISSIONS: list[str] = []

# Granting geolocation without also setting a position makes the site wait forever for a
# fix that never arrives, so the two always travel together.
GEOLOCATION = "geolocation"

# How many console errors and failed requests to keep per page. Enough to explain a
# failure, small enough that a long-running session does not grow without limit.
MAX_DIAGNOSTICS = 50

# Requests at or above this status are worth reporting. A dashboard that stays empty is
# usually one failed request rather than a missing element.
FAILED_STATUS = 400

# The real Chrome on this machine, not Playwright's bundled Chromium. Sites that gate
# sign-in — Google above all — treat Chromium as suspicious no matter how it behaves.
REAL_CHROME = "chrome"
BUNDLED = "chromium"

# Playwright says this, and only this, when the browser is not installed. Every other
# failure is a different problem and must not be mistaken for it.
NOT_INSTALLED = "is not found"

# What a machine with no screen says when asked for a visible window. A server reached
# over SSH is the ordinary case here, not an exotic one, and the raw Playwright error
# tells a person nothing about what to do instead.
NO_SCREEN_TELLS = ("xserver", "missing x server", "$display")

# How a captcha announces itself. Matched against the page, not guessed at from a failure:
# a step that fails because a human check appeared is not drift, and asking an AI to
# repair its way past one wastes a run and teaches the trail nonsense.
CAPTCHA_MARKERS = (
    "iframe[src*='recaptcha']",
    "iframe[src*='hcaptcha']",
    "iframe[src*='challenges.cloudflare.com']",
    "iframe[title*='captcha' i]",
    ".g-recaptcha",
    ".h-captcha",
    ".cf-turnstile",
    "#challenge-running",
)
# A captcha widget that asks nothing of anyone: reCAPTCHA's invisible badge, which says so
# in its address and sits pinned half off the corner of the window. pulsemcp.com's search
# results had loaded under one, and Dejo stopped on "a captcha is in the way". A widget a
# person has to use is at least this big each way, and mostly inside the window's width.
CAPTCHA_MIN_PX = 20
_ASKS_A_PERSON_JS = """
(el, smallest) => {
  if ((el.getAttribute("src") || "").includes("size=invisible")) return false;
  const box = el.getBoundingClientRect();
  if (box.width < smallest || box.height < smallest) return false;
  const inside = Math.min(box.right, window.innerWidth) - Math.max(box.left, 0);
  return inside >= box.width / 2;
}
"""
# Cloudflare's full-page check carries none of the widgets above where a page can see them:
# it says who it is in its title and its heading. Seen on three real sites on 22 Oct 2026
# ("Just a moment..." / "Performing security verification"), shown to the agent as if it
# were the site.
CHALLENGE_TITLES = ("just a moment",)
CHALLENGE_HEADINGS = (
    "performing security verification",
    "verify you are human",
    "checking your browser before",
    # Reddit's own check (reddit.com/user/..., 25 Oct 2026), shown as a normal page.
    "prove your humanity",
)

# Stops the browser advertising that a program is driving it. Without these,
# `navigator.webdriver` is true and Google refuses to let the USER sign in by hand, which
# is the one thing Dejo cannot do for them.
QUIET_ARGS = ["--disable-blink-features=AutomationControlled"]
NOISY_DEFAULTS = ["--enable-automation"]

# Headless Chrome puts "HeadlessChrome" in its user agent, which some sites refuse on
# sight. The window is genuinely not being watched by anyone; that is a fact about the
# screen, not about who is typing, and it is no business of the site's.
HEADLESS_TELL = "HeadlessChrome"

# The honest agent per browser (real Chrome or the bundled Chromium), read once per process:
# finding it costs a whole browser launch.
_HONEST_AGENTS: dict[str | None, str | None] = {}

# What to do with a confirm box. Accepting is the default because Playwright's own
# default — dismissing — silently cancels saves and submits.
ACCEPT = "accept"
DISMISS = "dismiss"

# How many requests one tab remembers for `read requests`. A dashboard that polls makes
# thousands an hour; the newest few hundred hold anything a step just caused.
REQUESTS_KEPT = 500

# How many console messages one tab remembers for `read console`, for the same reason.
CONSOLE_KEPT = 500

# Which tab to continue in.
LATEST_TAB = "latest"
MAIN_TAB = "main"

# Registry actions done to the browser as a whole rather than to one page, so `Browser.do`
# carries them out, the same way while learning and on replay. Replay used to hand them to
# the page-level registry, which could not do them: a saved `tab latest` failed every time.
BROWSER_ACTIONS = frozenset(
    {
        "switch_tab",
        "new_tab",
        "close_tab",
        "set_time",
        "dialog",
        "emulate",
        "cookie",
        "storage",
        "block",
        "header",
        "allow",
        "mock",
        "script",
    }
)

# Between the address, the status and the body of a `mock` line, as one value.
MOCK_SPLIT = "\t"

# How a `block` line lets things through again.
OFF_WORD = "off"

# A proxy every request goes through, as a company network asks: http://proxy.corp:8080.
PROXY_SETTING = "DEJO_PROXY"

# Accept a site's own (self-signed) certificate, for an intranet or a test server.
SELF_SIGNED_SETTING = "DEJO_IGNORE_HTTPS_ERRORS"

# What can be recorded while a run happens. A video is what a person watching would have
# seen; a trace opens in Playwright's trace viewer (npx playwright show-trace FILE, or
# trace.playwright.dev) with every step, the page before and after it, and its network.
RECORDINGS = ("video", "trace", "performance")

# What a performance recording traces: the categories Chrome DevTools' Performance panel
# records, as Puppeteer lists them for `page.tracing` (Apache-2.0, Copyright 2017 Google
# Inc.): names, not code, so the file opens in DevTools like one it made itself.
PERFORMANCE_CATEGORIES = [
    "-*",
    "devtools.timeline",
    "v8.execute",
    "disabled-by-default-devtools.timeline",
    "disabled-by-default-devtools.timeline.frame",
    "toplevel",
    "blink.console",
    "blink.user_timing",
    "latencyInfo",
    "disabled-by-default-devtools.timeline.stack",
    "disabled-by-default-v8.cpu_profiler",
]

# How long Chrome gets to hand over a finished performance trace.
TRACE_END_MS = 30_000

# How much of a trace one read of Chrome's stream asks for.
TRACE_CHUNK = 1 << 20

# What `state save NAME` writes, one JSON file each, beside the profiles: Playwright's own
# storage-state format, so the same file loads into Playwright, Playwright MCP or Dejo.
STATE_SUFFIX = ".json"

# Sets the saved local storage of one origin whenever a page of it loads, for `state load`.
_LOAD_STORAGE_JS = """
(saved) => {
  for (const origin of saved) {
    if (origin.origin !== location.origin) continue;
    for (const item of origin.localStorage) localStorage.setItem(item.name, item.value);
  }
}
"""


# How a `dialog` line writes "accept and type this into the prompt".
ANSWER_PREFIX = "answer:"

# A tab opened by the SITE arrives on an event, not on the call that caused it, so there is
# a gap between `window.open` returning and Dejo knowing the tab exists. Poll for it
# rather than guessing one fixed delay — the same shape as the download grace period, and
# for the same reason. macOS CI found this: a 300 ms sleep in a test was enough on Linux
# and Windows and not enough there, which means it was never long enough anywhere, only
# lucky.
TAB_GRACE_MS = 3000
# How long a tab a step opened gets to load before the reply names it.
TAB_LOAD_MS = 3000
TAB_POLL_MS = 50

# A single-page app navigates by changing the URL itself, after its click handler has
# returned. Nothing loads, so `domcontentloaded` fires instantly and tells you nothing —
# every React Router <Link> in every admin sidebar behaves this way. Wait a little for the
# address to catch up, and return the moment it does.
SPA_NAV_GRACE_MS = 700
SPA_NAV_POLL_MS = 25

# After a step that sends something (`click!`), or moves to another address, the page has
# to finish its work before the reply is written. A form that posts in the background
# disables its fields, waits for the server, then shows "Submission Successful!"; replying
# in between showed a half-sent form (mcpservers.org, 23 Oct). A single-page app changes
# its address at once and draws the page when its data comes back; replying in between
# showed only the footer (lobehub.com). Done means: no request of the page's own work in
# flight and nothing redrawn for STILL_FOR_MS. Capped, because a page that polls is never
# done.
STILL_WAIT_MS = 10_000
STILL_FOR_MS = 500
STILL_POLL_MS = 100
# Requests that are the page doing its work. Images, fonts and beacons keep arriving on a
# busy page and say nothing about whether the form was answered. A script is the page's own
# code on its way: a client-side app that has just arrived shows a signed-out shell with an
# empty list, drawn and not changing, until its code has loaded and asked who is signed in
# (tinylaunch.com/dashboard, 28 Oct).
WORK_REQUESTS = frozenset({"document", "fetch", "script", "xhr"})
# Changes whenever the page redraws something that matters: elements added or removed, or
# its words.
_PAGE_SHAPE = (
    "() => document.querySelectorAll('*').length + ':' "
    "+ (document.body ? document.body.innerText.length : 0)"
)

# What a page says for a moment after something is sent: a toast, a status line, an alert.
# mcpserverhub.net showed "Loading...", then a success toast, then emptied its form, and by
# the time the page was still the toast was gone: the reply showed a blank form. So while a
# `!` step settles, the page keeps the words of every such element that appears.
MESSAGE_PLACES = (
    "[role=status], [role=alert], [aria-live], [class*=toast i], [class*=snackbar i], "
    "[class*=notification i], [data-sonner-toast]"
)
# How many messages, and how much of each, one step reports: a toast is a sentence, and a
# page that announces a clock every second must not fill the reply.
MESSAGES_KEPT = 5
MESSAGE_CHARS = 200
_WATCH_MESSAGES_JS = """
([places, kept, chars]) => {
  window.__dejoSaid = [];
  if (window.__dejoWatching) return;
  window.__dejoWatching = true;
  const keep = (node) => {
    const el = node.nodeType === 1 ? node : node.parentElement;
    if (!el || !el.closest) return;
    const box = el.closest(places) || el.querySelector(places);
    if (!box) return;
    const said = (box.innerText || box.textContent || "").replace(/\\s+/g, " ").trim()
      .slice(0, chars);
    if (!said) return;
    // Words typed in one piece at a time arrive as "Than", then "Thanks!": keep the whole.
    const all = window.__dejoSaid.filter((earlier) => !said.includes(earlier));
    if (!all.some((later) => later.includes(said)) && all.length < kept) all.push(said);
    window.__dejoSaid = all;
  };
  new MutationObserver((changes) => {
    for (const change of changes) {
      keep(change.target);
      change.addedNodes.forEach(keep);
    }
  }).observe(document.documentElement, {childList: true, subtree: true, characterData: true});
}
"""
_MESSAGES_SAID_JS = "() => window.__dejoSaid || []"

# What a control with no name is, read from the page: the words it shows, or that its icon
# carries (an svg's title, an image's alt, a label inside), else a known name among its
# classes, ids and links, else Google's logo by its colours. At most ICONS_NAMED controls
# per look, and at most ICON_NAME_CHARS of what one says.
ICONS_NAMED = 30
ICON_NAME_CHARS = 40
ICON_WORDS = (
    "google", "github", "gitlab", "apple", "microsoft", "facebook", "linkedin", "discord",
    "slack", "twitter", "youtube", "instagram", "close", "menu", "search", "settings",
    "share", "copy", "edit", "delete", "trash", "download", "upload", "plus", "minus",
    "heart", "star", "bell", "user", "cart", "home", "play", "pause", "more",
)  # fmt: skip
GOOGLE_COLOURS = ("#4285f4", "#ea4335", "#fbbc05")
_ICON_JS = """
el => {
  const said = [];
  for (const node of el.querySelectorAll("svg title, img[alt], [aria-label], [title]")) {
    said.push(node.tagName.toLowerCase() === "title" ? node.textContent
      : node.getAttribute("alt") || node.getAttribute("aria-label") || node.getAttribute("title"));
  }
  const marks = [];
  for (const node of [el, ...el.querySelectorAll("*")]) {
    const kind = node.className;
    marks.push(node.id, typeof kind === "string" ? kind : kind && kind.baseVal,
      node.getAttribute("data-icon"), node.getAttribute("data-testid"),
      node.getAttribute("href"), node.getAttribute("xlink:href"), node.getAttribute("fill"));
  }
  return {
    shows: el.innerText || "",
    said: said.filter(Boolean).join(" "),
    marks: marks.filter(Boolean).join(" "),
  };
}
"""

_IS_MODAL_JS = "el => el.getAttribute('aria-modal') === 'true' || el.matches(':modal')"

# Is this element gone to a person's eye, though Playwright still calls it visible? Faded to
# nothing (a toast that fades out and stays in the page), or slid off the screen while pinned
# to it. Playwright counts an element with opacity 0 as visible, so a toast that faded out
# looked as if the press that closed it had done nothing.
_FADED_JS = """
(el) => {
  if (!el.isConnected) return true;
  let pinned = false;
  for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
    const s = getComputedStyle(n);
    if (s.display === "none" || s.visibility === "hidden" || parseFloat(s.opacity) < 0.05) {
      return true;
    }
    if (s.position === "fixed" || s.position === "sticky") pinned = true;
  }
  const b = el.getBoundingClientRect();
  if (!b.width || !b.height) return true;
  return pinned && (b.bottom <= 0 || b.right <= 0 || b.top >= innerHeight || b.left >= innerWidth);
}
"""

# Does this element sit in something that comes and goes on its own: a toast, a snackbar, a
# status message, a banner pinned to the screen? Only those are given a moment to leave
# after a press, so an ordinary button never waits, and neither does one in the site's own
# header or navigation, which is pinned to the screen and never goes anywhere.
_PASSING_JS = """
(el) => {
  const named = /toast|snackbar|notification|notice|flash|banner|alert/i;
  for (let n = el; n && n.nodeType === 1 && n !== document.body; n = n.parentElement) {
    const role = (n.getAttribute("role") || "").toLowerCase();
    if (["HEADER", "NAV"].includes(n.tagName) || ["banner", "navigation"].includes(role)) {
      return false;
    }
    if (["alert", "status", "alertdialog", "log"].includes(role)) return true;
    if (n.hasAttribute("aria-live")) return true;
    const s = getComputedStyle(n);
    if (s.position === "fixed" || s.position === "sticky") return true;
    if (named.test(typeof n.className === "string" ? n.className : "")) return true;
  }
  return false;
}
"""

# How long a toast gets to leave after the press that closed it. Most fade or slide out in
# 150-400 ms; some first say "Dismissed" and go a beat later.
LEAVE_WAIT_MS = 1500
LEAVE_POLL_MS = 100

# How long the held-back check may look for its element: it is there, or the press itself
# says so.
HELD_BACK_WAIT_MS = 2000

# The fields a browser would not send a form with, when `el` is how it is sent: its submit
# button, or a field Enter was pressed in. Each as [its name, the browser's own message].
# Read with `validity`, which asks without firing the page's own "invalid" handlers.
_HELD_BACK_JS = """
el => {
  const form = el.form || el.closest("form");
  if (!form || form.noValidate || el.formNoValidate) return [];
  const type = (el.getAttribute("type") || "").toLowerCase();
  const sends = (el.tagName === "BUTTON" && (type === "" || type === "submit"))
    || (el.tagName === "INPUT" && ["submit", "image"].includes(type))
    || el.tagName === "INPUT" || el.tagName === "TEXTAREA";
  if (!sends) return [];
  const nameOf = (field) => {
    const label = field.labels && field.labels[0];
    return ((label && label.innerText) || field.getAttribute("aria-label")
      || field.placeholder || field.name || field.type || "a field").trim();
  };
  return [...form.elements]
    .filter((field) => field.willValidate && !field.validity.valid)
    .map((field) => [nameOf(field), field.validationMessage]);
}
"""

# See `Browser.page_state`.
_PAGE_STATE_JS = """
() => {
  const fields = [...document.querySelectorAll("input, select, textarea")].map(
    (field) => (["checkbox", "radio"].includes(field.type) ? field.checked : field.value)
  );
  const words = document.body ? document.body.innerText.length : 0;
  return `${document.querySelectorAll("*").length}:${words}:${JSON.stringify(fields)}`;
}
"""

# How much visible page text one look() may return. Enough to read a heading, an amount
# and an error message; not so much that a caller pays for the whole page every time.
MAX_TEXT_CHARS = 1200

# A fixed window for every run. Site layout depends on width - below a breakpoint the
# nav collapses into a hamburger button, so a trail recorded at one size cannot be
# replayed at another. Whatever this is, it must not change between runs.
VIEWPORT = {"width": 1280, "height": 800}

# Where the machine says its language and region, most specific first, outside Windows. A
# browser left to itself reports en-US, or drops the region ("hi" for hi_IN, en-GB for
# en_IN), and sites pick country, currency and dates from it: claudeai.directory took a user
# in India for one in the United States. The time zone needs nothing: Chrome reads the
# machine's own. `DEJO_LOCALE` (en-IN, de-DE) overrides all of it.
LOCALE_SETTINGS = ("LC_ALL", "LC_MESSAGES", "LANG")
NO_LOCALE = frozenset({"", "C", "POSIX"})
# Windows' own limit on a locale name, LOCALE_NAME_MAX_LENGTH.
WINDOWS_LOCALE_CHARS = 85
# How long macOS gets to say its locale before the browser starts without one.
MAC_LOCALE_TIMEOUT_S = 2

# How many times a `go` is sent when the page's own move cuts it off (see `Browser._go`).
GO_ATTEMPTS = 2
# What Playwright says when another navigation cut a `goto` off.
CUT_OFF_TELLS = ("net::ERR_ABORTED", "interrupted by another navigation")

# How long a fresh browser gets to prove an address loads, once the profile's own attempt
# has timed out. Shorter than the real wait: it is a second opinion, and a person is
# already waiting. It proves something only with a page of the site's own: an HTTP status
# under this one, at a web address (a browser error page is at chrome-error://).
FRESH_CHECK_MS = 10_000
FRESH_CHECK_ERROR_FROM = 400
# How many times a profile is asked for an address before the fresh browser is asked
# whether the profile is to blame: one slow load proves nothing about a profile.
PROFILE_ATTEMPTS = 2
# Where a stalled load is ended before the address is asked for again, and how long that
# takes at most: a blank page needs no network.
BLANK = "about:blank"
BLANK_WAIT_MS = 2000

# How long a sign-in kept in a session cookie (one with no expiry) outlives Dejo's browser.
# Chrome drops such cookies when the browser closes, and Dejo's closes after every sign-in
# window and server restart. A month is longer than sites keep a session alive themselves,
# so the site, not Dejo, decides when it ends.
SESSION_COOKIE_KEEP_S = 30 * 24 * 60 * 60

# How often a waiting browser makes its session cookies lasting. A person may close the
# sign-in window themselves, and then there is no clean close to do it at.
SESSION_COOKIE_EVERY_S = 5

# Where downloaded files land unless a caller says otherwise. A default matters: a task
# like "download this month's invoice" is not done if the file only existed inside a
# temporary browser profile that gets deleted when the context closes.
DEFAULT_DOWNLOADS = HOME / "downloads"

# One shared Chrome profile for every site, so signing in to one does not sign you out of
# another. Shared rather than per-site on purpose: Google and friends check that the
# browser looks like the same browser each visit, and a throwaway profile gets challenged
# every single time.
DEFAULT_PROFILE = HOME / "browser-profile"

# Named profiles live beside it, one folder each. A profile is a whole signed-in browser:
# its own cookies, its own session, its own Chrome process. That is what lets a customer, a
# vendor and an admin all be signed in AT ONCE instead of a suite signing out and back in
# between roles — which is slow, and makes the order of the tests matter.
DEFAULT_PROFILES_DIR = HOME / "profiles"

# The profile that was there before named ones existed. It keeps the ORIGINAL folder, so
# every sign-in made until now is still exactly where it was.
DEFAULT_PROFILE_NAME = "default"

# A page that wants a password, or an address that reads like a sign-in, means the session
# has run out. Used only after a step has already failed, so a login page we navigated to
# on purpose is never mistaken for one.
_SIGNED_OUT_HINTS = ("/login", "/signin", "/sign-in", "/sign_in", "/auth", "/sso", "/oauth")

# Hosts that only ever show a sign-in: the big identity providers, whatever path they use.
# Google's account chooser (/AccountChooser) has no password box and no hint in its path.
SIGN_IN_HOSTS = frozenset(
    {
        "accounts.google.com",
        "login.microsoftonline.com",
        "login.live.com",
        "login.windows.net",
        "appleid.apple.com",
        "id.atlassian.com",
        "login.salesforce.com",
        "login.yahoo.com",
    }
)
# Hosts under these belong to a company's own sign-in service (acme.okta.com, acme.auth0.com).
SIGN_IN_HOST_ENDS = (
    ".okta.com",
    ".oktapreview.com",
    ".auth0.com",
    ".onelogin.com",
    ".b2clogin.com",
    ".duosecurity.com",
    ".pingone.com",
    ".amazoncognito.com",
)
# A host starting with one of these is a sign-in service too (login.acme.com, sso.acme.com).
SIGN_IN_HOST_STARTS = ("login.", "signin.", "sso.", "auth.", "idp.")
# Sign-in pages on a host that also has everything else, as (host, path start).
SIGN_IN_PAGES = (("github.com", "/session"), ("gitlab.com", "/users/sign_in"))

# The status a server sends to a visitor it wants signed in. Only for the page's own address:
# a 401 from some request the page makes is not the page asking for a sign-in.
UNAUTHORISED = 401

# How a sign-in form is named, and how its button reads.
_SIGNS_IN = re.compile(r"\b(sign|log)\s?-?in\b", re.IGNORECASE)

# A form on show that asks who you are and has a button that signs in: an email or user
# name field next to "Sign in" or "Log in". Identifier-first sign-ins ask for the password
# on the next page, so a password box is not there to be seen.
_SIGN_IN_FORM_JS = """
() => {
  const signsIn = /\\b(sign|log)\\s?-?in\\b/i;
  const shown = (n) => {
    const b = n.getBoundingClientRect(), s = getComputedStyle(n);
    return b.width > 0 && b.height > 0 && s.visibility !== "hidden" && s.display !== "none";
  };
  for (const form of document.querySelectorAll("form, [role=form]")) {
    if (!shown(form)) continue;
    const who = form.querySelector("input[type=email], input[autocomplete~=username], " +
      "input[name*=email i], input[name*=user i], input[name*=login i], input[id*=email i]");
    const says = (b) => b.innerText || b.value || b.getAttribute("aria-label") || "";
    const button = [...form.querySelectorAll("button, input[type=submit], [role=button]")]
      .find((b) => shown(b) && signsIn.test(says(b)));
    if (who && shown(who) && button) return true;
  }
  return false;
}
"""

# Where a view's token is kept in the page. A ref is only good for the page it was printed
# from, and a new document wipes everything on `window`, so a missing or different token
# means the page under the ref has been replaced.
_VIEW_TOKEN_JS = "(token) => { window.__dejoView = token; }"
_READ_VIEW_TOKEN_JS = "() => window.__dejoView || ''"

# One CSS path that matches an element AND its look-alikes in every other row of a list, and
# nothing else on the page. That path plus a position ("the first") is how "open the first
# book" is stored: by place, so replay opens whatever is first next month, not the book that
# was first today. Built from tag names, classes every row shares and positions every row
# shares, walking up from the element, then cut to the shortest tail that still matches
# exactly those elements. Classes with digits are skipped: those are usually generated per
# build (`css-1x2y3`) and change on the next deploy.
_PLACE_JS = """
(el, peers) => {
  const all = [el, ...peers];
  const doc = el.ownerDocument;
  const chain = (node) => {
    const out = [];
    for (let n = node; n && n.nodeType === 1 && n !== doc.body; n = n.parentElement) out.push(n);
    return out;
  };
  const chains = all.map(chain);
  const depth = Math.min(...chains.map((c) => c.length));
  const position = (n) => {
    let i = 1;
    for (let s = n.previousElementSibling; s; s = s.previousElementSibling) {
      if (s.tagName === n.tagName) i++;
    }
    return i;
  };
  const parts = [];
  for (let level = 0; level < depth; level++) {
    const nodes = chains.map((c) => c[level]);
    const tag = nodes[0].tagName.toLowerCase();
    if (nodes.some((n) => n.tagName.toLowerCase() !== tag)) return null;
    const shared = [...nodes[0].classList].filter(
      (c) => !/[0-9]/.test(c) && nodes.every((n) => n.classList.contains(c))
    );
    let piece = tag + shared.slice(0, 2).map((c) => "." + CSS.escape(c)).join("");
    const first = position(nodes[0]);
    if (nodes.every((n) => position(n) === first)) piece += ":nth-of-type(" + first + ")";
    parts.unshift(piece);
  }
  for (let start = parts.length - 1; start >= 0; start--) {
    const selector = parts.slice(start).join(" > ");
    const found = [...doc.querySelectorAll(selector)];
    if (found.length === all.length && all.every((n) => found.includes(n))) {
      return { selector, index: found.indexOf(el), count: found.length };
    }
  }
  return null;
}
"""

# Words that say a click does something that cannot be taken back: money moves, a message
# leaves, something is deleted or published. Matched as whole words or phrases on the real
# element, never on the agent's wording, and only on controls that do something: a link
# opens a page, whatever it is called. A false alarm costs the agent one resend with `!`;
# a miss can cost a real order, so the list leans to safe. Plain "Search", "Add", "Apply" or
# "Sort order" are deliberately not here.
RISKY_WORDS = (
    "buy",
    "purchase",
    "pay",
    "checkout",
    "place order",
    "order now",
    "subscribe",
    "unsubscribe",
    "send",
    "submit",
    "post",
    "publish",
    "delete",
    "remove",
    "cancel",
    "confirm",
    "transfer",
    "withdraw",
    "deactivate",
    "close account",
    "book now",
    "reserve",
    "donate",
)

# Roles that only change what the page shows, whatever they are called: lobehub.com's
# "Publish" tab was refused as risky, and pressing it only showed the Publish panel.
SWITCHES_VIEW = frozenset({"tab", "option"})

# Taking a chip out of a form that has not been sent deletes nothing: launchit.site's
# "Remove javascript" tag needed its own `click!` call, one per chip. Only "remove", and
# only on a control that does not send the form and sits with its fields: within this many
# levels up of a field, which is how far a tag input's chips sit from its text box. A
# table row's "Remove" has no field that close, and stays risky.
REMOVES_FROM_FORM = "remove"
FIELD_REACH = 3

# What one element would do if pressed: its words, and whether it submits a form and how.
_RISK_JS = """
(el, reach) => {
  const words = [el.innerText, el.value, el.getAttribute("aria-label"), el.title]
    .filter(Boolean).join(" ").toLowerCase();
  const form = el.form || el.closest("form");
  const tag = el.tagName;
  const type = (el.getAttribute("type") || "").toLowerCase();
  const submits = !!form && (
    (tag === "BUTTON" && (type === "" || type === "submit")) ||
    (tag === "INPUT" && (type === "submit" || type === "image"))
  );
  const method = form ? (form.getAttribute("method") || "get").toLowerCase() : "";
  const signsIn = !!form && !!form.querySelector("input[type=password]");
  const role = (el.getAttribute("role") || (tag === "A" && el.hasAttribute("href") ? "link" : ""))
    .toLowerCase();
  // Rails and Turbo send a link as a DELETE or a POST when it says so.
  const linkMethod = (el.getAttribute("data-method") || el.getAttribute("data-turbo-method")
    || "get").toLowerCase();
  // A form being filled in, as a chip's "x" sees it: inside a <form>, or a few levels
  // below a box that also holds a field. Many React forms have no <form> at all.
  let near = el.parentElement;
  let inFields = !!form;
  for (let level = 0; !inFields && near && level < reach; level++) {
    inFields = !!near.querySelector("input:not([type=hidden]), textarea, select");
    near = near.parentElement;
  }
  return {
    words, submits, method, signsIn, role, linkMethod, inFields,
    field: !!form && (tag === "INPUT" || tag === "TEXTAREA"),
  };
}
"""

# Reads the durable descriptors for ONE element, the ones a locator is built from.
#
# Only ever run for an element actually being acted on. Reading these for every element on
# every look would cost a round trip per element, and most elements are never touched.
_DESCRIBE_JS = """
(el) => {
  // How far up to look for a unique path. Five was not nearly enough: PostHog's real
  // path to one button was fifteen levels deep.
  const MAX_DEPTH = 15;

  const testIdOf = (node) => {
    const names = ['data-testid', 'data-test-id', 'data-test', 'data-qa', 'data-cy'];
    for (const name of names) {
      const found = node.getAttribute(name);
      if (found) return name + '=' + found;
    }
    return null;
  };

  const labelOf = (node) => {
    const doc = node.ownerDocument;
    const forId = node.id && doc.querySelector(`label[for="${CSS.escape(node.id)}"]`);
    if (forId) return (forId.innerText || '').trim();
    const wrapping = node.closest('label');
    if (wrapping) return (wrapping.innerText || '').trim();
    const aria = node.getAttribute('aria-label');
    return aria ? aria.trim() : null;
  };

  // An id a framework made up for this page load (React's `_r_2o_` or `:r1:`, or a
  // long run of digits) is different on the next load. GitHub's issue list hangs
  // its counters off one, and a read stored by it broke on the very next replay.
  const stableId = (id) => !!id && !/^:|_r_|[0-9]{4,}/.test(id);

  // Walks up until the path matches exactly ONE element, and gives up rather than
  // returning one that matches several. A selector that finds the wrong element is worse
  // than no selector: replay takes the first match and clicks something else entirely.
  const cssOf = (node) => {
    const doc = node.ownerDocument;
    // A page that is one text (a plain-text file) has its words in the body itself.
    if (node === doc.body || node === doc.documentElement) return node.tagName.toLowerCase();
    if (stableId(node.id)
        && doc.querySelectorAll(`#${CSS.escape(node.id)}`).length === 1) {
      return `#${CSS.escape(node.id)}`;
    }
    if (node.name && node.tagName === 'INPUT') {
      const sel = `${node.tagName.toLowerCase()}[name="${node.name}"]`;
      if (doc.querySelectorAll(sel).length === 1) return sel;
    }

    const parts = [];
    let walker = node;
    while (walker && walker.nodeType === 1 && parts.length < MAX_DEPTH) {
      const tag = walker.tagName.toLowerCase();
      const parent = walker.parentElement;

      // An id anywhere up the chain anchors everything below it in one step.
      if (walker !== node && stableId(walker.id)
          && doc.querySelectorAll(`#${CSS.escape(walker.id)}`).length === 1) {
        parts.unshift(`#${CSS.escape(walker.id)}`);
        return parts.join(' > ');
      }

      if (tag === 'html' || tag === 'body' || !parent) {
        // Anchored at the body, a path that matched several elements one level down can
        // still match exactly one. Giving up here left a paragraph on quotes.toscrape.com
        // with no path at all, so a read of it was saved and could never be replayed.
        const anchored = parts.length ? `body > ${parts.join(' > ')}` : '';
        if (tag === 'body' && anchored && doc.querySelectorAll(anchored).length === 1) {
          return anchored;
        }
        break;
      }

      const siblings = Array.from(parent.children).filter(c => c.tagName === walker.tagName);
      const index = siblings.indexOf(walker) + 1;
      parts.unshift(siblings.length > 1 ? `${tag}:nth-of-type(${index})` : tag);

      // As soon as it picks out one element, it is done. Going further only adds
      // brittleness — every extra level is another thing a redesign can move.
      const built = parts.join(' > ');
      try {
        if (doc.querySelectorAll(built).length === 1) return built;
      } catch (bad) {
        return '';
      }

      walker = parent;
    }
    return '';
  };

  // An element with no words of its own (a chip's drawn cross) is told apart by the words
  // of the nearest box around it: `span:has-text("AI agents") > button`. Playwright's own
  // :has-text, so it is checked against the page in Python, never here.
  const besideOf = (node) => {
    if ((node.innerText || '').trim() || node.getAttribute('aria-label')) return [null, null];
    let box = node.parentElement;
    for (let depth = 1; box && depth <= 3; depth++, box = box.parentElement) {
      const words = (box.innerText || '').trim().split('\\n')[0].trim().slice(0, 40);
      if (words) {
        const path = `${box.tagName.toLowerCase()}:has-text(${JSON.stringify(words)}) > `
          + '* > '.repeat(depth - 1) + node.tagName.toLowerCase();
        return [words, path];
      }
    }
    return [null, null];
  };
  const [beside, besideCss] = besideOf(el);

  const type = (el.getAttribute('type') || '').toLowerCase();
  let value = null;
  if ('value' in el && typeof el.value === 'string') {
    // Never report what is typed in a password box, not even back to the caller.
    value = type === 'password' ? (el.value ? '(filled)' : '') : el.value.slice(0, 120);
  }

  return {
    tag: el.tagName.toLowerCase(),
    css: cssOf(el),
    type: el.getAttribute('type'),
    href: el.getAttribute('href'),
    test_id: testIdOf(el),
    label: labelOf(el),
    placeholder: el.getAttribute('placeholder'),
    title: el.getAttribute('title'),
    alt: el.getAttribute('alt'),
    value: value,
    beside: beside,
    beside_css: besideCss,
  };
}
"""


def _is_missing_browser(problem: BaseException) -> bool:
    """Is this "the browser is not installed", or something else entirely?

    Everything else — a profile already open, a crash on startup — needs its own handling.
    Treating them all as "Chrome is missing" is what silently signed a user out.
    """
    return NOT_INSTALLED in str(problem)


def _keep(kept: list[str], line: str) -> None:
    """Add to a capped list, dropping the oldest. The newest failure is the useful one."""
    kept.append(line)
    if len(kept) > MAX_DIAGNOSTICS:
        del kept[0]


def _log_request(page: Page, request: Any) -> None:
    """Write down every request the page makes, with when, for `read requests` and for
    `wait response:...`. Bounded: a page that polls would otherwise grow without end."""
    log = page._dejo_requests  # type: ignore[attr-defined]
    if request.is_navigation_request() and request.frame == page.main_frame:
        # A new page in this tab: what the old one asked for is not this page's.
        log.clear()
        page._dejo_by_request.clear()  # type: ignore[attr-defined]
    log.append({"at": time.monotonic(), "request": request, "response": None, "failed": ""})
    page._dejo_by_request[request] = log[-1]  # type: ignore[attr-defined]
    if len(log) > REQUESTS_KEPT:
        gone = log.pop(0)
        page._dejo_by_request.pop(gone["request"], None)  # type: ignore[attr-defined]


def _log_response(page: Page, response: Any) -> None:
    entry = page._dejo_by_request.get(response.request)  # type: ignore[attr-defined]
    if entry is not None:
        entry["response"] = response
        entry["answered"] = time.monotonic()


def _log_failure(page: Page, request: Any) -> None:
    entry = page._dejo_by_request.get(request)  # type: ignore[attr-defined]
    if entry is not None:
        entry["failed"] = request.failure or "failed"
        entry["answered"] = time.monotonic()


def _remember_document(page: Page, response: Any) -> None:
    """Keep the status the page's own address was answered with, for `looks_signed_out`."""
    with suppress(PlaywrightError):
        if response.request.is_navigation_request() and response.frame == page.main_frame:
            page._dejo_document_status = response.status  # type: ignore[attr-defined]


def _sign_in_host(address: str) -> bool:
    """Is this address an identity provider's, or a company's own sign-in service?"""
    parts = urlparse(address)
    host = parts.netloc.lower().split(":")[0]
    if host in SIGN_IN_HOSTS or host.endswith(SIGN_IN_HOST_ENDS):
        return True
    if host.startswith(SIGN_IN_HOST_STARTS):
        return True
    bare = host.removeprefix("www.")
    return any(bare == site and parts.path.startswith(path) for site, path in SIGN_IN_PAGES)


def _file_name(name: str) -> str:
    """A name a person chose, made safe to be a file name on every system."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or "state"


def _track_work(page: Page, request: Any, *, started: bool) -> None:
    """Keep the page's own requests in flight, for `settle_until_still`."""
    if request.resource_type not in WORK_REQUESTS:
        return
    if started:
        page._dejo_in_flight.add(request)  # type: ignore[attr-defined]
    else:
        page._dejo_in_flight.discard(request)  # type: ignore[attr-defined]


def machine_locale() -> str | None:
    """This machine's language and region as a browser names them (en-IN), or None to leave
    the browser's own. See LOCALE_SETTINGS."""
    chosen = setting("DEJO_LOCALE")
    if chosen:
        return chosen
    if sys.platform == "win32":
        return _windows_locale()
    for name in LOCALE_SETTINGS:
        found = _language_tag(os.environ.get(name, ""))
        if found:
            return found
    return _mac_locale() if sys.platform == "darwin" else None


def _language_tag(posix: str) -> str | None:
    """`en_IN.UTF-8` -> `en-IN`. None for the C locale, which names no language."""
    base = posix.split(".")[0].split("@")[0]
    return None if base in NO_LOCALE else base.replace("_", "-")


def _windows_locale() -> str | None:
    import ctypes

    found = ctypes.create_unicode_buffer(WINDOWS_LOCALE_CHARS)
    if not ctypes.windll.kernel32.GetUserDefaultLocaleName(found, WINDOWS_LOCALE_CHARS):  # type: ignore[attr-defined]
        return None
    return found.value or None


def _mac_locale() -> str | None:
    """A Mac app started from the Dock has no LANG, so the system is asked."""
    try:
        said = subprocess.run(
            ["defaults", "read", "-g", "AppleLocale"],
            capture_output=True,
            text=True,
            timeout=MAC_LOCALE_TIMEOUT_S,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return _language_tag(said)


def _icon_name(shows: str, said: str, marks: str) -> str:
    """What a nameless control is: the words it shows (devhunt.org's "Continue with Github"
    button was printed with no name, words on show and all), else what its icon says or is
    marked as (see ICON_WORDS), else ""."""
    words = " ".join(shows.split())[:ICON_NAME_CHARS].replace('"', "'")
    if words:
        return f'shows "{words}"'
    words = " ".join(said.split())[:ICON_NAME_CHARS]
    lowered = marks.lower()
    tokens = set(re.findall(r"[a-z]+", lowered))
    known = words or next((word for word in ICON_WORDS if word in tokens), "")
    if not known and all(colour in lowered for colour in GOOGLE_COLOURS):
        known = "google"
    return f"icon: {known}" if known else ""


def profile_named(
    name: str,
    *,
    default: Path | str | None = DEFAULT_PROFILE,
    root: Path | None = None,
) -> Path | str | None:
    """Where a named profile keeps its browser data.

    `default` is answered with whatever this machine was already using, so naming profiles
    does not quietly move somebody's sign-ins to a new folder and log them out of
    everything.
    """
    if name == DEFAULT_PROFILE_NAME:
        return default
    return (root or DEFAULT_PROFILES_DIR) / profile_slug(name)


def profile_slug(name: str) -> str:
    """A folder name from a person's name for a profile. "Vendor A" -> "vendor-a"."""
    cleaned = "".join(letter if letter.isalnum() else "-" for letter in name.strip().lower())
    while "--" in cleaned:
        cleaned = cleaned.replace("--", "-")
    return cleaned.strip("-") or "profile"


def domain_of(url: str) -> str:
    """The memory key for a site. Port included, so a local demo does not collide.

    Anything that names a site has to land on the same key, because the key IS the memory.
    `urlparse` alone only strips a path when there is a scheme in front of it, so
    "github.com/microsoft/playwright" came back whole and became a key of its own. Dejo
    then learned the site under "github.com", looked it up under the long string, and
    found nothing — forever. Measured on 2026-09-05: ten runs on github.com, ten full
    explorations, not one warm replay. It was invisible because everything still worked;
    it was only slow.
    """
    parsed = urlparse(url if "://" in url else f"//{url}")
    return (parsed.netloc or url).lower()


def on_site(url: str, domain: str) -> bool:
    """Is `url` a page of the site `domain` names: the same host give or take `www.`, or a
    host under it (app.example.com is part of example.com)."""
    if urlparse(url).scheme not in ("http", "https") or not domain:
        return False
    host, site = domain_of(url).removeprefix("www."), domain.lower().removeprefix("www.")
    return host == site or host.endswith("." + site)


class NoSuchElement(RuntimeError):
    """A control was named in a way this page cannot be asked for."""


class PageNotDrawn(PlaywrightError):
    """The page could not be described in time, twice. A Playwright error, so everything
    that handles one handles this, with a sentence instead of Playwright's own words."""


class NavigationCutOff(PlaywrightError):
    """A `go` the page's own moves kept cutting off. Said in a sentence, not
    `net::ERR_ABORTED`."""


class NoSuchTab(RuntimeError):
    """Asked to continue in a tab that is not open."""


class ProfileUnavailable(RuntimeError):
    """No browser would open Dejo's profile, and the reason is not knowable from here."""


class NoDisplay(RuntimeError):
    """A visible window was asked for on a machine that has no screen."""


class ProfileStuck(RuntimeError):
    """Nothing loads in this browser profile, while the same address loads without it.

    Seen for real: a profile in which every tab spun forever, a typed address included,
    while the same Chrome on a fresh profile loaded the site in about a second. Not the
    network, not a proxy, not a leftover process. Without this the only symptom is a
    timeout, which reads exactly like a slow or broken website.
    """


def _cut_off(problem: BaseException) -> bool:
    """Was a `goto` cut off by another navigation, rather than failing on its own?"""
    return any(tell in str(problem) for tell in CUT_OFF_TELLS)


def _is_missing_display(problem: BaseException) -> bool:
    """Is this "there is nowhere to draw a window", rather than a browser problem?"""
    said = str(problem).lower()
    return any(tell in said for tell in NO_SCREEN_TELLS)


NO_SCREEN_ADVICE = (
    "Dejo cannot open a window here: this machine has no screen. Signing in happens in a "
    "window a person looks at and types into, so it is not something Dejo can do for you "
    "on a headless server.\n"
    "    Either run `dejo login` on a computer with a desktop and copy the folder "
    "~/.dejo/browser-profile across afterwards,\n"
    "    or forward a display over SSH with `ssh -X` and run it again."
)


def _arrived(here: str, asked: str) -> bool:
    """Is the browser on the site it was sent to, even if that page has not finished?"""
    there, wanted = urlparse(here), urlparse(asked)
    if there.scheme not in ("http", "https"):
        return False
    return there.netloc.removeprefix("www.") == wanted.netloc.removeprefix("www.")


def _stuck_profile_advice(profile: Path, url: str) -> str:
    """Say which profile is stuck, and both ways out of it."""
    return (
        f"Nothing loads in Dejo's browser profile at {profile}: {url} timed out there twice, "
        "but the same address loads in a fresh browser. The website is fine; this profile is "
        "stuck. Switch to a new profile (dejo_profile with a new name, or `dejo --profile "
        "<name>`) and sign in there; do not delete it for one site. Only if every site keeps "
        f"timing out in it: close every Dejo window and delete {profile}, which signs that "
        "profile out of every site."
    )


def _profile_in_use_advice(profile: Path, holder: str) -> str:
    """Say which session has the profile, and the two ways on from here."""
    return (
        f"The browser profile at {profile} is in use by {holder}. A profile can be open in "
        "one browser at a time, so this session cannot use it until that one closes. Close "
        "that session (or its sign-in window), or work in another profile: dejo_profile with "
        "a new name, or `dejo --profile <name>`. Nothing is wrong with the profile."
    )


def _browser_name(channel: str | None) -> str:
    """What to call a browser in a message meant for a person."""
    return "Chrome" if channel == REAL_CHROME else "the bundled Chromium"


def _why_refused(profile: Path, problem: BaseException, *, bundled_failure: BaseException) -> str:
    """Say what happened, without inventing a cause we cannot know.

    Playwright reports the same "target closed" words whether another browser already
    holds the profile or the profile itself is unusable. Naming one of those was a guess,
    and it sent people hunting for a browser window that was never open.

    The first case below is separate because it has a one-line fix and nothing to do with
    the profile. `_is_missing_browser` was only ever consulted on the clean-mode path, so
    somebody who had installed Dejo but not yet its browser — the very first thing a
    stranger following the README does — was told their profile was broken and invited to
    delete it. Only the BUNDLED attempt is checked: a machine can perfectly well have no
    real Chrome while Chromium works fine, and that is not this problem.
    """
    if _is_missing_display(problem) or _is_missing_display(bundled_failure):
        # Nothing to do with the profile at all. Said first, because the profile advice
        # below would send somebody deleting their sign-ins over a missing screen.
        return NO_SCREEN_ADVICE

    if _is_missing_browser(bundled_failure):
        return (
            "Dejo has no browser to drive yet. Chromium is a separate download from the "
            "Python package, so a fresh install needs one more command:\n"
            "    python -m playwright install chromium\n"
            "Nothing is wrong with your profile."
        )

    said = str(problem).split("Browser logs:")[0].strip().replace("\n", " ")
    return (
        f"Dejo could not open its browser profile at {profile}. Neither Chrome nor the "
        "bundled Chromium would take it. Two things cause this, and the browser does not "
        "say which: another Dejo run or a sign-in window still has the profile open, or "
        "the profile is in a state no browser will accept. Deleting the folder fixes the "
        f"second one, at the cost of signing you out everywhere. The browser said: {said}"
    )


class Browser:
    """A single browsing session. Always a fresh context, never a reused profile."""

    def __init__(
        self,
        *,
        headless: bool = True,
        downloads: Path | None = None,
        profile: Path | None = None,
        touch: bool = False,
        permissions: list[str] | None = None,
        geolocation: tuple[float, float] | None = None,
        timeout_ms: int = DEFAULT_WAIT_MS,
        cdp_url: str | None = None,
    ):
        """`profile=None` means a clean browser every time. Pass a path to stay signed in.

        `cdp_url` drives a browser that is already running instead of starting one: a cloud
        browser, or a Chrome started with --remote-debugging-port. Its own window, profile
        and sign-ins are used as they are, and stopping Dejo leaves it running.

        `touch=True` makes this a touch device, which is what the `tap` action needs. It is
        off by default on purpose: some sites serve a different, mobile layout the moment
        they detect touch, and that would change what every other trail sees.

        `permissions` is empty unless asked for. A site that wants notifications or your
        location puts a prompt over the page, and that prompt blocks everything behind it.

        `geolocation` is a (latitude, longitude) pair, for dashboards that show different
        numbers by region. Passing one grants the geolocation permission automatically —
        granting it without a position makes a site wait forever for a fix that never
        comes.

        `timeout_ms` is the one place patience is set. It applies to every Playwright call
        that does not name its own, so there is a single number to change when a site is
        slow rather than a scattering of them.
        """
        self._headless = headless
        self._touch = touch
        self._timeout_ms = timeout_ms
        self._geolocation = geolocation
        self._permissions = list(permissions) if permissions else list(NO_PERMISSIONS)
        if geolocation is not None and GEOLOCATION not in self._permissions:
            self._permissions.append(GEOLOCATION)
        self._downloads = Path(downloads) if downloads is not None else DEFAULT_DOWNLOADS
        self._profile = Path(profile) if profile is not None else None
        self._cdp_url = cdp_url
        self._playwright = None
        self._browser = None
        self._context = None
        self._page: Page | None = None
        self.last_download: str | None = None
        self.last_download_path: str | None = None
        self.saved_files: list[str] = []
        self._pending_downloads: list[Any] = []
        self.dialog_policy: str = ACCEPT
        """What to do with a confirm box when one appears.

        Accepting by default is the deliberate choice. Playwright's own default is to
        dismiss every dialog, and dismissing silently cancels a save or a submit — the run
        appears to succeed while nothing happened. Whatever is chosen, the message and the
        choice are both recorded, and replay stops if the message has changed."""
        self.last_dialog: dict[str, str] | None = None
        self._next_dialog: tuple[str, str | None] | None = None
        """How to answer the NEXT dialog only, set by a `dialog` line or by replay: the
        choice, and the words to type into a prompt. Used once, then the policy rules again,
        so one cancelled box never cancels every box after it."""
        self.last_status: int | None = None
        """The HTTP status the last `goto` was answered with. None when there was no
        response to read, which happens for a jump within the same page."""
        self.profile_note: str | None = None
        """Set when the profile had to be opened by the other browser. Worth passing on."""
        self.tabs: list[Page] = []
        self._watched: list[Page] = []
        self._overlays: list[str] = []
        self.overlays_cleared: list[str] = []
        """Known overlays cleared since the caller last emptied this, oldest first."""
        self._armed: dict[Page, set[str]] = {}
        self._cookies_kept_at = 0.0
        self._hold: ProfileLock | None = None
        self._failed_while_watching: list[str] | None = None
        self._emulation: dict[str, str] = {}
        self._blocked: list[str] = []
        self._headers: dict[str, str] = {}
        self._recording: dict[str, Any] = {}
        """What is being recorded: "video" maps each tab to its file, "trace" to its file."""

    # ------------------------------------------------------------- lifecycle

    def start(self) -> Browser:
        """Open a browser, or leave nothing running behind the failure.

        The cleanup is the whole point of the shape here. `sync_playwright().start()`
        spins up a driver that owns an asyncio loop in this thread; if anything after it
        raises and that driver is left running, every LATER attempt to start a browser —
        anywhere in the process — dies with "Sync API inside the asyncio loop" instead of
        its own reason. On CI one browser that could not open turned into five unrelated
        failures and three errors, none of which named the real cause.
        """
        self._playwright = sync_playwright().start()
        self._channel: str | None = REAL_CHROME
        try:
            return self._open()
        except BaseException:
            self._let_go_of_profile()
            self._playwright.stop()
            self._playwright = None
            raise

    def _open(self) -> Browser:
        """Everything after the driver is up. Never called except through `start`."""
        if self._cdp_url:
            self._browser = self._connect()
            contexts = self._browser.contexts
            self._context = contexts[0] if contexts else self._browser.new_context()
            # A tab of its own: the tabs already open are the owner's. On 3 Nov Dejo took the
            # first one and moved it to another site, losing what the person had open there.
            self._page = self._context.new_page()
        elif self._profile is not None:
            self._profile.mkdir(parents=True, exist_ok=True)
            self._hold_profile()
            self._context = self._open_profile()
            self._browser = None
            pages = self._context.pages
            self._page = pages[0] if pages else self._context.new_page()
        else:
            self._browser = self._launch()
            honest = self._honest_user_agent()
            self._context = self._browser.new_context(
                accept_downloads=True,
                viewport=VIEWPORT,
                has_touch=self._touch,
                **({"user_agent": honest} if honest else {}),
                **self._context_options(),
            )
            self._page = self._context.new_page()

        # One place to control patience, rather than a timeout argument scattered across
        # every call site.
        self._context.set_default_timeout(self._timeout_ms)
        self._context.set_default_navigation_timeout(self._timeout_ms)

        self.tabs = [self._page]
        self._watch(self._page)
        # A tab opened by the site — "open in new tab", and most sign-in-with-Google
        # flows — arrives here. It is never switched to automatically: which tab a trail
        # continues in is a decision to record, not to guess.
        self._context.on("page", self._remember_tab)
        return self

    def _connect(self) -> Any:
        """Attach to the browser at `cdp_url`, or say plainly why not and what to do."""
        try:
            return self._playwright.chromium.connect_over_cdp(self._cdp_url)
        except PlaywrightError as refused:
            said = str(refused).splitlines()[0]
            raise ProfileUnavailable(
                f"Dejo could not reach a browser at {self._cdp_url} ({said}). Start Chrome with "
                "--remote-debugging-port=9222 (or start the cloud browser) and check the "
                "address, or unset DEJO_CDP_URL to let Dejo start its own browser."
            ) from refused

    @property
    def remote(self) -> bool:
        """Driving a browser Dejo did not start, over CDP."""
        return bool(self._cdp_url)

    def _launch_options(self) -> dict[str, Any]:
        """How every browser Dejo starts is launched."""
        options: dict[str, Any] = {
            "headless": self._headless,
            "args": QUIET_ARGS,
            "ignore_default_args": NOISY_DEFAULTS,
        }
        if self._channel:
            options["channel"] = self._channel
        proxy = setting(PROXY_SETTING)
        if proxy:
            # A company network's own proxy. Not a way round a site's block: Dejo stops at a
            # block and hands over to the person, whatever the proxy.
            options["proxy"] = {"server": proxy}
        return options

    def _launch(self) -> Any:
        """Real Chrome if this machine has it, the bundled Chromium if not.

        Nothing is remembered in a browser with no profile, so downgrading quietly is fine
        here — a browser that starts is worth more than one that is perfectly disguised.
        """
        try:
            return self._playwright.chromium.launch(**self._launch_options())
        except PlaywrightError as refused:
            if _is_missing_display(refused):
                raise NoDisplay(NO_SCREEN_ADVICE) from refused
            if not _is_missing_browser(refused):
                raise
            self._channel = None
            return self._playwright.chromium.launch(**self._launch_options())

    def _hold_profile(self) -> None:
        """Take the profile for this session before any browser is asked to open it.

        Another Dejo session holding it is the commonest reason Chrome refuses a profile, and
        trying the other browser then only hid it behind "Chrome would not open" (see
        locks.py). Asked first, it can be said plainly, with the session named."""
        assert self._profile is not None
        try:
            self._hold = ProfileLock(self._profile).acquire()
        except ProfileHeld as held:
            raise ProfileUnavailable(_profile_in_use_advice(self._profile, str(held))) from None

    def _let_go_of_profile(self) -> None:
        if self._hold is not None:
            self._hold.release()
            self._hold = None

    def _open_profile(self) -> Any:
        """Open the saved profile, preferring the browser that made it.

        The other browser is a fallback, not a default: it is tried only after the owner
        refuses outright. This used to refuse instead, on the belief that Chromium cannot
        read a session Chrome wrote. Measured on a real profile, that is wrong — sign-ins
        live in cookies both browsers read, and a profile Chrome will not open is worth
        far more opened by Chromium than not opened at all.

        The swap is never silent. It is written to `profile_note` for the caller to pass
        on, because a person who is suddenly asked to sign in again deserves to know why.
        """
        owner = self._owner_of_profile()
        # A profile with no marker has never been opened, so it holds no sign-ins and the
        # swap costs nothing. Saying "you may have to sign in again" there would be noise.
        used_before = bool(self._profile and (self._profile / PROFILE_OWNER).is_file())
        try:
            return self._profile_opened_by(owner)
        except PlaywrightError as refused:
            spare = None if owner == REAL_CHROME else REAL_CHROME
            try:
                context = self._profile_opened_by(spare)
            except PlaywrightError as spare_refused:
                # Which of the two attempts used the bundled Chromium — the one
                # `playwright install` provides, and so the one that answers "is there a
                # browser on this machine at all?"
                bundled = spare_refused if spare is None else refused
                raise ProfileUnavailable(
                    _why_refused(self._profile, refused, bundled_failure=bundled)
                ) from refused
            if used_before:
                self.profile_note = (
                    f"{_browser_name(owner)} would not open Dejo's browser profile, so "
                    f"{_browser_name(spare)} opened it instead. Sign-ins are kept. If a "
                    "site does ask you to sign in again, this is why."
                )
            return context

    def _profile_opened_by(self, channel: str | None) -> Any:
        """Launch the saved profile with one named browser, and record which one won."""
        self._channel = channel
        honest = self._honest_agent_for_profile()
        settings = {
            **self._launch_options(),
            "accept_downloads": True,
            "viewport": VIEWPORT,
            "has_touch": self._touch,
            **({"user_agent": honest} if honest else {}),
            **self._context_options(),
        }
        context = self._playwright.chromium.launch_persistent_context(
            str(self._profile), **settings
        )
        self._remember_owner()
        return context

    def _owner_of_profile(self) -> str | None:
        """The browser this profile was made with, or Chrome for a profile with no history."""
        marker = self._profile / PROFILE_OWNER if self._profile else None
        if marker and marker.is_file():
            return None if marker.read_text(encoding="utf-8").strip() == BUNDLED else REAL_CHROME
        return REAL_CHROME

    def _remember_owner(self) -> None:
        """Write down which browser opened this profile, so the next run agrees."""
        if self._profile is None:
            return
        marker = self._profile / PROFILE_OWNER
        owner = self._channel or BUNDLED
        if not marker.is_file() or marker.read_text(encoding="utf-8").strip() != owner:
            marker.write_text(owner, encoding="utf-8")

    def _honest_user_agent(self) -> str | None:
        """The browser's own user agent, minus the word that gets it turned away."""
        if not self._headless or self._browser is None:
            return None
        blank = self._browser.new_context()
        page = blank.new_page()
        reported = page.evaluate("() => navigator.userAgent")
        blank.close()
        return reported.replace(HEADLESS_TELL, "Chrome") if HEADLESS_TELL in reported else None

    def _honest_agent_for_profile(self) -> str | None:
        """The same honest user agent, for a profile, which has to be given it at launch.

        A profile is opened as one persistent context, so there is no browser to ask first.
        Only the no-profile path used to fix the agent, and the MCP server always has a
        profile: every real Dejo session said "HeadlessChrome", and Cloudflare and plain
        403 walls turned it away on three sites of the real-site bench that let the same
        browser in once the word was gone (23 Oct 2026). Read once per browser, from a
        throwaway launch of it."""
        if not self._headless:
            return None
        if self._channel not in _HONEST_AGENTS:
            probe = self._playwright.chromium.launch(**self._launch_options())
            try:
                reported = probe.new_page().evaluate("() => navigator.userAgent")
            finally:
                probe.close()
            fixed = reported.replace(HEADLESS_TELL, "Chrome")
            _HONEST_AGENTS[self._channel] = fixed if fixed != reported else None
        return _HONEST_AGENTS[self._channel]

    def _context_options(self) -> dict[str, Any]:
        """The context settings that are the same however the browser was launched."""
        options: dict[str, Any] = {"permissions": self._permissions}
        if self._geolocation is not None:
            latitude, longitude = self._geolocation
            options["geolocation"] = {"latitude": latitude, "longitude": longitude}
        if switched_on(SELF_SIGNED_SETTING):
            # An intranet or a test server with its own certificate, which a person would
            # click through. Off unless asked: a wrong certificate on the open web is a warning
            # worth keeping.
            options["ignore_https_errors"] = True
        return options

    @property
    def captures(self) -> Path:
        """Where screenshots and PDFs are saved: beside the downloads, under ~/.dejo unless
        the caller moved the downloads somewhere else."""
        return self._downloads.parent / "captures"

    @property
    def permissions(self) -> list[str]:
        """What this browser has been allowed to do. Empty unless a caller asked."""
        return list(self._permissions)

    @property
    def timeout_ms(self) -> int:
        """How long any single Playwright call may take before giving up."""
        return self._timeout_ms

    def set_timeout(self, timeout_ms: int) -> None:
        """Change how patient the browser is, for a site that is genuinely slow."""
        self._timeout_ms = timeout_ms
        if self._context is not None:
            self._context.set_default_timeout(timeout_ms)
            self._context.set_default_navigation_timeout(timeout_ms)

    def new_tab(self, url: str | None = None) -> Page:
        """Open a tab of our own and continue in it.

        Unlike a tab the site opens, this one was asked for, so switching to it is not a
        guess.
        """
        if self._context is None:
            raise RuntimeError("the browser is not running")
        page = self._context.new_page()
        self._remember_tab(page)
        self._page = page
        if url:
            self.goto(url)
        return page

    def _watch(self, page: Page) -> None:
        """Attach the listeners every tab needs, including tabs the site opens itself.

        Once per page and never twice. A second download listener queues the same file
        twice, and saving an already-saved download fails — so the file silently never
        reaches disk.
        """
        if page in self._watched:
            return
        self._watched.append(page)
        page.on("download", self._remember_download)
        page.on("dialog", self._answer_dialog)

        # Diagnostics. Kept on the page itself so every tab has its own, and so `reads`
        # can find them without knowing anything about Dejo.
        page._dejo_captures = self.captures  # type: ignore[attr-defined]
        page._dejo_downloads = []  # type: ignore[attr-defined]
        page._dejo_console = []  # type: ignore[attr-defined]
        page._dejo_messages = []  # type: ignore[attr-defined]
        page._dejo_requests = []  # type: ignore[attr-defined]
        page._dejo_by_request = {}  # type: ignore[attr-defined]
        page._dejo_since = time.monotonic()  # type: ignore[attr-defined]
        page.on("request", lambda request: _log_request(page, request))
        page.on("response", lambda response: _log_response(page, response))
        page.on("requestfailed", lambda request: _log_failure(page, request))
        page._dejo_failures = []  # type: ignore[attr-defined]
        page.on("console", lambda message: self._remember_console(page, message))
        page.on("pageerror", lambda error: _keep(page._dejo_console, f"error: {error}"))  # type: ignore[attr-defined]
        page.on("response", lambda response: self._remember_failure(page, response))
        page.on("response", lambda response: _remember_document(page, response))
        page._dejo_in_flight = set()  # type: ignore[attr-defined]
        page.on("request", lambda request: _track_work(page, request, started=True))
        page.on("requestfinished", lambda request: _track_work(page, request, started=False))
        page.on("requestfailed", lambda request: _track_work(page, request, started=False))

        # Whatever this site is known to cover itself with, this tab gets it too.
        for selector in self._overlays:
            self._arm_overlay(page, selector)

        # A video being made films every tab, including the ones opened during it.
        if "video" in self._recording:
            with suppress(PlaywrightError):
                self._film(page)

        # And whatever the browser is emulating: a CDP setting belongs to one page.
        for kind, chosen in self._settings().items():
            with suppress(PlaywrightError, emulation.EmulationError):
                emulation.apply(page, self._context, kind, chosen, self._devices())

    def _settings(self) -> dict[str, str]:
        """What every tab is set to: the machine's own language, then what is emulated.

        The machine's language is set through the same DevTools session as `emulate locale`,
        not as Playwright's `locale` option. Chrome lets only one session override the
        locale, so with that option `emulate locale` failed on every machine that names its
        language (all of Windows and macOS: "Another locale override is already in effect").
        A device is set before the language, because it replaces the user agent override
        that carries the language the sites are told."""
        settings = {kind: chosen for kind, chosen in self._emulation.items() if kind != "locale"}
        language = self._emulation.get("locale") or machine_locale()
        if language:
            settings["locale"] = language
        return settings

    def _remember_console(self, page: Page, message: Any) -> None:
        """Every message for `read console`, and the errors and warnings apart from the rest
        for `read console_errors`: a chatty site logs hundreds of ordinary lines."""
        messages = page._dejo_messages  # type: ignore[attr-defined]
        messages.append(f"{message.type}: {message.text}")
        del messages[:-CONSOLE_KEPT]
        if message.type in ("error", "warning"):
            _keep(page._dejo_console, f"{message.type}: {message.text}")  # type: ignore[attr-defined]

    def _remember_failure(self, page: Page, response: Any) -> None:
        if response.status >= FAILED_STATUS:
            _keep(page._dejo_failures, f"{response.status} {response.url}")  # type: ignore[attr-defined]
            if self._failed_while_watching is not None:
                failed = f"{response.status} {response.request.method} {response.url}"
                _keep(self._failed_while_watching, failed)

    def step_begins(self) -> None:
        """Mark the moment a step starts, on every tab. `wait response:...` after a click
        counts what that click caused, even a response that came back before the wait began.

        The wait is itself a step, so the moment of the step BEFORE it is kept too."""
        now = time.monotonic()
        for page in self.tabs:
            page._dejo_since_before = getattr(page, "_dejo_since", now)  # type: ignore[attr-defined]
            page._dejo_since = now  # type: ignore[attr-defined]

    def set_time(self, when: str) -> None:
        """Tell every page it is a different date.

        A dashboard whose numbers depend on today is otherwise unreplayable: a trail
        recorded in September reads the wrong month in October, and nothing about that
        looks like a broken step.
        """
        for page in self.tabs:
            page.clock.set_fixed_time(when)

    def _remember_tab(self, page: Page) -> None:
        if page not in self.tabs:
            self.tabs.append(page)
        self._watch(page)

    def _answer_dialog(self, dialog: Any) -> None:
        """Answer a confirm box, and write down both the words and the answer.

        An unanswered dialog blocks every later step: the browser simply stops. So one of
        these must always run — doing nothing is not a neutral option.
        """
        choice, answer = self._next_dialog or (self.dialog_policy, None)
        self._next_dialog = None
        self.last_dialog = {"type": dialog.type, "message": dialog.message, "choice": choice}
        if answer is not None and dialog.type == "prompt":
            self.last_dialog["answer"] = answer
        if dialog.page is not None:
            dialog.page._dejo_dialog = dialog.message  # type: ignore[attr-defined]
        if choice != ACCEPT:
            dialog.dismiss()
        elif answer is not None and dialog.type == "prompt":
            dialog.accept(answer)
        else:
            dialog.accept()

    def expect_dialog(self, choice: str, answer: str | None = None) -> None:
        """Answer the next dialog this way: accept or dismiss, and for a prompt, these
        words. A prompt accepted with no words keeps the default the site wrote in it."""
        self._next_dialog = (choice, answer)

    def do(self, action: str, value: str | None) -> None:
        """One of `BROWSER_ACTIONS`. Raises ValueError, in words a person can act on, when
        the value it needs is missing."""
        if action == "switch_tab":
            self.switch_tab(value or LATEST_TAB)
        elif action == "new_tab":
            self.new_tab(value or None)
        elif action == "close_tab":
            self.close_tab(value or "")
        elif action == "emulate":
            self.emulate(value or "")
        elif action == "cookie":
            self.cookie(value or "")
        elif action == "storage":
            self.storage(value or "")
        elif action == "block":
            self.block(value or "")
        elif action == "header":
            self.header(value or "")
        elif action == "allow":
            self.allow(value or "")
        elif action == "mock":
            self.mock(value or "")
        elif action == "script":
            self.script(value or "")
        elif action == "set_time":
            if not value:
                raise ValueError('set_time needs a date, such as "2026-09-15"')
            self.set_time(value)
        elif action == "dialog":
            choice = value or ACCEPT
            if choice.startswith(ANSWER_PREFIX):
                self.expect_dialog(ACCEPT, choice[len(ANSWER_PREFIX) :])
            elif choice in (ACCEPT, DISMISS):
                self.expect_dialog(choice)
            else:
                raise ValueError('dialog takes accept, dismiss, or accept "the answer to type"')
        else:
            raise ValueError(f"{action} is not something done to the whole browser")

    # ------------------------------------------------------------------ tabs

    def switch_tab(self, which: str = LATEST_TAB) -> Page:
        """Continue in another tab. `latest`, `main`, or a number from 0."""
        # Asking for tab 1 says the caller believes a second tab exists. If it does not yet,
        # that is far more likely to be a tab still opening than a mistake, so wait for it
        # before saying it is not there.
        if which not in (LATEST_TAB, MAIN_TAB):
            with suppress(ValueError):
                self._await_tab(int(which) + 1)
        live = [page for page in self.tabs if not page.is_closed()]
        if which == LATEST_TAB and live and live[-1] is self._page:
            # Already in the newest tab, so the one meant is still opening. On replay the
            # click that opens it returns before the tab exists, and `latest` used to pick
            # the tab the click was made in.
            self._await_tab(len(live) + 1)

        self.tabs = [page for page in self.tabs if not page.is_closed()]
        if not self.tabs:
            raise NoSuchTab("every tab has been closed")

        if which == LATEST_TAB:
            chosen = self.tabs[-1]
        elif which == MAIN_TAB:
            chosen = self.tabs[0]
        else:
            try:
                chosen = self.tabs[int(which)]
            except (ValueError, IndexError):
                raise NoSuchTab(
                    f"no tab {which!r}. There are {len(self.tabs)} open, numbered from 0"
                ) from None

        self._page = chosen
        chosen.bring_to_front()
        return chosen

    def emulate(self, value: str) -> None:
        """Look like another browser from now on, in every tab: `timezone Asia/Tokyo`.
        Raises ValueError, in words, for a line that cannot be done."""
        kind, setting = emulation.parse(value)
        if self._context is None:
            raise RuntimeError("the browser is not running")
        live = [page for page in self.tabs if not page.is_closed()]
        for page in live:
            emulation.apply(page, self._context, kind, setting, self._devices())
        if setting.lower() == emulation.OFF:
            self._emulation.pop(kind, None)
        else:
            self._emulation[kind] = setting
        # Off means back to this machine, and a device brings its own user agent: either way
        # the language every tab is set to goes back on top.
        language = self._settings().get("locale")
        if language and kind in ("locale", "device"):
            for page in live:
                emulation.apply(page, self._context, "locale", language, self._devices())

    def cookie(self, value: str) -> None:
        """`set NAME VALUE` for this page's site, or `clear [NAME]`."""
        assert self._context is not None
        how, _, rest = value.partition(" ")
        name, _, said = rest.strip().partition(" ")
        if how == "set" and name and said:
            self._context.add_cookies([{"name": name, "value": said, "url": self.page.url}])
        elif how == "clear":
            self._context.clear_cookies(**({"name": name} if name else {}))
        else:
            raise ValueError('cookie takes: set NAME "VALUE", or clear [NAME]')

    def storage(self, value: str) -> None:
        """`set KEY VALUE` in this page's local storage, or `clear [KEY]`."""
        how, _, rest = value.partition(" ")
        key, _, said = rest.strip().partition(" ")
        if how == "set" and key and said:
            self.page.evaluate("([k, v]) => localStorage.setItem(k, v)", [key, said])
        elif how == "clear" and key:
            self.page.evaluate("(k) => localStorage.removeItem(k)", key)
        elif how == "clear":
            self.page.evaluate("() => localStorage.clear()")
        else:
            raise ValueError('storage takes: set KEY "VALUE", or clear [KEY]')

    def block(self, value: str) -> None:
        """Stop the page from loading what matches a pattern (`**/*.png`, `*ads.example*`),
        or let it through again with `off PATTERN`, or everything with `off`."""
        assert self._context is not None
        words = value.split()
        if words[:1] == [OFF_WORD]:
            for pattern in words[1:] or list(self._blocked):
                with suppress(PlaywrightError):
                    self._context.unroute(pattern)
                if pattern in self._blocked:
                    self._blocked.remove(pattern)
            return
        if not value.strip():
            raise ValueError('block takes an address pattern, like: block "**/*.png"')
        self._context.route(value, lambda route: route.abort("blockedbyclient"))
        self._blocked.append(value)

    def allow(self, value: str) -> None:
        """Grant permissions (`notifications`, `clipboard-read`, `camera`...) to every site in
        this browser, or take every grant back with `off`. Dejo grants nothing unasked: a
        permission prompt covers the page and blocks every step behind it."""
        assert self._context is not None
        if value.strip() == OFF_WORD:
            self._context.clear_permissions()
            return
        wanted = [name for name in value.replace(",", " ").split() if name]
        if not wanted:
            raise ValueError("allow takes permissions, like: allow notifications clipboard-read")
        try:
            self._context.grant_permissions(wanted)
        except PlaywrightError as refused:
            raise ValueError(
                f"the browser does not know {' or '.join(wanted)}: {refused}"
            ) from None

    def mock(self, value: str) -> None:
        """Answer requests to an address with a made-up response: `PATTERN<tab>STATUS<tab>BODY`,
        or stop with `off [PATTERN]`. For testing a page against an answer its server would
        give; a JSON body is sent as JSON."""
        assert self._context is not None
        if value.split()[:1] == [OFF_WORD]:
            self.block(value)
            return
        pattern, _, rest = value.partition(MOCK_SPLIT)
        status, _, body = rest.partition(MOCK_SPLIT)
        if not pattern or not status.isdigit():
            raise ValueError('mock takes an address, a status and a body: mock "**/api" 200 "{}"')
        kind = "application/json" if body.lstrip()[:1] in ("{", "[") else "text/plain"
        self._context.route(
            pattern,
            lambda route: route.fulfill(status=int(status), body=body, content_type=kind),
        )
        self._blocked.append(pattern)

    def script(self, code: str) -> None:
        """Run this JavaScript in every page from now on, before the page's own scripts."""
        assert self._context is not None
        if not code.strip():
            raise ValueError('script takes JavaScript, like: script "window.tour = false"')
        self._context.add_init_script(code)

    def clear_blocks(self) -> None:
        """Let everything load again, before a trail sets its own blocks."""
        self.block(OFF_WORD)

    def header(self, value: str) -> None:
        """`set NAME VALUE` sends that header with every request from now on; `clear` stops
        every header set this way."""
        assert self._context is not None
        how, _, rest = value.partition(" ")
        name, _, said = rest.strip().partition(" ")
        if how == "set" and name and said:
            self._headers[name] = said
        elif how == "clear":
            self._headers.clear()
        else:
            raise ValueError('header takes: set NAME "VALUE", or clear')
        self._context.set_extra_http_headers(self._headers)

    def save_state(self, name: str) -> Path:
        """Write this browser's cookies and local storage to a file: a sign-in to keep, to
        move to another machine, or to hand to another tool."""
        assert self._context is not None
        where = self.states / f"{_file_name(name)}{STATE_SUFFIX}"
        where.parent.mkdir(parents=True, exist_ok=True)
        self._context.storage_state(path=where)
        return where

    def load_state(self, name: str) -> Path:
        """Put a saved state's cookies and local storage into this browser. A name means a
        file `state save` wrote; a path ending in .json is any storage-state file."""
        assert self._context is not None
        where = (
            Path(name)
            if name.endswith(STATE_SUFFIX)
            else self.states / f"{_file_name(name)}{STATE_SUFFIX}"
        )
        if not where.is_file():
            saved = sorted(path.stem for path in self.states.glob(f"*{STATE_SUFFIX}"))
            known = f" Saved states: {', '.join(saved)}." if saved else ""
            raise ValueError(f"no saved state at {where}.{known}")
        state = json.loads(where.read_text(encoding="utf-8"))
        if state.get("cookies"):
            self._context.add_cookies(state["cookies"])
        origins = state.get("origins") or []
        if origins:
            self._context.add_init_script(f"({_LOAD_STORAGE_JS})({json.dumps(origins)})")
            for page in self.tabs:
                with suppress(PlaywrightError):
                    page.evaluate(_LOAD_STORAGE_JS, origins)
        return where

    @property
    def states(self) -> Path:
        """Where saved sign-in states are kept: beside the downloads, under ~/.dejo."""
        return self._downloads.parent / "states"

    def start_recording(self, kinds: list[str], name: str = "run") -> list[str]:
        """Record a video of every tab, a trace of everything, or both, until
        `stop_recording`. Returns the files that will be written."""
        assert self._context is not None
        unknown = sorted(set(kinds) - set(RECORDINGS))
        if unknown or not kinds:
            raise ValueError(f"record takes {' or '.join(RECORDINGS)}, not {', '.join(unknown)}")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        base = self.recordings / f"{stamp}-{_file_name(name)}"
        base.parent.mkdir(parents=True, exist_ok=True)
        if "trace" in kinds and "trace" not in self._recording:
            self._context.tracing.start(screenshots=True, snapshots=True, title=name)
            self._recording["trace"] = base.with_suffix(".trace.zip")
        if "performance" in kinds and "performance" not in self._recording:
            session = self._context.new_cdp_session(self.page)
            session.send(
                "Tracing.start",
                {
                    "transferMode": "ReturnAsStream",
                    "traceConfig": {"includedCategories": PERFORMANCE_CATEGORIES},
                },
            )
            self._recording["performance"] = (session, base.with_suffix(".performance.json"))
        if "video" in kinds and "video" not in self._recording:
            self._recording["video"] = {}
            self._recording["video_base"] = base
            for page in [page for page in self.tabs if not page.is_closed()]:
                self._film(page)
        return self.recording_files()

    def _film(self, page: Page) -> None:
        films: dict[Page, Path] = self._recording["video"]
        if page in films:
            return
        where = Path(f"{self._recording['video_base']}-tab{len(films)}.webm")
        page.screencast.start(path=where)
        films[page] = where

    def recording_files(self) -> list[str]:
        files = [str(path) for path in self._recording.get("video", {}).values()]
        if "trace" in self._recording:
            files.append(str(self._recording["trace"]))
        if "performance" in self._recording:
            files.append(str(self._recording["performance"][1]))
        return files

    def stop_recording(self) -> list[str]:
        """Stop every recording and write its files. Returns the files written."""
        written = []
        for page, where in self._recording.get("video", {}).items():
            if not page.is_closed():
                with suppress(PlaywrightError):
                    page.screencast.stop()
            if Path(where).is_file():
                written.append(str(where))
        if "trace" in self._recording and self._context is not None:
            self._context.tracing.stop(path=self._recording["trace"])
            written.append(str(self._recording["trace"]))
        if "performance" in self._recording:
            session, where = self._recording["performance"]
            with suppress(PlaywrightError):
                self._end_performance(session, where)
                written.append(str(where))
        self._recording = {}
        return written

    def _end_performance(self, session: Any, where: Path) -> None:
        """Stop Chrome's tracing and copy its trace, which it hands over as a stream, into
        a file that opens in DevTools' Performance panel."""
        ended: dict[str, Any] = {}
        session.on("Tracing.tracingComplete", lambda said: ended.update(said))
        session.send("Tracing.end")
        waited = 0
        while "stream" not in ended and waited < TRACE_END_MS:
            self.page.wait_for_timeout(TAB_POLL_MS)
            waited += TAB_POLL_MS
        if "stream" not in ended:
            raise PlaywrightError("Chrome never handed over the performance trace")
        with where.open("w", encoding="utf-8") as trace:
            while True:
                chunk = session.send("IO.read", {"handle": ended["stream"], "size": TRACE_CHUNK})
                trace.write(chunk.get("data", ""))
                if chunk.get("eof"):
                    break
        session.send("IO.close", {"handle": ended["stream"]})
        session.detach()

    @property
    def recordings(self) -> Path:
        """Where videos and traces are saved: beside the downloads, under ~/.dejo."""
        return self._downloads.parent / "recordings"

    def clear_emulation(self) -> None:
        """Back to this browser as it is, before a trail sets its own. A replay of a task that
        emulated a phone must not leave the next task on a phone."""
        for kind in list(self._emulation):
            self.emulate(f"{kind} {emulation.OFF}")

    @property
    def emulating(self) -> dict[str, str]:
        """What this browser is pretending to be right now, kind by kind."""
        return dict(self._emulation)

    def _devices(self) -> Any:
        return self._playwright.devices if self._playwright is not None else {}

    def close_tab(self, which: str = "") -> None:
        """Close a tab, the one in use when none is named, and carry on in the newest left.

        Closed the way a person closes one, so a page that asks "leave this page?" gets its
        dialog, answered as any other is."""
        live = [page for page in self.tabs if not page.is_closed()]
        closing = self._page if which in ("", "current") else self._tab_named(which, live)
        if len(live) <= 1:
            raise ValueError("this is the only tab, so it stays open; open another first")
        assert closing is not None
        closing.close(run_before_unload=True)
        self._await_close(closing)
        self.tabs = [page for page in self.tabs if not page.is_closed()]
        if self._page is closing or self._page is None or self._page.is_closed():
            self._page = self.tabs[-1]
            self._page.bring_to_front()

    def _await_close(self, closing: Page) -> None:
        """A page with a "leave this page?" box closes only once the box is answered, which
        happens on an event a moment after `close` returns."""
        waited = 0
        while not closing.is_closed() and waited < TAB_GRACE_MS:
            with suppress(PlaywrightError):
                self.tabs[0 if self.tabs[0] is not closing else -1].wait_for_timeout(TAB_POLL_MS)
            waited += TAB_POLL_MS

    def _tab_named(self, which: str, live: list[Page]) -> Page:
        if which == LATEST_TAB:
            return live[-1]
        if which == MAIN_TAB:
            return live[0]
        try:
            return live[int(which)]
        except (ValueError, IndexError):
            raise NoSuchTab(
                f"no tab {which!r}. There are {len(live)} open, numbered from 0"
            ) from None

    def _await_tab(self, count: int) -> None:
        """Give a tab that is still opening its moment to arrive.

        Returns as soon as there are enough tabs, so the only run that pays the full wait
        is one where the tab genuinely never appears.

        The sleeping is done through Playwright rather than `time.sleep` on purpose: the
        sync API delivers its events while a Playwright call is running, so a plain sleep
        would sit there and the tab would never be reported at all.
        """
        waited = 0
        while waited < TAB_GRACE_MS:
            live = [page for page in self.tabs if not page.is_closed()]
            if len(live) >= count:
                return
            if not live:
                return
            # Only ever wait for ONE tab that might still be opening. Asking for tab 7 with
            # one open is a mistake rather than a race, and a mistake should be told so at
            # once instead of after three seconds of hope.
            if count > len(live) + 1:
                return
            with suppress(PlaywrightError):
                live[0].wait_for_timeout(TAB_POLL_MS)
            waited += TAB_POLL_MS

    # -------------------------------------------------------------- overlays

    def dismiss_when_seen(self, selector: str) -> None:
        """Clear an overlay automatically, whenever it gets in the way.

        Cookie banners and "rate us" pop-ups do not appear at a fixed point in a flow —
        they appear whenever the site feels like it, which is why they break recorded
        trails so reliably. Playwright can watch for one and clear it the moment it blocks
        an action, so it never becomes a step at all.

        Registered against the site, not the step, and remembered in site knowledge.
        """
        if selector not in self._overlays:
            self._overlays.append(selector)
        for page in self.tabs:
            self._arm_overlay(page, selector)

    def _arm_overlay(self, page: Page, selector: str) -> None:
        """Register one overlay handler on one page.

        Playwright registers these per page, not per browser. A flow that continues in a
        new tab would otherwise meet the banner all over again, having "learned" it.
        """
        armed = self._armed.setdefault(page, set())
        if selector in armed:
            return
        armed.add(selector)
        escape = selector.startswith(PRESS_ESCAPE)
        shown = page.locator(selector.removeprefix(PRESS_ESCAPE))

        def clear(overlay: PWLocator) -> None:
            # A pop-up with nothing to click is closed with Escape (see `popups`).
            if escape:
                page.keyboard.press("Escape")
            else:
                overlay.click()
            # Clearing one changes what ran, and nothing that changes what ran may be
            # silent: the run reads this list and says so.
            self.overlays_cleared.append(selector)

        page.add_locator_handler(shown, clear, times=None)

    @property
    def overlays(self) -> list[str]:
        """The overlays currently being watched for."""
        return list(self._overlays)

    def stop(self) -> None:
        if self._recording:
            with suppress(PlaywrightError):
                self.stop_recording()
        self.keep_session_cookies()
        # A browser Dejo only connected to is someone else's: close the tabs Dejo worked in,
        # then disconnect and leave the browser, and every tab of its owner, running.
        if self._cdp_url:
            for tab in self.tabs:
                with suppress(PlaywrightError):
                    tab.close()
        closers = (self._browser,) if self._cdp_url else (self._context, self._browser)
        for closer in closers:
            if closer is not None:
                closer.close()
        if self._playwright is not None:
            self._playwright.stop()
        self._let_go_of_profile()
        self._playwright = self._browser = self._context = self._page = None
        self.tabs = []
        self._watched = []
        self._overlays = []
        self._armed = {}

    def __enter__(self) -> Browser:
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.stop()

    @property
    def page(self) -> Page:
        if self._page is None:
            raise RuntimeError("browser not started — call start() or use it as a context manager")
        return self._page

    def _remember_download(self, download) -> None:
        """Queue the download. Do NOT save it here.

        This runs inside Playwright's event callback, and calling `save_as` from there
        while another sync call is still in flight fails with "Download.save_as:
        canceled". So the file is only queued, and `flush_downloads` writes it once the
        action that triggered it has finished.
        """
        self.last_download = download.suggested_filename
        self._pending_downloads.append(download)

    def flush_downloads(self) -> None:
        """Write any queued downloads to disk.

        Playwright throws its temporary copy away when the context closes, so a download
        that is never saved is a download that never happened as far as the user is
        concerned. Called after every action that can trigger one.
        """
        while self._pending_downloads:
            download = self._pending_downloads.pop(0)
            self._downloads.mkdir(parents=True, exist_ok=True)
            destination = self._downloads / download.suggested_filename
            download.save_as(destination)
            self.last_download_path = str(destination)
            self.saved_files.append(str(destination))
            # Kept on the page that downloaded it too, for `read downloads`.
            if download.page is not None:
                download.page._dejo_downloads.append(str(destination))  # type: ignore[attr-defined]

    # ----------------------------------------------------------------- doing

    def goto(self, url: str) -> None:
        """Open an address. A timeout in a saved profile is checked against a fresh browser.

        A page that never loads has two very different causes: the site, or this profile.
        Only the second is worth a different sentence, and only a second browser can tell
        them apart. It is asked only after the profile has failed twice: once is a slow
        moment, and blaming the profile sent a person to delete it while the site was down.
        """
        self.last_status = None
        for attempt in range(PROFILE_ATTEMPTS if self._profile is not None else 1):
            try:
                response = self._go(url)
                # Kept because an error page passes every address check: Google answers a
                # document that is gone with a 404 page at the document's own address.
                self.last_status = response.status if response is not None else None
                return
            except PlaywrightTimeout as stuck:
                if _arrived(self.page.url, url):
                    # A slow site: the page is there and still loading its last parts.
                    # Failing here left the first `go` out of a trail the agent then learned
                    # anyway, so every replay began on a blank page (real-site bench, 23 Oct).
                    return
                if attempt + 1 < PROFILE_ATTEMPTS and self._profile is not None:
                    # The load that timed out is still pending, and the same address sent
                    # again is aborted at once (net::ERR_ABORTED). A blank page ends it.
                    with suppress(PlaywrightError):
                        self.page.goto(BLANK, timeout=BLANK_WAIT_MS)
                    continue
                if self._profile is None or not self._loads_without_profile(url):
                    raise
                raise ProfileStuck(_stuck_profile_advice(self._profile, url)) from stuck

    def _go(self, url: str) -> Any:
        """`page.goto`, once more if the page's own move cut it off.

        A page that moves by itself (Google's consent page a moment after "Continue")
        cancels a `go` sent in that moment, and Playwright says `net::ERR_ABORTED`. The
        page's move is let finish, and the `go` sent again."""
        for attempt in range(GO_ATTEMPTS):
            try:
                return self.page.goto(url, wait_until="domcontentloaded")
            except PlaywrightError as cut:
                # A download also ends a `goto` this way, and must not happen twice.
                downloading = bool(self._pending_downloads)
                if isinstance(cut, PlaywrightTimeout) or not _cut_off(cut) or downloading:
                    raise
                if attempt == GO_ATTEMPTS - 1:
                    raise NavigationCutOff(
                        f"going to {url} was cut off twice by the page moving somewhere by "
                        f"itself; it is now at {self.page.url}. Look at it, then go again"
                    ) from None
                self.wait_until_address_still()
                self.settle()
        return None

    def _loads_without_profile(self, url: str) -> bool:
        """Does this address load in a throwaway browser with no profile at all?"""
        try:
            fresh = self._playwright.chromium.launch(**{**self._launch_options(), "headless": True})
        except PlaywrightError:
            # No second browser to compare with. Then nothing is known about the profile.
            return False
        try:
            page = fresh.new_page()
            answer = page.goto(url, wait_until="domcontentloaded", timeout=FRESH_CHECK_MS)
        except PlaywrightError:
            return False
        else:
            # A real page, not an answer of any kind: mcp.directory's origin was down, the
            # fresh browser got Cloudflare's HTTP 522 page, and that counted as "loads fine".
            return (
                answer is not None
                and answer.status < FRESH_CHECK_ERROR_FROM
                and page.url.startswith(("http://", "https://"))
            )
        finally:
            with suppress(PlaywrightError):
                fresh.close()

    def idle(self, ms: int) -> None:
        """Keep answering the browser for `ms` while nothing has been asked of it.

        Playwright's sync API only handles the browser's messages while a call is running.
        A worker blocked on its job queue made no calls, and a page left alone that way
        stalls: a sign-in window sat on Cloudflare's "Just a moment..." for good, while the
        same window answered once a second got through in 5 s (saashub.com, 23 Oct 2026).
        """
        if time.monotonic() - self._cookies_kept_at >= SESSION_COOKIE_EVERY_S:
            self.keep_session_cookies()
        page = next((tab for tab in self._context.pages if not tab.is_closed()), None)
        if page is None:
            time.sleep(ms / 1000)  # no page open, so nothing is waiting for an answer
            return
        with suppress(PlaywrightError):
            # The page can close mid-wait (the person shuts the window). Next slice finds that.
            page.wait_for_timeout(ms)

    def keep_session_cookies(self) -> None:
        """Give every session cookie an expiry, so closing this profile does not sign it out.

        Chrome drops a cookie with no expiry when the browser closes. saashub.com keeps its
        sign-in in one, so `dejo_login` there worked and the very next run was signed out
        again (23 Oct 2026). Rewritten inside the browser, they land in Chrome's own
        encrypted cookie store like any other cookie: nothing is written anywhere else.
        """
        self._cookies_kept_at = time.monotonic()
        if self._profile is None or self._context is None:
            return  # nothing outlives a browser with no profile anyway
        with suppress(PlaywrightError):
            # A browser the person already closed has nothing left to keep.
            session = [cookie for cookie in self._context.cookies() if cookie["expires"] == -1]
            if session:
                until = time.time() + SESSION_COOKIE_KEEP_S
                self._context.add_cookies([{**cookie, "expires": until} for cookie in session])

    def snapshot(self) -> Snapshot:
        """The page as a short list of things you can act on.

        Playwright's own accessibility snapshot, which sees through shadow roots and into
        iframes, and reports a pointer cursor — which is how a `div` acting as a button
        gets found at all.
        """
        raw, frames = self.raw_snapshot()
        return Snapshot(
            url=self.page.url,
            title=self.page.title(),
            elements=aria.parse(raw, frames=frames),
            text=self.readable_text(),
        )

    def raw_snapshot(self) -> tuple[str, dict[str, str]]:
        """Playwright's own ai snapshot of the page, and a selector for each of its iframes.

        The raw text is what the page view (`view.render`) is drawn from, so the view and the
        controls a caller acts on always come from the same look."""
        try:
            raw = self._aria_snapshot()
        except PlaywrightTimeout:
            # A heavy page can take longer to describe than one wait allows (fazier.com's
            # home page), and is usually done a moment later.
            try:
                raw = self._aria_snapshot()
            except PlaywrightTimeout:
                raise PageNotDrawn(
                    f"the page did not finish drawing in {self._timeout_ms // 1000} s, twice, "
                    "so there is nothing to show yet. Look again in a moment"
                ) from None
        return raw, self._frame_selectors(raw)

    def _aria_snapshot(self) -> str:
        # A frameset page has no body at all, only frames off its root, and asking for the
        # body failed every look at it ("Selector body does not match any element").
        root = "body" if self.page.locator("body").count() else ":root"
        return self.page.locator(root).aria_snapshot(mode="ai")

    def mark_view(self) -> str:
        """Leave a token in the page for the view just printed, and return it."""
        token = secrets.token_hex(8)
        with suppress(PlaywrightError):
            self.page.evaluate(_VIEW_TOKEN_JS, token)
        return token

    def view_is_current(self, token: str) -> bool:
        """Is the page still the document the view with this token was printed from?"""
        try:
            return self.page.evaluate(_READ_VIEW_TOKEN_JS) == token
        except PlaywrightError:
            return False

    def place_of(self, element: PWLocator, peers: list[PWLocator]) -> dict[str, Any] | None:
        """One CSS path for `element` and its look-alikes in `peers`, and where it stands.

        Returns `{"selector", "index", "count"}`, or None when no single path matches all of
        them and nothing else. See `_PLACE_JS`."""
        try:
            handles = [peer.element_handle() for peer in peers]
            return element.evaluate(_PLACE_JS, handles)
        except PlaywrightError:
            return None

    def risk_of(self, target: PWLocator, *, pressing_enter: bool = False) -> str | None:
        """What a press of this element would do that cannot be undone, or None.

        A form that POSTs is the strongest signal and it decides both ways: its submit (or
        Enter in one of its fields) is risky whatever the button says, and the submit of a
        GET form, which is a search, never is. Otherwise the element's own words decide.

        A POST form with a password field is a sign-in, and nearly every sign-in on the web
        POSTs. Calling it risky would stop every learning run at the login and cost a turn;
        an order, a message or a delete has no password field in its form."""
        try:
            seen = target.evaluate(_RISK_JS, FIELD_REACH)
        except PlaywrightError:
            return None
        if seen["submits"] or (pressing_enter and seen["field"]):
            if seen["method"] == "post" and not seen["signsIn"]:
                return "submits a form that sends data (POST)"
            return None
        if pressing_enter:
            return None
        if seen["role"] == "link" and seen["linkMethod"] == "get":
            # A link only opens a page. mcpmarket.com's footer link to /submit was refused as
            # risky; the submit of a POST form is a button, and the rule above has it.
            return None
        if seen["role"] in SWITCHES_VIEW:
            return None
        words = f" {' '.join(seen['words'].split())} "
        for risky in RISKY_WORDS:
            if f" {risky} " in words or words.strip() == risky:
                if risky == REMOVES_FROM_FORM and seen["inFields"]:
                    return None
                return f'is "{risky}"'
        return None

    def matches(self, locator: Locator) -> PWLocator | None:
        """Everything on the page a stored locator matches, refinements applied."""
        return self._to_playwright(locator)

    def in_frames(self, locator: Locator) -> Locator | None:
        """The same locator, pointed into the first iframe where it matches something.

        A `role`, `text` or `css` target only ever looked at the page itself, while the view
        drew the inside of every iframe and Playwright MCP's refs reach into them. So an
        editor, a date picker or a demo inside an iframe was drawn, and then "nothing on
        this page" was everything a target found there: 6 of the 50 real-site tasks in the
        reliability benchmark (2 Nov 2026). Frames are tried in page order, nested ones
        too, and the frame is written into the locator so a replay looks in the same one."""
        if locator.frame:
            return None
        for frame in self.page.frames[1:]:
            path = self._frame_path(frame)
            if not path:
                continue
            inside = replace(locator, frame=path)
            try:
                found = self._to_playwright(inside)
                if found is not None and found.count() > 0:
                    return inside
            except PlaywrightError:
                continue
        return None

    def _frame_path(self, frame: Any) -> str:
        """A selector chain from the page down to this frame, or "" when there is none.

        Each iframe is described inside its own parent document, the way `describe` does
        for any element, and the links are joined with Playwright's own frame step."""
        links: list[str] = []
        try:
            while frame.parent_frame is not None:
                described = self._describe_locator_handle(frame.frame_element())
                if not described or not described.get("css"):
                    return ""
                links.append(described["css"])
                frame = frame.parent_frame
        except PlaywrightError:
            return ""
        return ENTER_FRAME.join(reversed(links))

    def _describe_locator_handle(self, handle: Any) -> dict[str, Any] | None:
        try:
            return handle.evaluate(_DESCRIBE_JS)
        except PlaywrightError:
            return None

    def _frame_selectors(self, raw: str) -> dict[str, str]:
        """Map each iframe's Playwright ref to a selector for that iframe.

        An element inside an iframe cannot be found later by a plain selector, because
        `page.locator` does not look inside frames. The locator has to name the frame too,
        so the iframe itself needs a durable selector of its own.
        """
        selectors: dict[str, str] = {}
        for ref in aria.iframe_refs(raw):
            described = self._describe_ref(ref)
            if described and described.get("css"):
                selectors[ref] = described["css"]
        return selectors

    def _describe_ref(self, ref: str) -> dict[str, Any] | None:
        return self._describe_locator(self.page.locator(f"aria-ref={ref}"))

    def _describe_locator(self, target: PWLocator) -> dict[str, Any] | None:
        try:
            return target.evaluate(_DESCRIBE_JS)
        except PlaywrightError:
            return None

    def describe(self, element: Element, *, shown: bool = False) -> Element:
        """Fill in the durable descriptors for one element, by reading the page.

        Done here rather than during `snapshot` because it costs a round trip each, and
        only the elements actually acted on ever need them. A ref is good for one snapshot;
        these are what get written down.

        `shown=True` describes the first match that is on screen, not the first in the page:
        a saved `wait text "..."` was written down as the hidden copy of those words that a
        page kept earlier (another tab's report), and then waited on it for ever.
        """
        target = self.locate(element, one=not shown)
        described = self._describe_locator(target.filter(visible=True).first if shown else target)
        if not described:
            return element

        # Never overwrite a selector the caller wrote themselves. Theirs is anchored to
        # meaning; the one computed here is a positional path like
        # `div > div > div:nth-of-type(2)`, which breaks the moment a tile is added above
        # it. Keep both, theirs first — that is the whole point of ranked locators.
        if element.selector:
            element.fallback_css = described.get("css") or ""
            described.pop("css", None)

        for key, value in described.items():
            if value is not None and hasattr(element, key):
                setattr(element, key, value)
        return element

    def showing(self, text: str) -> tuple[int, Element | None]:
        """How many elements say exactly this, and the first of them, described durably.

        Used at save time to answer a question Dejo cannot otherwise answer: the caller
        HAS the value — it is about to report it — but Dejo never saw a read that produced
        it, so the trail would arrive at the page and hand back nothing.

        Located by the text once, and then stored by STRUCTURE. The text is a price or a
        count and will be different tomorrow; the css path, the test id and the role will
        not. Storing "the element that said £45.17" would stop working the moment the price
        moved, which is the whole reason that value is worth reading.

        Several matches are reported rather than refused, and that is a deliberate
        difference from an ambiguous CLICK, which is always refused. A wrong click does
        something — it presses another row's delete button — while every element matching
        this text shows the SAME value today. A product page listing its price twice, once
        in the header and once in a tax table, is the ordinary case. The caller is told how
        many matched and which one was kept, so a wrong pick is visible and correctable;
        refusing instead would leave the trail answering nothing, which is certain to be
        useless rather than merely possibly wrong.
        """
        try:
            found = self.page.get_by_text(text, exact=True)
            matches = found.count()
        except PlaywrightError:
            return 0, None
        if matches == 0:
            return 0, None

        described = self._describe_locator(found.first)
        if not described:
            return matches, None

        # The text is deliberately NOT kept as the element's name. `distill` builds a
        # locator out of the name, so keeping it would store "the element reading £45.17"
        # — a locator that misses the moment the price changes, which is the day the value
        # is most worth reading. Structure only: css, test id, role, label.
        element = Element(ref="", role="", name="")
        for key, value in described.items():
            if value is not None and hasattr(element, key):
                setattr(element, key, value)
        return matches, element

    def readable_text(self, limit: int = MAX_TEXT_CHARS) -> str:
        """What the page says, tidied and cut short.

        Blank lines collapsed, and cut at a line break rather than mid-word so the result
        reads like text instead of a truncated blob.
        """
        newline = "\n"
        lines = [line.strip() for line in self.text().splitlines()]
        tidy = newline.join(line for line in lines if line)
        if len(tidy) <= limit:
            return tidy

        cut = tidy[:limit]
        edge = cut.rfind(newline)
        trimmed = cut[:edge] if edge > limit // 2 else cut
        return trimmed + newline + "…"

    def resolve(
        self,
        locator: Locator,
        *,
        timeout_ms: int = LOCATOR_WAIT_MS,
        visible: bool = True,
        every: bool = False,
    ) -> PWLocator | None:
        """Turn a stored locator back into something on the page, or None if it misses.

        Returning None rather than raising is deliberate: a miss is normal and expected
        information here, not an error. It is how drift gets noticed.

        `visible=False` is for READING. You cannot click what you cannot see, but you can
        certainly read it — and requiring visibility for reads made a trail that could be
        RECORDED impossible to REPLAY. FastAPI's documentation hides its `h1` and draws a
        styled title elsewhere: the cold run read "FastAPI" happily, and every replay of
        that same step reported the trail had gone stale.
        """
        try:
            found = self._to_playwright(locator)
            if found is None:
                return None
            # "visible", not "attached", for anything being acted on. Attached only means
            # the element exists in the page — which is already true while it is sliding
            # into place and cannot yet receive a click. Visible also waits for it to
            # stop moving.
            found.first.wait_for(state="visible" if visible else "attached", timeout=timeout_ms)
            # Every match, for a read that is about all of them (a count, every row).
            return found if every else found.first
        except PlaywrightError:
            # Playwright's own base error, which a timeout is a subclass of. This used to
            # read `(PWTimeout, Exception)`, where the second clause swallowed everything —
            # including a real bug in `_to_playwright` — and reported it as ordinary drift.
            return None

    def _to_playwright(self, locator: Locator) -> PWLocator | None:
        """Turn one stored locator back into a Playwright locator, refinements applied."""
        base = self._base_locator(locator)
        if base is None:
            return None
        if locator.has_text:
            base = base.filter(has_text=locator.has_text)
        if locator.nth is not None:
            base = base.nth(locator.nth)
        return base

    def _base_locator(self, locator: Locator) -> PWLocator | None:
        # An element inside an iframe is invisible to `page.locator`, so a locator that
        # named a frame has to be resolved through that frame.
        page: Any = self.page.frame_locator(locator.frame) if locator.frame else self.page
        if locator.kind == "css":
            return page.locator(locator.value)
        exact = locator.exact
        if locator.kind == "text":
            return page.get_by_text(locator.value, exact=exact)
        if locator.kind == "label":
            return page.get_by_label(locator.value, exact=exact)
        if locator.kind == "placeholder":
            return page.get_by_placeholder(locator.value, exact=exact)
        if locator.kind == "title":
            return page.get_by_title(locator.value, exact=exact)
        if locator.kind == "alt":
            return page.get_by_alt_text(locator.value, exact=exact)
        if locator.kind == "test_id":
            # Not `get_by_test_id`: that reads one globally configured attribute name, and
            # real sites use data-testid, data-test-id, data-test, data-qa and data-cy. The
            # name is stored with the value, so this matches whichever the site actually
            # uses without any global setting.
            name, _, wanted = locator.value.partition("=")
            if not wanted:
                return None
            return page.locator(f"[{name}={json.dumps(wanted)}]")
        if locator.kind == "role":
            role, _, name = locator.value.partition("|")
            if locator.include_hidden:
                named = {"name": name, "exact": exact} if name else {}
                found = page.get_by_role(role, include_hidden=True, **named)  # type: ignore[arg-type]
                return found.filter(visible=True)
            if not name:
                return page.get_by_role(role)  # type: ignore[arg-type]
            return page.get_by_role(role, name=name, exact=exact)  # type: ignore[arg-type]
        if locator.kind == "structural" and locator.value.startswith("href="):
            path = locator.value[len("href=") :].replace('"', "")
            # Exact path, optionally followed by a query string or fragment.
            return page.locator(f'[href="{path}"], [href^="{path}?"], [href^="{path}#"]')
        return None

    def locate(self, element: Element, *, one: bool = True) -> PWLocator:
        """Turn an element into something Playwright can act on.

        `aria-ref` resolves through shadow roots and across frame boundaries on its own, so
        nothing here needs to know where the element lives. That is only true within the
        snapshot the ref came from — which is why acting always re-reads it, and why refs
        never reach memory.

        An element named by a CSS selector instead is resolved by that selector. Dashboards
        keep their numbers in plain `div`s with no role, which get no ref at all.

        `one=False` hands back EVERY match instead of the first. Only `count` and
        `all_text` ask for that, and they have to: taking `.first` for them meant `count`
        could never answer anything but 0 or 1, while its own description promised "how
        many elements match — there are 3 unpaid invoices". It had been quietly answering
        1 for every list on every page.
        """
        if element.found_by is not None:
            found = self._to_playwright(element.found_by)
            if found is None:
                raise NoSuchElement(f"{element.ref} is not something this page can be asked for")
            return found.first if one else found
        if element.selector:
            everything = self.page.locator(element.selector)
            return everything.first if one else everything
        return self.page.locator(f"aria-ref={element.aria_ref or element.ref}").first

    def await_url_change(self, was: str, timeout_ms: int = SPA_NAV_GRACE_MS) -> bool:
        """Give a client-side navigation time to show up in the address bar.

        A single-page app calls `preventDefault` and then `pushState`, so the URL changes
        AFTER the handler returns. Reading it immediately says nothing moved — which is how
        Dejo came to report `navigated: false` on a link that had worked perfectly, and
        would have recorded the old address as that step's postcondition, wrong for ever.

        Returns the moment the address differs, so a click that genuinely goes nowhere is
        the only one that pays the whole wait.
        """
        waited = 0
        while waited < timeout_ms:
            if self.page.url != was:
                return True
            with suppress(PlaywrightError):
                self.page.wait_for_timeout(SPA_NAV_POLL_MS)
            waited += SPA_NAV_POLL_MS
        return self.page.url != was

    def wait_until_address_still(
        self, still_ms: int = SPA_NAV_GRACE_MS, timeout_ms: int = 4000
    ) -> None:
        """Wait until the address has stopped changing for `still_ms`.

        "The network went quiet" is not enough after a click: an app that redirects on a
        timer (pushState a beat after a sign-in) makes no request at all, so the page is
        already idle while the redirect is still to come. macOS CI caught this, where a run
        returned on the sign-in page because the 120 ms redirect had not fired yet.
        """
        seen = self.page.url
        still = waited = 0
        while still < still_ms and waited < timeout_ms:
            with suppress(PlaywrightError):
                self.page.wait_for_timeout(SPA_NAV_POLL_MS)
            waited += SPA_NAV_POLL_MS
            now = self.page.url
            still = 0 if now != seen else still + SPA_NAV_POLL_MS
            seen = now

    def settle(self) -> None:
        """Let the page catch up after an action.

        Runs after every action rather than after a chosen few. The old code waited only
        after `click` and `press`, so a `select` that navigated was never waited for and
        the next snapshot could be read from the page being replaced.
        """
        # Navigating away mid-wait is normal, not a failure. The next call re-reads
        # whatever page we landed on.
        with suppress(PlaywrightError):
            self.page.wait_for_load_state("domcontentloaded")
        self.flush_downloads()

    def settle_until_still(self, timeout_ms: int = STILL_WAIT_MS) -> None:
        """Wait until the page has finished what the last step started (see STILL_WAIT_MS).

        `settle()` is not enough: a form sent with fetch loads nothing, so
        `domcontentloaded` has long fired, and Playwright's `networkidle` stays true once
        the first load reached it. Polling through `wait_for_timeout` keeps Playwright
        handling the page's events, which is what moves the requests in and out."""
        still = waited = 0
        shape: str | None = None
        while still < STILL_FOR_MS and waited < timeout_ms:
            with suppress(PlaywrightError):
                self.page.wait_for_timeout(STILL_POLL_MS)
            waited += STILL_POLL_MS
            try:
                now = self.page.evaluate(_PAGE_SHAPE)
            except PlaywrightError:
                now = None  # the page is being replaced: not still
            busy = bool(getattr(self.page, "_dejo_in_flight", ()))
            still = still + STILL_POLL_MS if (now is not None and now == shape and not busy) else 0
            shape = now
        self.settle()

    def tabs_opened_since(self, before: list[Page]) -> list[str]:
        """The tabs opened since `before`, as `host/path (title)`, each given a moment to
        load first: a popup starts as about:blank."""
        named = []
        for tab in [tab for tab in self.tabs if tab not in before and not tab.is_closed()]:
            with suppress(PlaywrightError):
                tab.wait_for_load_state("domcontentloaded", timeout=TAB_LOAD_MS)
            try:
                where, title = urlparse(tab.url), tab.title()
            except PlaywrightError:
                continue
            named.append(f"{where.netloc}{where.path}" + (f" ({title})" if title else ""))
        return named

    def held_back(self, element: Element) -> list[tuple[str, str]]:
        """The fields the browser would not send a form with, if `element` sent it now."""
        try:
            found = self.locate(element).evaluate(_HELD_BACK_JS, timeout=HELD_BACK_WAIT_MS)
            return [tuple(pair) for pair in found]
        except (PlaywrightError, NoSuchElement):
            return []

    def faded(self, target: PWLocator) -> bool:
        """Is this element gone to the eye, though still in the page? See `_FADED_JS`."""
        try:
            return bool(target.evaluate(_FADED_JS, timeout=HELD_BACK_WAIT_MS))
        except PlaywrightError:
            # Gone from the page while being asked: that is gone.
            return True

    def leaves_on_its_own(self, target: PWLocator) -> bool:
        """Give an element in a toast or a pinned banner a moment to leave after a press.

        True when it went (removed, hidden or faded) within LEAVE_WAIT_MS. False at once for
        anything that is not in such a thing, so an ordinary press never pays the wait."""
        try:
            if not target.evaluate(_PASSING_JS, timeout=HELD_BACK_WAIT_MS):
                return False
        except PlaywrightError:
            return True
        waited = 0
        while waited < LEAVE_WAIT_MS:
            if target.count() == 0 or self.faded(target):
                return True
            with suppress(PlaywrightError):
                self.page.wait_for_timeout(LEAVE_POLL_MS)
            waited += LEAVE_POLL_MS
        return target.count() == 0 or self.faded(target)

    def modal_dialogs(self, aria_refs: list[str]) -> frozenset[str]:
        """Which of these dialogs are modal: `aria-modal`, or a <dialog> opened as one."""
        modal = set()
        for aria_ref in aria_refs:
            with suppress(PlaywrightError):
                if self.page.locator(f"aria-ref={aria_ref}").evaluate(_IS_MODAL_JS):
                    modal.add(aria_ref)
        return frozenset(modal)

    def icon_names(self, aria_refs: list[str]) -> dict[str, str]:
        """What each nameless control is, by Playwright ref, where the page says: `shows
        "Continue with Github"` or `icon: github`. See ICON_WORDS."""
        named: dict[str, str] = {}
        for aria_ref in aria_refs[:ICONS_NAMED]:
            try:
                seen = self.page.locator(f"aria-ref={aria_ref}").evaluate(_ICON_JS)
            except PlaywrightError:
                continue
            name = _icon_name(seen["shows"], seen["said"], seen["marks"])
            if name:
                named[aria_ref] = name
        return named

    def page_state(self) -> str:
        """What the page holds, in short: how many elements, how many words, and what every
        field holds. Two equal answers mean nothing on the page was changed in between."""
        try:
            return str(self.page.evaluate(_PAGE_STATE_JS))
        except PlaywrightError:
            return ""

    def watch_for_messages(self) -> None:
        """Start keeping what the page says for a moment (see MESSAGE_PLACES), and every
        request that fails: a form that fails on the server often says nothing on the page
        at all (mcpserver.dev's dialog just stayed open)."""
        self._failed_while_watching = []
        with suppress(PlaywrightError):
            self.page.evaluate(_WATCH_MESSAGES_JS, [MESSAGE_PLACES, MESSAGES_KEPT, MESSAGE_CHARS])

    def messages_seen(self) -> list[str]:
        """What the page said since `watch_for_messages`. Empty when the page was replaced
        since, and then what it says is on the new page for the view to show."""
        try:
            return list(self.page.evaluate(_MESSAGES_SAID_JS))
        except PlaywrightError:
            return []

    def requests_failed(self) -> list[str]:
        """The requests that came back 4xx or 5xx since `watch_for_messages`, as
        `502 POST https://...`, and stop keeping them."""
        failed, self._failed_while_watching = self._failed_while_watching or [], None
        return failed

    def wait_until_quiet(self, timeout_ms: int = QUIET_WAIT_MS) -> None:
        """Wait for the page to stop working, not merely to have arrived.

        `settle()` waits for `domcontentloaded`, which fires long before a JavaScript app
        has drawn anything. That is enough after an action, but not when deciding whether
        a control is genuinely gone or the page simply has not rendered it yet — and
        getting that wrong marks good locators dead and invites a pointless repair.

        Bounded and suppressed on purpose: a page that polls forever never goes quiet,
        and waiting is only ever an improvement here, never a requirement.
        """
        with suppress(PlaywrightError):
            self.page.wait_for_load_state("networkidle", timeout=timeout_ms)

    def captcha_on_page(self) -> str | None:
        """The name of the human check standing in the way, if there is one.

        Asked after a step fails, and while learning after a step lands on a new page.
        "Prove you are human" is not drift and cannot be repaired: the honest answer is to
        say what happened and stop, rather than hand an AI a page it has no way through.
        """
        try:
            if self.page.title().strip().lower().startswith(CHALLENGE_TITLES):
                return "a security check page"
            headings = " ".join(self.page.locator("h1, h2").all_inner_texts()).lower()
        except PlaywrightError:
            return None
        if any(words in headings for words in CHALLENGE_HEADINGS):
            return "a security check page"
        for marker in CAPTCHA_MARKERS:
            try:
                found = self.page.locator(marker)
                # VISIBLE, not merely present. Plenty of ordinary pages carry a dormant
                # captcha widget for a newsletter box or a contact form — the FastAPI docs
                # do — and it sits in the markup invisible, blocking nothing. Counting
                # those made Dejo announce a human check and refuse to work on a site that
                # was answering perfectly well.
                if any(
                    found.nth(index).is_visible()
                    and found.nth(index).evaluate(_ASKS_A_PERSON_JS, CAPTCHA_MIN_PX)
                    for index in range(found.count())
                ):
                    return marker
            except PlaywrightError:
                # A closed or navigating page cannot be asked. That is not a captcha.
                return None
        return None

    def looks_signed_out(self) -> bool:
        """Does this look like we were bounced back to a sign-in page?

        Only ever asked after a step has already failed. A site we deliberately opened at
        its login page must not be mistaken for an expired session.

        Any one of: an address that reads like a sign-in, an identity provider's host, the
        page's own address answered with 401, a password box, or a sign-in form (by its role
        and name, or an email or user name field beside a "Sign in" button).
        """
        address = self.page.url.lower()
        if any(hint in address for hint in _SIGNED_OUT_HINTS) or _sign_in_host(address):
            return True
        if getattr(self.page, "_dejo_document_status", None) == UNAUTHORISED:
            return True
        try:
            if self.page.locator('input[type="password"]').count() > 0:
                return True
            if self.page.get_by_role("form", name=_SIGNS_IN).count() > 0:
                return True
            return bool(self.page.evaluate(_SIGN_IN_FORM_JS))
        except PlaywrightError:
            # A closed or navigating page cannot be asked. That is not a signed-out page.
            return False

    def sign_in_window(self) -> tuple[str, bool] | None:
        """Where a sign-in window is, and whether it still shows a sign-in page.

        None once the person has closed it. A closed page still reports its last address,
        so asking it anything else would read as "no password box here, signed in".
        """
        if self.page.is_closed():
            return None
        return self.page.url, self.still_on_sign_in()

    def still_on_sign_in(self) -> bool:
        """Is this window still showing a sign-in page? Asked when a person says they are done.

        Stricter than `looks_signed_out` about the password box: only a VISIBLE one counts.
        Here a wrong "not signed in" stops a person who has finished, and plenty of
        signed-in pages carry a hidden password field for a change-password dialog.
        """
        address = self.page.url.lower()
        if any(hint in address for hint in _SIGNED_OUT_HINTS):
            return True
        try:
            boxes = self.page.locator('input[type="password"]')
            return any(boxes.nth(index).is_visible() for index in range(boxes.count()))
        except PlaywrightError:
            # A closed or navigating page cannot be asked. That is not a sign-in page.
            return False

    def text(self) -> str:
        """Visible page text, used only for postcondition checks — never sent to a model."""
        try:
            return self.page.inner_text("body")
        except PlaywrightError:
            # Mid-navigation there is no body to read yet. An empty string fails the
            # postcondition, which is the right answer, rather than raising.
            return ""
