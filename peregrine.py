#!/usr/bin/env python3
"""
peregrine - a keyboard-driven web browser for the terminal.

Stdlib only. Tabs, link/field focus, forms, cookies, history, bookmarks,
find-in-page, downloads, and a non-interactive dump mode.

  peregrine                      open the start page
  peregrine news.ycombinator.com open a URL
  peregrine "rust async book"    search the web
  peregrine --dump URL           print the rendered page and exit
  peregrine --links URL          list the links on a page and exit

Press ? inside the browser for keybindings.
"""

import argparse
import curses
import gzip
import json
import os
import re
import ssl
import sys
import zlib
from html.parser import HTMLParser
from http.cookiejar import MozillaCookieJar
from urllib.error import HTTPError, URLError
from email.message import Message
from urllib.parse import quote_plus, unquote, urlencode, urljoin, urlparse
from urllib.request import HTTPSHandler, HTTPCookieProcessor, Request, build_opener

__version__ = "1.0.0"

HOME = os.environ.get("PEREGRINE_HOME") or os.path.expanduser("~/.peregrine")
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36 peregrine/" + __version__)
SEARCH = "https://html.duckduckgo.com/html/?q={}"
START = "https://html.duckduckgo.com/html/"
MAX_BODY = 16 * 1024 * 1024       # compressed response cap
MAX_DECODED = 32 * 1024 * 1024    # decompressed response cap

# style bits
BOLD, UL, LINK, FIELD, DIM, HEAD, MONO = 1, 2, 4, 8, 16, 32, 64


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------

def ensure_home():
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    os.makedirs(os.path.join(HOME, "downloads"), mode=0o700, exist_ok=True)
    for path in (HOME, os.path.join(HOME, "downloads")):
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def load_json(name, default):
    try:
        with open(os.path.join(HOME, name), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def save_json(name, data):
    """Write state atomically so a failed save never truncates the old file."""
    tmp = os.path.join(HOME, ".%s.tmp.%d" % (name, os.getpid()))
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, os.path.join(HOME, name))
        return True
    except Exception as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        print("peregrine: cannot save %s: %s" % (name, e), file=sys.stderr)
        return False


# --------------------------------------------------------------------------
# network
# --------------------------------------------------------------------------

class Page:
    def __init__(self, url, ctype, text, download_path=None, download_size=0):
        self.url = url
        self.ctype = ctype
        self.text = text
        self.download_path = download_path
        self.download_size = download_size


def download_name(disposition, url):
    """Filename for a download: Content-Disposition first, then the URL.

    Server-supplied names are reduced to a basename so a hostile or sloppy
    header cannot write outside the downloads directory.
    """
    name = None
    if disposition:
        msg = Message()
        msg["Content-Disposition"] = disposition
        name = msg.get_filename()
    if not name:
        name = unquote(urlparse(url).path.rsplit("/", 1)[-1])
    name = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = name.replace("\x00", "").strip()
    if name in ("", ".", ".."):
        return "download.bin"
    return name


def open_download(name):
    """Open a new file in the downloads directory, never overwriting.

    Same-name downloads get a numeric suffix: report.pdf, report (1).pdf.
    O_EXCL makes the check-and-create atomic.
    """
    ensure_home()
    stem, ext = os.path.splitext(name)
    for n in range(10000):
        candidate = name if n == 0 else "%s (%d)%s" % (stem, n, ext)
        path = os.path.join(HOME, "downloads", candidate)
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            continue
        return path, os.fdopen(fd, "wb")
    raise OSError("too many downloads named %s" % name)


class ResponseTooLarge(OSError):
    pass


