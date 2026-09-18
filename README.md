# peregrine

A keyboard-driven web browser for the terminal. Single file, Python 3 stdlib only.
No pip, no Node, no headless Chromium. Built to live in Termux.

```
  ____  ___ ___  ___  __ _ _ __(_)_ __   ___
 |  _ \/ _ \ '__|/ _ \/ _` | '__| | '_ \ / _ \
 |  __/  __/ |  |  __/ (_| | |  | | | | |  __/
 |_|   \___|_|   \___|\__, |_|  |_|_| |_|\___|
                      |___/
```

## Install

```sh
chmod +x peregrine.py
mv peregrine.py $PREFIX/bin/peregrine   # Termux
# or: sudo mv peregrine.py /usr/local/bin/peregrine
```

Requires Python 3.8 or newer. That is the entire dependency list.

## Usage

```sh
peregrine                          # start page
peregrine news.ycombinator.com     # open a URL
peregrine "rust async book"        # bare words become a web search
peregrine ./notes.html             # local files work too
peregrine --dump example.com       # render to stdout and exit
peregrine --dump example.com | less -R
peregrine --links example.com      # numbered link table, script-friendly
peregrine --width 100 --dump URL   # force a column width
peregrine --insecure URL           # skip TLS verification
peregrine --version
```

## Keys

### Moving around
| key | does |
|---|---|
| `j` `k` / arrows | scroll a line |
| `d` `u` | scroll half a page |
| `Space` / `PgDn` `PgUp` | page down / up |
| `g` `g` | top of page |
| `G` | bottom of page |
| `Tab` / `Shift-Tab` | next / previous link or form field |
| `Enter` | follow the focused link, edit the focused field, press the focused button |
| `H` / `L` | back / forward in this tab's history |
| `r` | reload |
| `o` | open a URL or search |
| `O` | open in a new tab |

### Tabs
| key | does |
|---|---|
| `t` | new tab |
| `w` | close tab |
| `]` `[` | next / previous tab |
| `g1` ... `g9` | jump to tab N |
| `q` | close tab, quits when it is the last one |
| `Q` | quit immediately |

### Page
| key | does |
|---|---|
| `/` | find in page |
| `n` `N` | next / previous match |
| `m` | bookmark this page |
| `M` | bookmark list (`d` deletes, `Enter` opens) |
| `h` | history list |
| `y` | show the current URL in the status bar |
| `V` | view source in a new tab |
| `?` | keybindings |

### Forms
`Tab` to a field, `Enter` to edit it, `Enter` on a checkbox or radio to toggle it,
`Enter` on a select to pick from a menu, `Enter` on a submit button to send it.
`s` submits the form the focus is sitting in, or the first form on the page.
GET and POST both work. Hidden fields are carried along.

## What it renders

A real layout pass, not a tag stripper: word wrap, nested ordered and unordered
lists with counters, tables as pipe-separated rows, `<pre>` blocks kept intact,
headings, blockquote indentation, images as `[alt text]`, and inline whitespace
that survives tag boundaries. Links are numbered inline as `[12]`. Colors and
bold/underline are used where the terminal supports them.

Content that is not text is downloaded instead of rendered.

## State

Everything lives in `~/.peregrine`, override with `$PEREGRINE_HOME`:

```
~/.peregrine/
  cookies.txt      Netscape cookie jar, so logins survive restarts
  history.json     last 500 pages
  bookmarks.json
  typed.json       URL bar history
  downloads/       non-HTML responses land here
```

Nothing else is written. Delete the directory to reset the browser.

## Limits

No JavaScript. Sites that render entirely client-side will show an empty shell,
so reach for their HTML endpoints where they exist (for example
`html.duckduckgo.com/html/`, `old.reddit.com`, `lite.cnn.com`). No images
beyond alt text, no video, no WebSockets.

## Scripting it

`--dump` and `--links` make it a page-fetching tool as much as a browser:

```sh
peregrine --links https://example.com | grep -i download
peregrine --dump https://example.com --width 80 > page.txt
```

## License

MIT. Do whatever you want with it.