class Fetcher:
    def __init__(self, insecure=False):
        ctx = ssl.create_default_context()
        if insecure:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        self.jar = MozillaCookieJar(os.path.join(HOME, "cookies.txt"))
        try:
            self.jar.load()
        except Exception:
            pass
        self.opener = build_opener(HTTPCookieProcessor(self.jar), HTTPSHandler(context=ctx))

    def save_cookies(self):
        try:
            self.jar.save()
        except Exception:
            pass

    @staticmethod
    def _chunks(resp, enc, limit=None):
        """Yield the response body in pieces, decompressing as it arrives.

        With limit set, raise ResponseTooLarge once the decompressed body
        grows past it, so a hostile page cannot exhaust phone memory.
        """
        total = 0

        def checked(chunk):
            nonlocal total
            total += len(chunk)
            if limit is not None and total > limit:
                raise ResponseTooLarge(
                    "response larger than %d MB, not loaded"
                    % (limit // (1024 * 1024)))
            return chunk

        if "gzip" in enc:
            src = gzip.GzipFile(fileobj=resp)
            while True:
                chunk = src.read(65536)
                if not chunk:
                    return
                yield checked(chunk)
        elif "deflate" in enc:
            decomp = zlib.decompressobj(-zlib.MAX_WBITS)
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out = decomp.decompress(chunk, 65536)
                while out:
                    yield checked(out)
                    out = decomp.decompress(decomp.unconsumed_tail, 65536)
            out = decomp.flush()
            if out:
                yield checked(out)
        else:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    return
                yield checked(chunk)

    def get(self, url, data=None, referer=None, timeout=20,
            save_download=False, sink=None):
        headers = {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
        }
        if referer:
            headers["Referer"] = referer
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = Request(url, data=data, headers=headers)
        resp = self.opener.open(req, timeout=timeout)
        enc = (resp.headers.get("Content-Encoding") or "").lower()
        ctype = (resp.headers.get("Content-Type") or "text/html").lower()
        disposition = resp.headers.get("Content-Disposition") or ""
        final = resp.geturl()
        is_text = (ctype.startswith("text/") or "html" in ctype
                   or "xml" in ctype or "json" in ctype)
        if disposition.lower().startswith("attachment"):
            is_text = False
        if not is_text:
            # Stream downloads to disk (or to the caller's sink) in chunks
            # instead of holding the whole body in memory.
            path = None
            if sink is not None:
                fh = sink
            elif save_download:
                path, fh = open_download(download_name(disposition, final))
            else:
                fh = None
            size = 0
            try:
                for chunk in self._chunks(resp, enc):
                    size += len(chunk)
                    if fh is not None:
                        fh.write(chunk)
            except Exception:
                if path is not None:
                    fh.close()
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                raise
            finally:
                resp.close()
                self.save_cookies()
            if path is not None:
                fh.close()
            return Page(final, ctype, None,
                        download_path=path, download_size=size)
        try:
            body = b"".join(self._chunks(resp, enc, limit=MAX_DECODED))
        except ResponseTooLarge:
            resp.close()
            self.save_cookies()
            raise
        except Exception:
            body = b""
        resp.close()
        self.save_cookies()
        charset = "utf-8"
        m = re.search(r"charset=([\w\-]+)", ctype)
        if m:
            charset = m.group(1)
        else:
            m = re.search(rb'charset=["\']?([\w\-]+)', body[:4096], re.I)
            if m:
                charset = m.group(1).decode("ascii", "replace")
        try:
            text = body.decode(charset, "replace")
        except LookupError:
            text = body.decode("utf-8", "replace")
        return Page(final, ctype, text)


def normalize(target):
    """Turn whatever the user typed into a URL, or a search."""
    t = (target or "").strip()
    if not t:
        return START
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:", t):
        return t
    if t.startswith("/") or t.startswith("./") or t.startswith("~"):
        return "file://" + os.path.abspath(os.path.expanduser(t))
    looks_like_host = re.match(r"^[\w\-.]+\.[a-zA-Z]{2,}(?::\d+)?(/|$|\?)", t)
    if looks_like_host and " " not in t:
        return "https://" + t
    if t.startswith("localhost"):
        return "http://" + t
    return SEARCH.format(quote_plus(t))


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

SKIP_TAGS = {"script", "style", "noscript", "svg", "canvas", "template", "head",
             "iframe", "object", "video", "audio", "map", "picture"}
BLOCK_TAGS = {"p", "div", "section", "article", "header", "footer", "nav", "main",
              "aside", "ul", "ol", "li", "blockquote", "pre", "table", "tr",
              "form", "figure", "figcaption", "dl", "dt", "dd", "address",
              "fieldset", "details", "summary", "h1", "h2", "h3", "h4", "h5", "h6"}
HEADINGS = {"h1": "# ", "h2": "## ", "h3": "### ", "h4": "#### ", "h5": "##### ", "h6": "###### "}


class Renderer(HTMLParser):
    """Turns HTML into lines of styled spans: (text, style, link_id, field_id)."""

    def __init__(self, base_url, width, values=None):
        super().__init__(convert_charrefs=True)
        self.base = base_url
        self.width = max(20, width)
        self.values = values or {}
        self.title = ""
        self.lines = []
        self.links = []
        self.fields = []
        self.forms = []
        self.cur = []
        self.col = 0
        self.indent = 0
        self.style = 0
        self.link = None
        self.skip = 0
        self.pre = 0
        self.in_title = False
        self.in_textarea = None
        self.in_select = None
        self.list_stack = []
        self.form_stack = []
        self.cell = 0
        self._pending_button = None
        self.pending_space = False

    # ---- low level line building -----------------------------------------

    def _put(self, text, style=None, field=None):
        if not text:
            return
        st = self.style if style is None else style
        self.cur.append((text, st, self.link, field))
        self.col += len(text)

    def _at_start(self):
        return not any(sp[0].strip() for sp in self.cur)

    def _sp(self):
        """Emit a space carried over from a previous text node."""
        if self.pending_space:
            self.pending_space = False
            if not self._at_start() and self.col < self.width:
                self._put(" ", 0)

    def _flush(self):
        self.lines.append(self.cur)
        self.cur = []
        self.col = 0
        self.pending_space = False
        if self.indent:
            self._put(" " * self.indent, 0)

    def _blank(self):
        self.pending_space = False
        if self._has_content():
            self._flush()
        elif self.cur:
            self.cur = []
            self.col = 0
            if self.indent:
                self._put(" " * self.indent, 0)
        if self.lines and self._blank_line(self.lines[-1]):
            return
        if not self.lines:
            return
        self.lines.append([])

    @staticmethod
    def _blank_line(line):
        return not any(sp[0].strip() for sp in line)

    def _has_content(self):
        return any(sp[0].strip() for sp in self.cur)

    def _newline(self):
        self.pending_space = False
        if self._has_content() or self.pre:
            self._flush()
        else:
            self.cur = []
            self.col = 0
            if self.indent:
                self._put(" " * self.indent, 0)

    def _word(self, word, style=None, field=None):
        if self.col + len(word) > self.width and not self._at_start():
            self._flush()
        while len(word) > max(8, self.width - self.indent):
            take = max(1, self.width - self.col)
            self._put(word[:take], style, field)
            word = word[take:]
            self._flush()
        self._put(word, style, field)

    def _write(self, text, style=None, field=None):
        """Wrapped text writer. Text is already whitespace-normalized."""
        if not text:
            return
        for i, word in enumerate(text.split(" ")):
            if i:
                self.pending_space = True
            if not word:
                continue
            self._sp()
            self._word(word, style, field)

    # ---- parser callbacks -------------------------------------------------

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag in SKIP_TAGS:
            if tag != "head":
                self.skip += 1
            return
        if self.skip:
            return

        if tag == "title":
            self.in_title = True
        elif tag == "br":
            self._newline()
        elif tag == "hr":
            self._blank()
            self._put("-" * min(self.width - self.indent, 60), DIM)
            self._flush()
        elif tag in HEADINGS:
            self._blank()
            self.style |= BOLD | HEAD
            self._put(HEADINGS[tag], DIM)
        elif tag in ("b", "strong"):
            self.style |= BOLD
        elif tag in ("i", "em", "cite"):
            self.style |= UL
        elif tag in ("code", "kbd", "samp", "tt"):
            self.style |= MONO
        elif tag == "pre":
            self._blank()
            self.pre += 1
            self._pre_fresh = True
            self.style |= MONO
        elif tag == "a" and a.get("href"):
            href = a["href"].strip()
            if not href.startswith("javascript:"):
                try:
                    url = urljoin(self.base, href)
                except Exception:
                    url = href
                self._sp()
                self.link = len(self.links)
                self.links.append(url)
                self._put("[%d]" % self.link, DIM)
                self.style |= LINK | UL
        elif tag == "img":
            alt = re.sub(r"\s+", " ", a.get("alt", "")).strip()
            src = a.get("src", "")
            label = alt or (os.path.basename(urlparse(src).path) if src else "image")
            self._sp()
            self._write("[%s]" % (label[:40] or "image"), self.style | DIM)
            self.pending_space = True
        elif tag in ("ul", "ol"):
            self._blank()
            self.list_stack.append([tag, 0])
            self.indent += 2
        elif tag == "li":
            self._newline()
            if self.list_stack:
                kind = self.list_stack[-1]
                kind[1] += 1
                marker = "*" if kind[0] == "ul" else "%d." % kind[1]
            else:
                marker = "*"
            self._put(marker, DIM)
            self.pending_space = True
        elif tag == "blockquote":
            self._blank()
            self.indent += 2
        elif tag in ("dd",):
            self._newline()
            self.indent += 2
        elif tag == "table":
            self._blank()
        elif tag == "tr":
            self._newline()
            self.cell = 0
        elif tag in ("td", "th"):
            if self.cell:
                self._put(" | ", DIM)
            self.cell += 1
            if tag == "th":
                self.style |= BOLD
        elif tag == "form":
            self._blank()
            action = urljoin(self.base, a.get("action") or self.base)
            self.form_stack.append(len(self.forms))
            self.forms.append({"action": action,
                               "method": (a.get("method") or "get").lower(),
                               "fields": []})
        elif tag == "input":
            self._input(a)
        elif tag == "button":
            fid = self._field("submit", a.get("name"), a.get("value") or "", label="")
            self.style |= FIELD
            self._pending_button = fid
        elif tag == "textarea":
            fid = self._field("text", a.get("name"), "")
            self.in_textarea = fid
        elif tag == "select":
            fid = self._field("select", a.get("name"), "")
            self.fields[fid]["options"] = []
            self.in_select = fid
        elif tag == "option":
            if self.in_select is not None:
                self.fields[self.in_select]["options"].append(
                    {"value": a.get("value"), "label": "", "selected": "selected" in a})
        elif tag in BLOCK_TAGS:
            self._blank()

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() not in ("br", "img", "input", "hr"):
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in SKIP_TAGS:
            if tag != "head" and self.skip:
                self.skip -= 1
            return
        if self.skip:
            return
        if tag == "title":
            self.in_title = False
        elif tag in HEADINGS:
            self.style &= ~(BOLD | HEAD)
            self._blank()
        elif tag in ("b", "strong"):
            self.style &= ~BOLD
        elif tag in ("i", "em", "cite"):
            self.style &= ~UL
        elif tag in ("code", "kbd", "samp", "tt"):
            self.style &= ~MONO
        elif tag == "pre":
            self.pre = max(0, self.pre - 1)
            self.style &= ~MONO
            self._blank()
        elif tag == "a":
            self.link = None
            self.style &= ~(LINK | UL)
        elif tag in ("ul", "ol"):
            if self.list_stack:
                self.list_stack.pop()
            self.indent = max(0, self.indent - 2)
            self._blank()
        elif tag == "blockquote" or tag == "dd":
            self.indent = max(0, self.indent - 2)
            self._blank()
        elif tag in ("td", "th"):
            self.style &= ~BOLD
        elif tag in ("li", "tr"):
            self._newline()
        elif tag == "form":
            if self.form_stack:
                self.form_stack.pop()
            self._blank()
        elif tag == "textarea":
            self.in_textarea = None
        elif tag == "select":
            if self.in_select is not None:
                self._draw_select(self.in_select)
            self.in_select = None
        elif tag == "button":
            fid = getattr(self, "_pending_button", None)
            self.style &= ~FIELD
            if fid is not None:
                label = self.fields[fid].get("label") or "Submit"
                self._put("[ %s ]" % label.strip()[:24], FIELD | BOLD, fid)
                self._pending_button = None
        elif tag in BLOCK_TAGS:
            self._blank()

    def handle_data(self, data):
        if self.skip or not data:
            return
        if self.in_title:
            self.title += data
            return
        if self.in_select is not None:
            opts = self.fields[self.in_select]["options"]
            if opts:
                opts[-1]["label"] = (opts[-1]["label"] + data).strip()
            return
        if self.in_textarea is not None:
            f = self.fields[self.in_textarea]
            f["value"] = (f["value"] + data).strip()
            return
        if getattr(self, "_pending_button", None) is not None:
            f = self.fields[self._pending_button]
            f["label"] = (f.get("label", "") + data).strip()
            return
        if self.pre:
            if getattr(self, "_pre_fresh", False):
                self._pre_fresh = False
                data = data[1:] if data.startswith("\n") else data
            chunks = data.split("\n")
            for i, part in enumerate(chunks):
                if i:
                    self._flush()
                if part:
                    self._put(part.replace("\t", "    "))
            return
        text = re.sub(r"\s+", " ", data)
        if text == " ":
            self.pending_space = True
            return
        if text.startswith(" "):
            self.pending_space = True
        trailing = text.endswith(" ")
        self._write(text.strip())
        if trailing:
            self.pending_space = True

    # ---- form helpers -----------------------------------------------------

    def _field(self, kind, name, value, label=""):
        fid = len(self.fields)
        f = {"kind": kind, "name": name or "", "value": value or "",
             "form": self.form_stack[-1] if self.form_stack else None,
             "checked": False, "options": None, "label": label}
        self.fields.append(f)
        if f["form"] is not None:
            self.forms[f["form"]]["fields"].append(fid)
        if fid in self.values:
            v = self.values[fid]
            if kind in ("checkbox", "radio"):
                f["checked"] = bool(v)
            else:
                f["value"] = v
        return fid

    def _input(self, a):
        self._sp()
        kind = (a.get("type") or "text").lower()
        name = a.get("name")
        value = a.get("value", "")
        if kind == "hidden":
            self._field("hidden", name, value)
            return
        fid = self._field(kind, name, value)
        f = self.fields[fid]
        if kind in ("checkbox", "radio"):
            if fid not in self.values:
                f["checked"] = "checked" in a
            box = "[x]" if f["checked"] else "[ ]"
            self._put(box, FIELD, fid)
        elif kind in ("submit", "image", "button", "reset"):
            label = value or ("Search" if kind == "image" else "Submit")
            f["label"] = label
            self._put("[ %s ]" % label[:24], FIELD | BOLD, fid)
        else:
            shown = f["value"]
            if kind == "password":
                shown = "*" * len(shown)
            width = max(14, min(30, len(shown) + 4))
            self._put("[" + shown.ljust(width)[:width] + "]", FIELD | UL, fid)
        self.pending_space = True

    def _draw_select(self, fid):
        self._sp()
        f = self.fields[fid]
        opts = f["options"] or []
        if fid not in self.values:
            sel = next((o for o in opts if o["selected"]), opts[0] if opts else None)
            if sel:
                f["value"] = sel["value"] if sel["value"] is not None else sel["label"]
        label = next((o["label"] for o in opts
                      if (o["value"] if o["value"] is not None else o["label"]) == f["value"]),
                     f["value"])
        self._put("[ %s v ]" % (label or "select")[:24], FIELD, fid)
        self.pending_space = True

    # ---- output -----------------------------------------------------------

    def finish(self):
        if self._has_content():
            self._flush()
        while self.lines and self._blank_line(self.lines[-1]):
            self.lines.pop()
        self.title = re.sub(r"\s+", " ", self.title).strip()
        return self


def render_html(html_text, base_url, width, values=None):
    r = Renderer(base_url, width, values)
    try:
        r.feed(html_text)
        r.close()
    except Exception:
        pass
    return r.finish()


def render_plain(text, width):
    r = Renderer("", width)
    for para in text.split("\n"):
        r.style = MONO
        for chunk in [para[i:i + width] for i in range(0, max(len(para), 1), width)]:
            r._put(chunk)
            r._flush()
    r.title = ""
    return r.finish()


def line_text(line):
    return "".join(sp[0] for sp in line).rstrip()


# --------------------------------------------------------------------------
# tabs
# --------------------------------------------------------------------------

class Tab:
    def __init__(self):
        self.entries = []          # history stack of dicts
        self.idx = -1
        self.doc = None
        self.scroll = 0
        self.sel = -1
        self.focus = []
        self.matches = []
        self.match_i = 0

    @property
    def entry(self):
        return self.entries[self.idx] if 0 <= self.idx < len(self.entries) else None

    @property
    def url(self):
        e = self.entry
        return e["url"] if e else "about:blank"

    @property
    def title(self):
        e = self.entry
        if not e:
            return "new tab"
        return e.get("title") or urlparse(e["url"]).netloc or e["url"]

    def push(self, entry):
        del self.entries[self.idx + 1:]
        self.entries.append(entry)
        self.idx = len(self.entries) - 1


# --------------------------------------------------------------------------
# browser
# --------------------------------------------------------------------------

HELP = """
 peregrine %s  -  keybindings

 NAVIGATION                      TABS
  Enter    follow link / field    t   new tab
  Tab      next link              w   close tab
  S-Tab    previous link          ]   next tab
  j k      scroll line            [   previous tab
  d u      scroll half page       1-9 jump to tab (with g prefix: g1)
  Space    page down
  g g      top of page           FORMS
  G        bottom of page         Enter  edit field / press button
  H        back                   Space  toggle checkbox
  L        forward                s      submit the focused form
  r        reload
  o        open URL or search     PAGE
  O        open in new tab        /   find in page
  m        bookmark this page     n N next / previous match
  M        bookmarks              y   copy URL to the status bar
  h        history                V   view source
  ?        this help              q   close tab (Q quits)
""" % __version__


class Browser:
    def __init__(self, stdscr, fetcher, start_urls):
        self.scr = stdscr
        self.fetch = fetcher
        self.tabs = []
        self.ti = 0
        self.msg = ""
        self.last_find = ""
        self.bookmarks = load_json("bookmarks.json", [])
        self.history = load_json("history.json", [])
        self.typed = load_json("typed.json", [])
        curses.curs_set(0)
        self.scr.keypad(True)
        self.init_colors()
        for u in (start_urls or [START]):
            self.new_tab(u)
        if not self.tabs:
            self.new_tab(START)

    # ---- chrome ----------------------------------------------------------

    def init_colors(self):
        self.color = {}
        if not curses.has_colors():
            return
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except Exception:
            bg = curses.COLOR_BLACK
        pairs = [("link", curses.COLOR_CYAN), ("head", curses.COLOR_YELLOW),
                 ("dim", curses.COLOR_BLUE), ("field", curses.COLOR_GREEN),
                 ("bar", curses.COLOR_MAGENTA), ("warn", curses.COLOR_RED)]
        for i, (name, fg) in enumerate(pairs, start=1):
            try:
                curses.init_pair(i, fg, bg)
                self.color[name] = curses.color_pair(i)
            except Exception:
                self.color[name] = 0

    def attr_for(self, style):
        a = curses.A_NORMAL
        if style & BOLD:
            a |= curses.A_BOLD
        if style & LINK:
            a |= self.color.get("link", 0) | curses.A_UNDERLINE
        elif style & FIELD:
            a |= self.color.get("field", 0)
        elif style & HEAD:
            a |= self.color.get("head", 0)
        elif style & DIM:
            a |= self.color.get("dim", 0) | curses.A_DIM
        elif style & UL:
            a |= curses.A_UNDERLINE
        elif style & MONO:
            a |= curses.A_DIM
        return a

    @property
    def tab(self):
        return self.tabs[self.ti]

    @property
    def size(self):
        h, w = self.scr.getmaxyx()
        return h, w

    @property
    def body_h(self):
        return max(1, self.size[0] - 2)

    # ---- loading ---------------------------------------------------------

    def new_tab(self, url=None, background=False):
        tab = Tab()
        self.tabs.append(tab)
        if not background:
            self.ti = len(self.tabs) - 1
        if url:
            target = self.tabs[-1] if background else tab
            keep, self.ti = self.ti, self.tabs.index(target)
            self.load(url)
            if background:
                self.ti = keep

    def load(self, url, data=None, push=True, referer=None):
        url = normalize(url)
        self.status("loading %s ..." % url[:60], flush=True)
        try:
            page = self.fetch.get(url, data=data, referer=referer,
                                  save_download=True)
        except HTTPError as e:
            body = ""
            try:
                body = e.read(MAX_BODY + 1)[:MAX_BODY].decode("utf-8", "replace")
            except Exception:
                pass
            if body and len(body) > 40:
                page = Page(url, "text/html", body)
                self.msg = "HTTP %s" % e.code
            else:
                self.msg = "HTTP %s %s" % (e.code, e.reason)
                self.draw()
                return
        except (URLError, OSError, ValueError) as e:
            self.msg = "cannot load: %s" % getattr(e, "reason", e)
            self.draw()
            return
        if page.download_path is not None:
            self.msg = "saved %s (%d KB)" % (page.download_path,
                                             page.download_size // 1024)
            self.draw()
            return
        entry = {"url": page.url, "src": page.text, "ctype": page.ctype,
                 "values": {}, "scroll": 0, "sel": -1, "title": ""}
        tab = self.tab
        if push:
            tab.push(entry)
        else:
            tab.entries[tab.idx] = entry
        tab.scroll = 0
        tab.sel = -1
        self.rerender()
        entry["title"] = tab.doc.title if tab.doc else ""
        self.remember(page.url, entry["title"])
        self.msg = self.msg or ""
        self.draw()

    def remember(self, url, title):
        self.history = [h for h in self.history if h.get("url") != url]
        self.history.insert(0, {"url": url, "title": title})
        del self.history[500:]
        save_json("history.json", self.history)

    def rerender(self):
        tab = self.tab
        e = tab.entry
        if not e:
            tab.doc = None
            return
        w = max(20, self.size[1])
        if "html" in e["ctype"] or "xml" in e["ctype"]:
            doc = render_html(e["src"], e["url"], w, e["values"])
        else:
            doc = render_plain(e["src"], w)
        tab.doc = doc
        tab.focus = self.build_focus(doc)
        if tab.sel >= len(tab.focus):
            tab.sel = len(tab.focus) - 1

    @staticmethod
    def build_focus(doc):
        seen_l, seen_f, focus = set(), set(), []
        for n, line in enumerate(doc.lines):
            for text, style, link, field in line:
                if field is not None and field not in seen_f:
                    if doc.fields[field]["kind"] != "hidden":
                        seen_f.add(field)
                        focus.append(("field", field, n))
                elif link is not None and link not in seen_l:
                    seen_l.add(link)
                    focus.append(("link", link, n))
        return focus

    # ---- drawing ---------------------------------------------------------

    def status(self, text, flush=False):
        h, w = self.size
        try:
            self.scr.move(h - 1, 0)
            self.scr.clrtoeol()
            self.scr.addnstr(h - 1, 0, text, w - 1, self.color.get("bar", 0))
            if flush:
                self.scr.refresh()
        except curses.error:
            pass

    def draw(self):
        self.scr.erase()
        h, w = self.size
        tab = self.tab
        # tab bar
        x = 0
        for i, t in enumerate(self.tabs):
            label = " %d %s " % (i + 1, t.title[:18])
            attr = curses.A_REVERSE | curses.A_BOLD if i == self.ti else self.color.get("dim", 0)
            if x + len(label) >= w:
                break
            try:
                self.scr.addnstr(0, x, label, w - x - 1, attr)
            except curses.error:
                pass
            x += len(label)
        try:
            self.scr.addnstr(0, x, " " * max(0, w - x - 1), w - x - 1, curses.A_UNDERLINE)
        except curses.error:
            pass
        # body
        doc = tab.doc
        sel_kind, sel_id = (None, None)
        if 0 <= tab.sel < len(tab.focus):
            sel_kind, sel_id, _ = tab.focus[tab.sel]
        if doc:
            for row in range(self.body_h):
                n = tab.scroll + row
                if n >= len(doc.lines):
                    break
                col = 0
                for text, style, link, field in doc.lines[n]:
                    if col >= w - 1:
                        break
                    attr = self.attr_for(style)
                    if sel_kind == "link" and link == sel_id and link is not None:
                        attr |= curses.A_REVERSE
                    if sel_kind == "field" and field == sel_id and field is not None:
                        attr |= curses.A_REVERSE
                    if n in tab.matches and self.last_find and self.last_find.lower() in text.lower():
                        attr |= curses.A_BOLD
                    try:
                        self.scr.addnstr(row + 1, col, text, w - col - 1, attr)
                    except curses.error:
                        pass
                    col += len(text)
        # status
        total = len(doc.lines) if doc else 0
        pct = 100 if total <= self.body_h else min(100, int(100 * (tab.scroll + self.body_h) / total))
        left = self.msg if self.msg else tab.url
        right = " %d%% %d/%d " % (pct, self.ti + 1, len(self.tabs))
        line = left[:max(0, w - len(right) - 2)].ljust(max(0, w - len(right) - 1)) + right
        self.status(line)
        self.msg = ""
        self.scr.refresh()

    # ---- prompts ---------------------------------------------------------

    def prompt(self, label, initial=""):
        h, w = self.size
        buf = list(initial)
        curses.curs_set(1)
        try:
            while True:
                text = label + "".join(buf)
                self.status(text[-(w - 2):])
                self.scr.move(h - 1, min(len(text), w - 2))
                self.scr.refresh()
                ch = self.scr.getch()
                if ch in (10, 13, curses.KEY_ENTER):
                    return "".join(buf)
                if ch == 27:
                    return None
                if ch in (curses.KEY_BACKSPACE, 127, 8):
                    if buf:
                        buf.pop()
                    continue
                if ch == 21:  # ctrl-u
                    buf = []
                    continue
                if ch == curses.KEY_RESIZE:
                    h, w = self.size
                    continue
                if 32 <= ch < 127:
                    buf.append(chr(ch))
                elif ch > 127:
                    try:
                        buf.append(chr(ch))
                    except ValueError:
                        pass
        finally:
            curses.curs_set(0)

    def menu(self, title, items):
        """items: list of (label, value). Returns value or None."""
        if not items:
            self.msg = "nothing here yet"
            return None
        pos, top = 0, 0
        while True:
            h, w = self.size
            self.scr.erase()
            self.scr.addnstr(0, 0, " %s " % title, w - 1, curses.A_REVERSE | curses.A_BOLD)
            rows = h - 2
            if pos < top:
                top = pos
            if pos >= top + rows:
                top = pos - rows + 1
            for i in range(rows):
                k = top + i
                if k >= len(items):
                    break
                attr = curses.A_REVERSE if k == pos else curses.A_NORMAL
                self.scr.addnstr(i + 1, 0, " " + items[k][0][:w - 2].ljust(w - 2), w - 1, attr)
            self.status(" enter open   d delete   q cancel ")
            self.scr.refresh()
            ch = self.scr.getch()
            if ch in (ord("q"), 27):
                return None
            if ch in (ord("j"), curses.KEY_DOWN):
                pos = min(len(items) - 1, pos + 1)
            elif ch in (ord("k"), curses.KEY_UP):
                pos = max(0, pos - 1)
            elif ch in (10, 13, curses.KEY_ENTER):
                return items[pos][1]
            elif ch == ord("d"):
                return ("__delete__", items[pos][1])

    # ---- actions ---------------------------------------------------------

    def scroll_by(self, n):
        tab = self.tab
        total = len(tab.doc.lines) if tab.doc else 0
        tab.scroll = max(0, min(max(0, total - 1), tab.scroll + n))

    def ensure_visible(self):
        tab = self.tab
        if not (0 <= tab.sel < len(tab.focus)):
            return
        line = tab.focus[tab.sel][2]
        if line < tab.scroll:
            tab.scroll = max(0, line - 2)
        elif line >= tab.scroll + self.body_h:
            tab.scroll = max(0, line - self.body_h + 3)

    def move_focus(self, step):
        tab = self.tab
        if not tab.focus:
            self.msg = "no links on this page"
            return
        if tab.sel < 0:
            # start from whatever is on screen
            cands = [i for i, f in enumerate(tab.focus) if f[2] >= tab.scroll]
            tab.sel = cands[0] if cands and step > 0 else 0
        else:
            tab.sel = (tab.sel + step) % len(tab.focus)
        self.ensure_visible()

    def activate(self):
        tab = self.tab
        if not (0 <= tab.sel < len(tab.focus)):
            self.msg = "nothing focused (Tab to pick a link)"
            return
        kind, ident, _ = tab.focus[tab.sel]
        if kind == "link":
            self.save_pos()
            self.load(tab.doc.links[ident], referer=tab.url)
            return
        f = tab.doc.fields[ident]
        if f["kind"] in ("submit", "image", "button"):
            self.submit(f["form"], ident)
        elif f["kind"] in ("checkbox", "radio"):
            self.toggle(ident)
        elif f["kind"] == "select":
            opts = f["options"] or []
            choice = self.menu("select", [(o["label"] or o["value"] or "", o) for o in opts])
            if isinstance(choice, dict):
                tab.entry["values"][ident] = choice["value"] if choice["value"] is not None else choice["label"]
                self.rerender()
        else:
            val = self.prompt("%s: " % (f["name"] or "input"), f["value"])
            if val is not None:
                tab.entry["values"][ident] = val
                self.rerender()

    def toggle(self, fid):
        tab = self.tab
        f = tab.doc.fields[fid]
        tab.entry["values"][fid] = not f["checked"]
        self.rerender()

    def submit(self, form_id, pressed=None):
        tab = self.tab
        doc = tab.doc
        if form_id is None or form_id >= len(doc.forms):
            self.msg = "this control is not inside a form"
            return
        form = doc.forms[form_id]
        pairs = []
        for fid in form["fields"]:
            f = doc.fields[fid]
            if not f["name"]:
                continue
            if f["kind"] in ("checkbox", "radio"):
                if f["checked"]:
                    pairs.append((f["name"], f["value"] or "on"))
            elif f["kind"] in ("submit", "image", "button", "reset"):
                if fid == pressed and f["value"]:
                    pairs.append((f["name"], f["value"]))
            else:
                pairs.append((f["name"], f["value"]))
        query = urlencode(pairs)
        action = form["action"]
        self.save_pos()
        if form["method"] == "post":
            self.load(action, data=query.encode("utf-8"), referer=tab.url)
        else:
            base = action.split("?")[0]
            self.load(base + ("?" + query if query else ""), referer=tab.url)

    def save_pos(self):
        e = self.tab.entry
        if e:
            e["scroll"] = self.tab.scroll
            e["sel"] = self.tab.sel

    def restore_pos(self):
        e = self.tab.entry
        if e:
            self.tab.scroll = e.get("scroll", 0)
            self.tab.sel = e.get("sel", -1)

    def go(self, step):
        tab = self.tab
        new = tab.idx + step
        if not (0 <= new < len(tab.entries)):
            self.msg = "no more history that way"
            return
        self.save_pos()
        tab.idx = new
        self.rerender()
        self.restore_pos()

    def find(self, query, start=0, back=False):
        tab = self.tab
        if not tab.doc:
            return
        q = query.lower()
        hits = [n for n, line in enumerate(tab.doc.lines) if q in line_text(line).lower()]
        tab.matches = hits
        if not hits:
            self.msg = "no match for %r" % query
            return
        if back:
            later = [n for n in hits if n < start][-1:] or hits[-1:]
        else:
            later = [n for n in hits if n > start][:1] or hits[:1]
        tab.scroll = max(0, later[0] - 1)
        tab.match_i = hits.index(later[0])
        self.msg = "match %d/%d" % (tab.match_i + 1, len(hits))

    def close_tab(self):
        if len(self.tabs) == 1:
            return False
        self.tabs.pop(self.ti)
        self.ti = min(self.ti, len(self.tabs) - 1)
        return True

    # ---- main loop -------------------------------------------------------

    def run(self):
        pending = ""
        while True:
            self.draw()
            ch = self.scr.getch()
            if ch == curses.KEY_RESIZE:
                self.rerender()
                continue
            key = chr(ch) if 32 <= ch < 127 else None

            if pending == "g" and key and key.isdigit():
                n = int(key) - 1
                if 0 <= n < len(self.tabs):
                    self.ti = n
                pending = ""
                continue
            if pending == "g" and key == "g":
                self.tab.scroll = 0
                pending = ""
                continue
            pending = ""

            if ch in (curses.KEY_DOWN, ord("j")):
                self.scroll_by(1)
            elif ch in (curses.KEY_UP, ord("k")):
                self.scroll_by(-1)
            elif ch in (curses.KEY_NPAGE, ord(" ")):
                self.scroll_by(self.body_h - 2)
            elif ch == curses.KEY_PPAGE:
                self.scroll_by(-(self.body_h - 2))
            elif key == "d":
                self.scroll_by(self.body_h // 2)
            elif key == "u":
                self.scroll_by(-(self.body_h // 2))
            elif key == "G":
                total = len(self.tab.doc.lines) if self.tab.doc else 0
                self.tab.scroll = max(0, total - self.body_h)
            elif key == "g":
                pending = "g"
            elif ch == 9:
                self.move_focus(1)
            elif ch in (curses.KEY_BTAB, 353):
                self.move_focus(-1)
            elif ch in (10, 13, curses.KEY_ENTER):
                self.activate()
            elif key == "H" or ch == curses.KEY_LEFT:
                self.go(-1)
            elif key == "L" or ch == curses.KEY_RIGHT:
                self.go(1)
            elif key == "r":
                self.save_pos()
                self.load(self.tab.url, push=False)
                self.restore_pos()
            elif key == "o":
                v = self.prompt("open: ", "")
                if v:
                    self.typed = [v] + [t for t in self.typed if t != v][:49]
                    save_json("typed.json", self.typed)
                    self.load(v)
            elif key == "O":
                v = self.prompt("open in new tab: ", "")
                if v:
                    self.new_tab(v)
            elif key == "t":
                self.new_tab(START)
            elif key in ("w",):
                if not self.close_tab():
                    self.msg = "last tab (Q to quit)"
            elif key == "]":
                self.ti = (self.ti + 1) % len(self.tabs)
            elif key == "[":
                self.ti = (self.ti - 1) % len(self.tabs)
            elif key == "/":
                q = self.prompt("/", "")
                if q:
                    self.last_find = q
                    self.find(q, self.tab.scroll)
            elif key == "n" and self.last_find:
                self.find(self.last_find, self.tab.scroll)
            elif key == "N" and self.last_find:
                self.find(self.last_find, self.tab.scroll, back=True)
            elif key == "s":
                tab = self.tab
                if 0 <= tab.sel < len(tab.focus) and tab.focus[tab.sel][0] == "field":
                    self.submit(tab.doc.fields[tab.focus[tab.sel][1]]["form"])
                elif tab.doc and tab.doc.forms:
                    self.submit(0)
                else:
                    self.msg = "no form on this page"
            elif key == "m":
                self.bookmarks.insert(0, {"url": self.tab.url, "title": self.tab.title})
                save_json("bookmarks.json", self.bookmarks)
                self.msg = "bookmarked"
            elif key == "M":
                items = [("%-28s %s" % (b["title"][:28], b["url"]), b["url"]) for b in self.bookmarks]
                r = self.menu("bookmarks", items)
                if isinstance(r, tuple):
                    self.bookmarks = [b for b in self.bookmarks if b["url"] != r[1]]
                    save_json("bookmarks.json", self.bookmarks)
                elif r:
                    self.load(r)
            elif key == "h":
                items = [("%-28s %s" % ((x.get("title") or "")[:28], x["url"]), x["url"])
                         for x in self.history]
                r = self.menu("history", items)
                if isinstance(r, tuple):
                    self.history = [x for x in self.history if x["url"] != r[1]]
                    save_json("history.json", self.history)
                elif r:
                    self.load(r)
            elif key == "y":
                self.msg = self.tab.url
            elif key == "V":
                e = self.tab.entry
                if e:
                    self.new_tab()
                    self.tab.push({"url": "view-source:" + e["url"], "src": e["src"],
                                   "ctype": "text/plain", "values": {}, "scroll": 0,
                                   "sel": -1, "title": "source"})
                    self.rerender()
            elif key == "?":
                self.menu("help", [(l, None) for l in HELP.strip("\n").split("\n")])
            elif key == "q":
                if not self.close_tab():
                    return
            elif key == "Q":
                return


# --------------------------------------------------------------------------
# entry points
# --------------------------------------------------------------------------

def term_width(default=100):
    try:
        return max(40, min(120, os.get_terminal_size().columns))
    except Exception:
        return default


def cmd_dump(fetcher, url, width, links_only=False):
    page = fetcher.get(normalize(url), sink=sys.stdout.buffer)
    if page.text is None:
        # Binary or attachment: already streamed to stdout by get().
        return 0
    if "html" in page.ctype or "xml" in page.ctype:
        doc = render_html(page.text, page.url, width)
    else:
        doc = render_plain(page.text, width)
    if links_only:
        for i, href in enumerate(doc.links):
            print("[%3d] %s" % (i, href))
        return 0
    if doc.title:
        print(doc.title)
        print("=" * min(len(doc.title), width))
        print()
    for line in doc.lines:
        print(line_text(line))
    return 0


def main(argv=None):
    ensure_home()
    ap = argparse.ArgumentParser(
        prog="peregrine", description="a web browser for the terminal")
    ap.add_argument("target", nargs="*", help="URL, file path, or search terms")
    ap.add_argument("--dump", action="store_true", help="print the page and exit")
    ap.add_argument("--links", action="store_true", help="list the page's links and exit")
    ap.add_argument("--width", type=int, default=0, help="columns for --dump/--links")
    ap.add_argument("--insecure", action="store_true", help="skip TLS verification")
    ap.add_argument("--version", action="version", version="peregrine " + __version__)
    args = ap.parse_args(argv)

    target = " ".join(args.target) if args.target else None
    fetcher = Fetcher(insecure=args.insecure)

    if args.dump or args.links:
        if not target:
            ap.error("--dump and --links need a URL")
        width = args.width or term_width()
        try:
            rc = cmd_dump(fetcher, target, width, links_only=args.links)
            sys.stdout.flush()
            return rc
        except BrokenPipeError:
            # Downstream closed the pipe (head, grep -q, less quit early).
            # Point stdout at /dev/null so interpreter shutdown does not
            # retry the flush and report a second broken pipe.
            try:
                devnull = os.open(os.devnull, os.O_WRONLY)
                os.dup2(devnull, sys.stdout.fileno())
            except Exception:
                pass
            os._exit(0)
        except HTTPError as e:
            print("HTTP %s %s" % (e.code, e.reason), file=sys.stderr)
            return 1
        except (URLError, OSError) as e:
            print("cannot load: %s" % getattr(e, "reason", e), file=sys.stderr)
            return 1

    os.environ.setdefault("ESCDELAY", "25")

    def boot(stdscr):
        Browser(stdscr, fetcher, [target] if target else None).run()

    try:
        curses.wrapper(boot)
    except KeyboardInterrupt:
        pass
    finally:
        fetcher.save_cookies()
    return 0


if __name__ == "__main__":
    sys.exit(main())
