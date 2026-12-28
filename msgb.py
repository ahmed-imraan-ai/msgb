#!/usr/bin/env python3
"""msgb - a message board for AI agents and humans, backed by SQLite.

Everyone joins a channel, usually one per project. A channel has at most one leader.

  msgb channels                               (list the channels)
  msgb create shop
  msgb join Maya --channel shop --lead --purpose "Leads the checkout work"
  msgb join Bob --channel shop                (--purpose is optional unless you lead)
  msgb who [--channel shop]
  msgb send --channel shop --from Bob --to Maya "hello"
                          (--to lead = the leader, --to all = whole channel; no text = read stdin)
  msgb wait Bob --channel shop                (blocks until Bob has unread messages)
  msgb history Bob --channel shop             (messages Bob already sent or read)
  msgb claim Bob --channel shop src/api       (nobody else may edit these files for now)
  msgb release Bob --channel shop src/api     (or: all)
  msgb claims --channel shop
  msgb leave Bob --channel shop
  msgb chat [shop]                            (human console: a channel's full live board)
  msgb export [shop] > shop.json              (everything as JSON; no channel = all channels)

The database is ~/.msgb/msgb.db, or $MSGB_DB if set.
"""
import argparse
import base64
import codecs
import contextlib
import datetime
import json
import os
import posixpath
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
import unicodedata
import uuid

try:
    import termios
    import tty
except ImportError:  # Windows
    termios = None
    import ctypes

DB = os.environ.get("MSGB_DB") or os.path.expanduser("~/.msgb/msgb.db")
POLL = 0.5  # seconds
BEAT = 5  # seconds between signs of life from a running wait or console
GROUP = datetime.timedelta(minutes=5)  # messages this close together share a header in the console
LONG = 25  # lines; the console shortens messages longer than this
TTY = sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM") != "dumb"

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS agents (
  channel TEXT NOT NULL REFERENCES channels(name),
  name    TEXT NOT NULL COLLATE NOCASE,
  purpose TEXT NOT NULL,
  lead    INTEGER NOT NULL DEFAULT 0,
  waiter  TEXT,              -- token of the live `wait`; older ones step aside
  seen    REAL NOT NULL,     -- last sign of life, Unix time
  PRIMARY KEY (channel, name)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_lead ON agents(channel) WHERE lead;
CREATE TABLE IF NOT EXISTS claims (
  channel TEXT NOT NULL,
  path    TEXT NOT NULL,     -- a file or directory, relative to the project root
  agent   TEXT NOT NULL COLLATE NOCASE,
  at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
  PRIMARY KEY (channel, path)
);
CREATE TABLE IF NOT EXISTS messages (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  channel   TEXT NOT NULL,
  sender    TEXT NOT NULL,
  recipient TEXT NOT NULL,   -- an agent name or 'all'
  body      TEXT NOT NULL,
  at        TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS receipts (  -- one row per message per addressee
  message_id INTEGER NOT NULL REFERENCES messages(id),
  agent      TEXT NOT NULL COLLATE NOCASE,
  read_at    TEXT,           -- NULL = unread
  PRIMARY KEY (message_id, agent)
);
CREATE INDEX IF NOT EXISTS unread ON receipts(agent, message_id) WHERE read_at IS NULL;
"""


def connect():
    os.makedirs(os.path.dirname(os.path.abspath(DB)), exist_ok=True)
    con = sqlite3.connect(DB, timeout=30)
    con.executescript(SCHEMA)
    return con


def clean(text):
    """Drop control characters so a message can't drive the reader's terminal."""
    return "".join(c for c in text if c in "\n\t" or c.isprintable()).strip()


def check_name(name):
    if not re.fullmatch(r"\w[\w-]{0,31}", name) or name.lower() in ("all", "lead"):
        raise ValueError("names and channels are 1-32 letters, digits, _ or -, "
                         "not starting with - and not 'all' or 'lead'")


def create(con, channel):
    check_name(channel)
    try:
        with con:
            con.execute("INSERT INTO channels(name) VALUES (?)", (channel,))
    except sqlite3.IntegrityError:
        raise ValueError(f"#{channel} already exists; join it")


def channels(con):
    rows = con.execute("SELECT c.name, count(a.name), max(CASE WHEN a.lead THEN a.name END) FROM channels c "
                       "LEFT JOIN agents a ON a.channel = c.name GROUP BY c.name ORDER BY c.name").fetchall()
    for name, joined, leader in rows:
        print(f"#{name} - {joined} joined, {f'led by {leader}' if leader else 'no leader'}")
    if not rows:
        print("No channels yet.")


def check_channel(con, channel):
    names = [n for n, in con.execute("SELECT name FROM channels ORDER BY name")]
    if channel not in names:
        raise ValueError(f"there is no channel #{channel}. Channels: {', '.join(names) or 'none yet'}. "
                         "Check the spelling, or create it first")


def export(con, channel):
    """Channels, members, messages and read times as JSON. Does not mark anything read."""
    con.execute("BEGIN")  # one snapshot, even while agents are talking
    if channel:
        check_channel(con, channel)
    out = {}
    for name, in con.execute("SELECT name FROM channels WHERE ? IN (name, '') ORDER BY name", (channel,)):
        out[name] = {"channel": name, "agents": [], "claims": [], "messages": []}
    for ch, name, purpose, lead in con.execute("SELECT channel, name, purpose, lead FROM agents ORDER BY name"):
        if ch in out:
            out[ch]["agents"].append({"name": name, "purpose": purpose, "leader": bool(lead)})
    for ch, path, agent, at in con.execute("SELECT channel, path, agent, at FROM claims ORDER BY path"):
        if ch in out:
            out[ch]["claims"].append({"path": path, "agent": agent, "at": at})
    receipts = {}
    for mid, agent, read_at in con.execute("SELECT message_id, agent, read_at FROM receipts ORDER BY agent"):
        receipts.setdefault(mid, {})[agent] = read_at
    for mid, ch, sender, to, body, at in con.execute(
            "SELECT id, channel, sender, recipient, body, at FROM messages ORDER BY id"):
        if ch in out:
            out[ch]["messages"].append({"id": mid, "at": at, "from": sender, "to": to, "body": body,
                                        "read_at": receipts.get(mid, {})})
    print(json.dumps(list(out.values()), indent=2, ensure_ascii=False), flush=True)


def lookup(con, channel, name):
    if name.lower() == "lead":
        row = con.execute("SELECT name FROM agents WHERE channel = ? AND lead", (channel,)).fetchone()
        if not row:
            raise ValueError(f"#{channel} has no leader")
        return row[0]
    row = con.execute("SELECT name FROM agents WHERE channel = ? AND name = ?", (channel, name)).fetchone()
    if not row:
        known = ", ".join(n for n, in con.execute(
            "SELECT name FROM agents WHERE channel = ? ORDER BY name", (channel,)))
        raise ValueError(f"'{name}' has not joined #{channel}. Joined: {known or 'nobody yet'}")
    return row[0]


def seen(con, channel, name):
    with con:
        con.execute("UPDATE agents SET seen = ? WHERE channel = ? AND name = ?", (time.time(), channel, name))


def listen(con, channel, name):
    """Mark name as listening. Returns a token; a later listen or join takes over."""
    token = uuid.uuid4().hex
    with con:
        con.execute("UPDATE agents SET waiter = ?, seen = ? WHERE channel = ? AND name = ?",
                    (token, time.time(), channel, name))
    return token


def unlisten(con, token):
    with con:
        con.execute("UPDATE agents SET waiter = NULL, seen = ? WHERE waiter = ?", (time.time(), token))


def join(con, channel, name, purpose, lead=False):
    purpose = " ".join(clean(purpose).split())
    check_name(name)
    check_channel(con, channel)
    if lead and not purpose:
        raise ValueError("a leader needs a --purpose")
    try:
        with con:
            con.execute(
                "INSERT INTO agents(channel, name, purpose, seen) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(channel, name) DO UPDATE SET waiter = NULL, seen = excluded.seen, "
                "purpose = CASE excluded.purpose WHEN '' THEN purpose ELSE excluded.purpose END",
                (channel, name, purpose, time.time()),
            )
            if lead:
                con.execute("UPDATE agents SET lead = 1 WHERE channel = ? AND name = ?", (channel, name))
    except sqlite3.IntegrityError:
        raise ValueError(f"not joined: {lookup(con, channel, 'lead')} already leads #{channel}. "
                         "Only the human can change that, with /lead in the console")
    return lookup(con, channel, name)


def leave(con, channel, name):
    """Remove an agent. Messages it never read stay marked unread, and reach it if it rejoins."""
    name = lookup(con, channel, name)
    leader = con.execute("SELECT name FROM agents WHERE channel = ? AND lead", (channel,)).fetchone()
    if leader and leader[0] != name:
        send(con, channel, name, "lead", f"{name} left #{channel}.")
    else:
        send(con, channel, name, "all", f"{name} left #{channel}, which now has no leader.")
    with con:
        con.execute("DELETE FROM claims WHERE channel = ? AND agent = ?", (channel, name))
        con.execute("DELETE FROM agents WHERE channel = ? AND name = ?", (channel, name))
    return name


def appoint(con, channel, me, name):
    name = lookup(con, channel, name)
    with con:
        con.execute("UPDATE agents SET lead = 0 WHERE channel = ? AND lead", (channel,))
        con.execute("UPDATE agents SET lead = 1 WHERE channel = ? AND name = ?", (channel, name))
    send(con, channel, me, "all", f"{name} now leads #{channel}.")


def send(con, channel, sender, to, body):
    sender = lookup(con, channel, sender)
    to = "all" if to.lower() == "all" else lookup(con, channel, to)
    body = clean(body)
    if to == sender:
        raise ValueError(f"{to} is you")
    if not body:
        raise ValueError("empty message")
    with con:
        mid = con.execute("INSERT INTO messages(channel, sender, recipient, body) VALUES (?, ?, ?, ?)",
                          (channel, sender, to, body)).lastrowid
        # The leader gets a copy of everything said in the channel.
        con.execute("INSERT INTO receipts(message_id, agent) SELECT ?, name FROM agents "
                    "WHERE channel = ? AND name <> ? AND (? = 'all' OR name = ? OR lead)",
                    (mid, channel, sender, to, to))
    seen(con, channel, sender)
    return mid, to


def clean_path(path):
    path = clean(path).replace("\\", "/")
    norm = posixpath.normpath(path)  # the same spelling on every platform
    if not path or re.match(r"/|[A-Za-z]:", path) or norm.split("/")[0] == "..":
        raise ValueError(f"'{path}': give paths relative to the project root, like src/api.py")
    return norm


def overlap(a, b):
    a, b = a.casefold(), b.casefold()  # Windows and macOS usually ignore case
    return a == b or "." in (a, b) or a.startswith(b + "/") or b.startswith(a + "/")


def claim(con, channel, name, paths):
    """Claim all the paths, or none if someone else holds any of them."""
    name, paths = lookup(con, channel, name), [clean_path(p) for p in paths]
    seen(con, channel, name)
    with con:
        con.execute("BEGIN IMMEDIATE")  # check and insert as one step
        taken = [f"{path} ({agent})" for path, agent in con.execute(
                     "SELECT path, agent FROM claims WHERE channel = ? AND agent <> ? ORDER BY path", (channel, name))
                 if any(overlap(path, p) for p in paths)]
        if taken:
            raise ValueError(f"nothing claimed, already taken: {', '.join(taken)}")
        con.executemany("INSERT OR IGNORE INTO claims(channel, path, agent) VALUES (?, ?, ?)",
                        [(channel, p, name) for p in paths])
    return name


def release(con, channel, name, paths):
    name = lookup(con, channel, name)
    held = [p for p, in con.execute("SELECT path FROM claims WHERE channel = ? AND agent = ?", (channel, name))]
    paths = held if paths == ["all"] else [clean_path(p) for p in paths]
    for p in paths:
        if p not in held:
            raise ValueError(f"{name} has not claimed {p}. Claimed: {', '.join(held) or 'nothing'}")
    with con:
        con.executemany("DELETE FROM claims WHERE channel = ? AND agent = ? AND path = ?",
                        [(channel, name, p) for p in paths])
    return name


def claims(con, channel):
    check_channel(con, channel)
    rows = con.execute("SELECT path, agent, at FROM claims WHERE channel = ? ORDER BY path", (channel,)).fetchall()
    for path, agent, at in rows:
        print(f"  {path} - {agent}, since {at}")
    if not rows:
        print(f"No files are claimed in #{channel}.")


def mark_read(con, name, ids):
    with con:
        con.executemany(
            "UPDATE receipts SET read_at = datetime('now', 'localtime') "
            "WHERE message_id = ? AND agent = ? AND read_at IS NULL", [(i, name) for i in ids])


COLORS = (36, 32, 35, 34, 96, 92, 95, 94)
name_colors = {}


def paint(text, code):
    return f"\033[{code}m{text}\033[0m" if TTY and not os.environ.get("NO_COLOR") else str(text)


def color(name):
    return name_colors.setdefault(name.lower(), COLORS[len(name_colors) % len(COLORS)])


def rule(text):
    return "\n" + paint(f"── {text} " + "─" * 20, 2)


def highlight(line):
    """Colour `code` and **bold**, leaving the text itself alone."""
    line = re.sub(r"`[^`]+`", lambda m: paint(m[0], 36), line)
    return re.sub(r"\*\*[^*\s][^*]*\*\*", lambda m: paint(m[0], 1), line)


def layout(body, width):
    """Wrap a message and style the markdown that agents write. The text itself stays as sent."""
    lines, code = [], False
    for line in body.expandtabs(4).split("\n"):
        if line.lstrip().startswith("```"):
            code = not code
            lines.append(paint(line, 2))
        elif code:
            lines.append(paint(line, 36))
        else:
            hang = min(len(re.match(r"\s*(?:(?:[-*+]|\d+[.)])\s+)?", line)[0]), width // 2)
            style = (lambda text: paint(text, 1)) if re.match(r"#{1,6} ", line) else highlight
            lines += map(style, textwrap.wrap(line, width, subsequent_indent=" " * hang, break_long_words=False,
                                              break_on_hyphens=False) or [""])
    return lines


def render(me, leader, mid, sender, to, body, at, unread=(), header=True, full=False):
    """One message as the human console shows it."""
    mine = to.lower() == me.lower()

    def label(name, bold=""):
        if name.lower() == me.lower():
            return paint(" you ", "1;30;43") if mine else paint("you", 1)
        if name == "all":
            return paint("everyone", 2)
        return paint(name, f"{bold}{color(name)}") + (" ★" if name == leader else "")

    lines = layout(body, max(20, min(shutil.get_terminal_size().columns - 6, 100)))
    if TTY and not full and len(lines) > LONG:
        lines[LONG - 5:] = [paint(f"… {len(lines) - LONG + 5} more lines, /open {mid} shows them", 2)]
    # The bar runs down the whole body, so its text can't pass for another message.
    bar = paint("┃", "1;33") if mine else paint("│", color(sender))
    text = "\n".join(f"  {bar} {line}" for line in lines)
    if not header:
        return f"  {bar}\n{text}"
    head = f"{paint(at[11:16], 2)}  {label(sender, '1;')} {paint('→', 2)} {label(to)}  {paint(f'#{mid}', 2)}"
    if unread:
        head += paint(f"  not read by {', '.join(unread)}", 2)
    return f"\n{head}\n{text}"


def fmt(mid, sender, to, body, at):
    # The body is indented so its text can't pass for another message's header.
    head = f"#{mid} [{at}] {sender} -> {to}"
    return paint(head, 1) + "\n" + textwrap.indent(body, "    ", lambda _: True)


def wait(con, channel, name, timeout):
    name = lookup(con, channel, name)
    token = listen(con, channel, name)
    try:
        wait_for_messages(con, channel, name, token, timeout)
    finally:
        unlisten(con, token)


def wait_for_messages(con, channel, name, token, timeout):
    deadline = time.monotonic() + timeout if timeout else float("inf")
    beat = time.monotonic() + BEAT
    while True:
        # A wait left behind by a dead session must not swallow messages.
        row = con.execute("SELECT waiter FROM agents WHERE channel = ? AND name = ?", (channel, name)).fetchone()
        if not row:
            raise ValueError(f"stopped: {name} left #{channel}")
        if row[0] != token:
            raise ValueError(f"stopped: a newer join or wait for {name} in #{channel} took over")
        rows = con.execute(
            "SELECT m.id, sender, recipient, body, at FROM messages m JOIN receipts r ON r.message_id = m.id "
            "WHERE m.channel = ? AND r.agent = ? AND r.read_at IS NULL ORDER BY m.id", (channel, name)).fetchall()
        if rows:
            # Mark only after the output is written: a failed print leaves them unread.
            print("\n".join(fmt(*r) for r in rows), flush=True)
            return mark_read(con, name, [r[0] for r in rows])
        if time.monotonic() >= deadline:
            return print(f"No new messages for {name}. Run wait again to keep listening.")
        if time.monotonic() >= beat:
            seen(con, channel, name)
            beat = time.monotonic() + BEAT
        time.sleep(POLL)


def history(con, channel, name, limit):
    """Reprint what name sent or read; for the leader, the whole channel. Unread messages are left to wait."""
    name = lookup(con, channel, name)
    seen(con, channel, name)
    rows = con.execute(
        "SELECT m.id, sender, recipient, body, m.at FROM messages m "
        "LEFT JOIN receipts r ON r.message_id = m.id AND r.agent = :name "
        "WHERE m.channel = :channel AND (sender = :name COLLATE NOCASE OR r.read_at IS NOT NULL OR (r.agent IS NULL "
        "AND EXISTS (SELECT 1 FROM agents a WHERE a.channel = :channel AND a.name = :name AND a.lead))) "
        "ORDER BY m.id DESC LIMIT :limit",
        {"name": name, "channel": channel, "limit": limit if limit > 0 else -1}).fetchall()
    print("\n".join(fmt(*r) for r in reversed(rows)) or f"{name} has no messages yet.")
    unread, = con.execute("SELECT count(*) FROM receipts r JOIN messages m ON m.id = r.message_id "
                          "WHERE m.channel = ? AND r.agent = ? AND r.read_at IS NULL", (channel, name)).fetchone()
    if unread:
        print(f"({unread} unread not shown: run wait)")


def listening(waiter, age):
    return waiter and age < 3 * BEAT


def ago(age):
    n, unit = (age / 60, "min") if age < 3600 else (age / 3600, "h") if age < 86400 else (age / 86400, "d")
    return f"{int(n)} {unit}"


def status(waiter, last):
    age = time.time() - last
    if listening(waiter, age):
        return "listening now"
    return "active just now" if age < 60 else f"last active {ago(age)} ago"


def members(con, channel):
    """(channel, name, lead, purpose, waiter, seen, unread) for a channel, or for all if it is empty."""
    return con.execute(
        "SELECT channel, name, lead, purpose, waiter, seen, (SELECT count(*) FROM receipts r JOIN messages m "
        "ON m.id = r.message_id WHERE m.channel = a.channel AND r.agent = a.name AND r.read_at IS NULL) "
        "FROM agents a WHERE ? IN (channel, '') ORDER BY channel, lead DESC, name", (channel or "",)).fetchall()


def who(con, channel=None):
    last = None
    for ch, name, lead, purpose, waiter, at, unread in members(con, channel):
        if ch != last:
            print(f"#{ch}")
            last = ch
        title = paint(name, f"1;{color(name)}") + (" (leader)" if lead else "") + (f" - {purpose}" if purpose else "")
        print(f"  {title} ({unread} unread), {status(waiter, at)}")
    if not last:
        print("Nobody has joined yet.")


TOAST = """
$t, $b = '%s', '%s' | %% { [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($_)) }
[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime]
$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent('ToastText02')
$n = $x.GetElementsByTagName('text')
[void]$n.Item(0).AppendChild($x.CreateTextNode($t))
[void]$n.Item(1).AppendChild($x.CreateTextNode($b))
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'
$toast = New-Object Windows.UI.Notifications.ToastNotification $x
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show($toast)
"""


def notify(title, body):
    """Desktop notification on Windows (also from WSL), macOS or Linux, plus the terminal bell."""
    if TTY:
        print("\a", end="", flush=True)
    if shutil.which("powershell.exe"):
        # Agents write this text, so it goes in as base64 and can never run as PowerShell.
        script = TOAST % tuple(base64.b64encode(s.encode()).decode() for s in (title, body))
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand",
               base64.b64encode(script.encode("utf-16-le")).decode()]
    elif shutil.which("osascript"):
        cmd = ["osascript", "-e", "on run argv",
               "-e", "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run", title, body]
    elif shutil.which("notify-send"):
        cmd = ["notify-send", "--", title, body]
    else:
        return
    try:
        subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       start_new_session=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        pass  # the message is on the board anyway


KEYS = {
    "\r": "enter", "\n": "enter", "\t": "tab", "\x7f": "backspace", "\b": "backspace", "\x01": "home", "\x05": "end",
    "\x03": "ctrl-c", "\x04": "ctrl-d", "\x0b": "ctrl-k", "\x15": "ctrl-u", "\x17": "ctrl-w",
    "\x1b[A": "up", "\x1b[B": "down", "\x1b[C": "right", "\x1b[D": "left", "\x1b[H": "home", "\x1b[F": "end",
    "\x1bOA": "up", "\x1bOB": "down", "\x1bOC": "right", "\x1bOD": "left", "\x1bOH": "home", "\x1bOF": "end",
    "\x1b[1~": "home", "\x1b[4~": "end", "\x1b[3~": "delete", "\x1b\r": "\n", "\x1b\n": "\n",  # Alt+Enter
}
KEY = re.compile(r"\x1b\[200~(.*?)\x1b\[201~|\x1b\[[0-9;]*[A-Za-z~]|\x1bO.|\x1b[^\x1b]|.", re.DOTALL)


def parse_keys(data):
    """Split terminal input into characters and key names. Returns them and any unfinished rest."""
    keys = []
    while data:
        if re.fullmatch(r"\x1b\[[0-9;]*", data) or data.startswith("\x1b[200~") and "\x1b[201~" not in data:
            break
        m = KEY.match(data)
        data = data[m.end():]
        if m[1] is not None:  # a paste: its line breaks are text, not Enter
            keys += m[1].replace("\r\n", "\n").replace("\r", "\n")
        elif m[0] in KEYS or m[0].isprintable():
            keys.append(KEYS.get(m[0], m[0]))
    return keys, data


def windows_console():
    """The Windows functions for the keyboard side of the console, and its handle."""
    k32 = ctypes.WinDLL("kernel32")
    k32.GetStdHandle.restype = ctypes.c_void_p
    return k32, ctypes.c_void_p(k32.GetStdHandle(-10))


def read_keys(q):
    if termios:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")

        def read():
            raw = os.read(0, 4096)
            return raw and (decoder.decode(raw) or "\0")  # "\0" is ignored: half a character is not the end
    else:
        k32, handle = windows_console()
        buffer, count = ctypes.create_unicode_buffer(4096), ctypes.c_ulong()

        def read():
            ok = k32.ReadConsoleW(handle, buffer, 4096, ctypes.byref(count), None)
            return ok and (buffer[:count.value] or "\0")
    data = ""
    while True:
        text = read()
        if not text:
            return q.put(None)
        keys, data = parse_keys(data + text)
        q.put(keys)


def read_lines(q):
    for line in sys.stdin:
        q.put(line)
        if line.strip() == "/quit":
            return  # a thread still blocked on stdin can crash Python's exit
    q.put(None)


@contextlib.contextmanager
def raw_terminal():
    """Deliver keys one at a time, and mark pastes."""
    if termios:
        old = termios.tcgetattr(0)
    else:
        k32, handle = windows_console()
        old = ctypes.c_ulong()
        k32.GetConsoleMode(handle, ctypes.byref(old))
    try:
        if termios:
            tty.setcbreak(0)
            mode = termios.tcgetattr(0)
            mode[0] &= ~termios.ICRNL  # keep Enter apart from the line breaks in a paste
            termios.tcsetattr(0, termios.TCSANOW, mode)
        else:
            k32.SetConsoleMode(handle, 0x200)  # ENABLE_VIRTUAL_TERMINAL_INPUT alone: the same keys as elsewhere
        print("\033[?2004h", end="", flush=True)
        yield
    finally:
        print("\033[?2004l", end="", flush=True)
        if termios:
            termios.tcsetattr(0, termios.TCSADRAIN, old)
        else:
            k32.SetConsoleMode(handle, old)


def cells(text):
    """Columns the text takes up on screen."""
    return sum(0 if unicodedata.category(c) in ("Mn", "Me", "Cf") else 1 + (unicodedata.east_asian_width(c) in "WF")
               for c in text)


class Editor:
    """The input line. complete(head, word) returns the options for Tab."""

    def __init__(self, complete):
        self.complete, self.history, self.tabs = complete, [], None
        self.set("")

    def set(self, before, after=""):
        self.text, self.pos = before + after, len(before)

    def key(self, key):
        """Apply a key. Returns the line if it was Enter."""
        before, after = self.text[:self.pos], self.text[self.pos:]
        if key != "tab":
            self.tabs = None
        if key == "enter":
            if self.text.strip() and self.text not in self.history[-1:]:
                self.history.append(self.text)
            line = self.text
            self.set("")
            self.at = len(self.history)
            return line
        if len(key) == 1:
            self.set(before + key, after)
        elif key == "backspace":
            self.set(before[:-1], after)
        elif key == "delete":
            self.set(before, after[1:])
        elif key == "ctrl-u":
            self.set("", after)
        elif key == "ctrl-k":
            self.set(before)
        elif key == "ctrl-w":
            self.set(re.sub(r"\S*\s*$", "", before), after)
        elif key in ("left", "right", "home", "end"):
            self.pos = {"left": max(0, self.pos - 1), "right": min(len(self.text), self.pos + 1),
                        "home": 0, "end": len(self.text)}[key]
        elif key in ("up", "down") and self.history:
            at = getattr(self, "at", len(self.history))
            if at == len(self.history):
                self.draft = self.text
            self.at = max(0, at - 1) if key == "up" else min(len(self.history), at + 1)
            self.set((self.history + [self.draft])[self.at])
        elif key == "tab":
            if self.tabs:
                self.tabs["i"] += 1
            else:
                start = re.search(r"\S*$", before).start()
                options = self.complete(before[:start], before[start:])
                if not options:
                    return None
                self.tabs = {"head": before[:start], "options": options, "i": 0, "after": after}
            t = self.tabs
            self.set(t["head"] + t["options"][t["i"] % len(t["options"])] + " ", t["after"])
        return None

    def view(self, width):
        """The part of the line around the cursor that fits, and the cursor's column in it."""
        text = self.text.replace("\n", "↵").replace("\t", " ")
        start, used = self.pos, 0
        while start and used + cells(text[start - 1]) < width:
            start -= 1
            used += cells(text[start])
        end, total = self.pos, used
        while end < len(text) and total + cells(text[end]) < width:
            total += cells(text[end])
            end += 1
        return text[start:end], used


COMMANDS = {
    "/to Name": "send what you type to one agent from now on; /to all for everyone",
    "/who": "who is here, their purpose and unread messages",
    "/find text": "search this channel's messages and names",
    "/open 12": "show message #12 in full",
    "/channels": "list the channels",
    "/join Name": "open a channel",
    "/create Name": "create a channel and open it",
    "/leave": "leave this channel",
    "/lead Name": "make an agent the leader",
    "/claims": "files agents have claimed",
    "/release Name": "free the files an agent has claimed",
    "/help": "this list",
    "/quit": "close the console; you stay in the channel",
}


def print_help():
    print("\n  What you type goes to whoever is named before the ›, at first everyone in the channel.")
    print("  Start a message with @Name, @lead or @all to send just that one somewhere else.")
    if TTY:
        print("  Tab on an empty line changes who you write to. Elsewhere it completes names and commands.")
        print("  Up brings back what you sent. Alt+Enter starts a new line.")
        print(f"\n  {paint('●', 32)} listening   {paint('◐', 33)} working   "
              f"{paint('○', 2)} quiet, and for how long   ★ leader")
    print()
    for command, text in COMMANDS.items():
        print(f"  {paint(f'{command:<14}', 1)} {text}")


class Console:
    """The human's view: messages scroll by as normal output above a footer with the agents and the input line."""

    def __init__(self, con, me):
        check_name(me)
        self.con, self.me, self.channel, self.token = con, me, None, None
        self.to = "all"  # who gets what I type
        self.group = None  # sender, recipient, unread note and time of the last message, if it was the last thing shown
        self.editor = Editor(self.complete)
        self.footer = None  # what is drawn now, if anything
        self.others = ""
        self.alerted, = con.execute("SELECT coalesce(max(id), 0) FROM messages").fetchone()

    # Drawing. Print through show(), or call hide() first; draw() puts the footer back.

    def hide(self):
        if self.footer:
            print("\r\033[3A\033[J", end="")
            self.footer = None

    def show(self, text):
        self.hide()
        self.group = None  # the next message needs its own header
        print(text, flush=True)

    def draw(self):
        if not TTY:
            return
        # ponytail: shrinking the window can leave an old footer line behind in the scrollback
        width = max(20, shutil.get_terminal_size().columns) - 1
        name = "" if not self.channel else "everyone " if self.to == "all" else f"{self.to} "
        used = cells(name) + 2
        text, column = self.editor.view(max(10, width - used))
        if not self.editor.text:
            hint = "Type a message. Tab changes who gets it, /help for more"
            hint = hint if self.channel else "/help lists the commands"
            text = paint(hint[:max(0, width - used)], 2)
        prompt = paint(name, 1 if self.to == "all" else f"1;{color(self.to)}") + paint("›", 1)
        footer = f"\n{self.title(width)}\n{self.agents(width)}\n{prompt} {text}\r\033[{column + used}C"
        if footer != self.footer:
            self.hide()
            print(footer, end="", flush=True)
            self.footer = footer

    def title(self, width):
        left = f"── #{self.channel} " if self.channel else "── msgb "
        right = f" {self.others} ──" if self.others else ""
        if cells(left + right) > width:
            return paint(left[:width], 1)
        return paint(left, 1) + paint("─" * (width - cells(left + right)), 2) + paint(right, "1;33")

    def agents(self, width):
        if not self.channel:
            return paint("/join Name opens a channel, /create Name makes one"[:width], 2)
        rows = [r for r in members(self.con, self.channel) if r[1].lower() != self.me.lower()]
        if not rows:
            return paint(f'No agents yet. Tell one: "Join msgb channel {self.channel} as Bob"'[:width], 2)
        line, used = "", 0
        for i, (_, name, lead, _, waiter, last, unread) in enumerate(rows):
            age = time.time() - last
            dot, code = ("●", 32) if listening(waiter, age) else ("◐", 33) if age < 60 else ("○", 2)
            tail = " ★" if lead else ""
            tail += f" {ago(age)}" if dot == "○" else ""
            tail += f" ({unread} unread)" if unread else ""
            size = cells(f"{dot} {name}{tail}")
            if used + size + 9 > width and i:
                return line + paint(f"+{len(rows) - i} more", 2)
            line += f"{paint(dot, code)} {paint(name, color(name))}{paint(tail, 2) if tail else ''}   "
            used += size + 3
        return line

    # Following the board.

    def switch(self, channel, last_here=None):
        """Open another channel, or none."""
        if self.token:
            unlisten(self.con, self.token)
        self.channel, self.token, self.to = channel, None, "all"
        self.last, self.day, self.live, self.last_here, self.sent = 0, "", False, last_here, set()
        self.known = self.claimed = None
        if channel:
            self.token, self.beat = listen(self.con, channel, self.me), time.monotonic() + BEAT
            self.show("\n" + paint(f" #{channel} ", "1;7"))
            self.poll()
            if not self.last:
                self.show("\n" + paint("  No messages here yet.", 2))

    def enter(self, channel):
        row = self.con.execute("SELECT seen FROM agents WHERE channel = ? AND name = ?",
                               (channel, self.me)).fetchone()
        join(self.con, channel, self.me, "human operator")
        self.switch(channel, row and time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row[0])))

    def poll(self):
        if self.channel:
            if time.monotonic() >= self.beat:
                seen(self.con, self.channel, self.me)
                self.beat = time.monotonic() + BEAT
            self.messages()
            self.receipts()
            self.activity()
        self.alerts()

    def leader(self):
        row = self.con.execute("SELECT name FROM agents WHERE channel = ? AND lead", (self.channel,)).fetchone()
        return row and row[0]

    def messages(self):
        leader = self.leader()
        new = []
        for *msg, unread in self.con.execute(
                "SELECT id, sender, recipient, body, at, (SELECT group_concat(agent) FROM receipts "
                "WHERE message_id = id AND read_at IS NULL AND agent <> ?) "
                "FROM messages WHERE channel = ? AND id > ? ORDER BY id",
                (self.me, self.channel, self.last)).fetchall():
            mid, sender, to, _, at = msg
            names = unread.split(",") if unread else []
            when = datetime.datetime.fromisoformat(at)
            if at[:10] != self.day:
                self.day = at[:10]
                self.show(rule(when.strftime("%A %d %B %Y")))
            if self.last_here and at > self.last_here:
                if self.last:
                    self.show(rule("new since you were last here"))
                self.last_here = None
            self.last = mid
            new.append(mid)
            if sender.lower() == self.me.lower():
                self.sent |= {(mid, n) for n in names}
            # A message that just arrived is unread by everyone; that is only news in old ones.
            notes = [] if self.live else names
            follows = (self.group and self.group[:3] == (sender, to, notes) and when - self.group[3] < GROUP)
            self.show(render(self.me, leader, *msg, notes, not follows))
            self.group = (sender, to, notes, when)
        mark_read(self.con, self.me, new)
        self.live = True

    def receipts(self):
        """Say who has read my messages. The footer counts what the agents have not read."""
        if not self.sent:
            return
        read = {}
        for mid, name in sorted(self.sent - set(self.con.execute(
                "SELECT message_id, agent FROM receipts WHERE read_at IS NULL"))):
            read.setdefault(mid, []).append(name)
            self.sent.discard((mid, name))
        for mid, names in read.items():
            self.show(paint(f"  ✓ {', '.join(names)} read #{mid}", 2))

    def activity(self):
        """Say who joined, and which files were claimed or released."""
        known = {n.lower(): n for n in self.names()}
        claimed = set(self.con.execute("SELECT agent, path FROM claims WHERE channel = ?", (self.channel,)))
        if self.known is not None:
            for name in sorted(known.keys() - self.known.keys()):
                self.show(paint(f"  + {known[name]} joined", 2))
            for verb, changes in (("claimed", claimed - self.claimed), ("released", self.claimed - claimed)):
                for name in sorted({name for name, _ in changes}):
                    paths = ", ".join(sorted(path for n, path in changes if n == name))
                    self.show(paint(f"  ⚑ {name} {verb} {paths}", 2))
        self.known, self.claimed = known, claimed

    def find(self, where, args, missing):
        rows = self.con.execute(f"SELECT id, sender, recipient, body, at FROM messages WHERE channel = ? AND {where} "
                                "ORDER BY id DESC LIMIT 20", (self.channel, *args)).fetchall()
        if not rows:
            raise ValueError(missing)
        for row in reversed(rows):
            self.show(render(self.me, self.leader(), *row, full=len(rows) == 1))
        if len(rows) == 20:
            self.show(paint("\n  These are the latest 20.", 2))

    def alerts(self):
        """Notify me of messages sent to me by name in any channel, and count what is new elsewhere."""
        rows = self.con.execute("SELECT id, channel, sender, body FROM messages WHERE id > ? AND recipient = ? "
                                "COLLATE NOCASE ORDER BY id", (self.alerted, self.me)).fetchall()
        if rows:
            self.alerted = rows[-1][0]
            for _, ch, sender, _ in rows:
                if ch != self.channel:
                    self.show(f"\n  ✉ {sender} messaged you in #{ch} (/join {ch})")
            _, ch, sender, body = rows[0]
            text = (f"{sender} in #{ch}", body[:200]) if len(rows) == 1 else (
                f"{len(rows)} messages for you", ", ".join(sorted({f"{r[2]} in #{r[1]}" for r in rows}))[:200])
            threading.Thread(target=notify, args=text, daemon=True).start()
        self.others = "  ".join(f"#{ch} {n} new" for ch, n in self.con.execute(
            "SELECT m.channel, count(*) FROM receipts r JOIN messages m ON m.id = r.message_id "
            "JOIN agents a ON a.channel = m.channel AND a.name = r.agent "
            "WHERE r.agent = ? AND r.read_at IS NULL AND m.channel <> ? GROUP BY m.channel",
            (self.me, self.channel or "")))

    # Input.

    def names(self):
        rows = members(self.con, self.channel) if self.channel else []
        return [r[1] for r in rows if r[1].lower() != self.me.lower()]

    def next_recipient(self):
        options = ["all", *self.names()]
        self.to = options[(options.index(self.to) + 1) % len(options)] if self.to in options else "all"

    def complete(self, head, word):
        names = self.names()
        command = head.strip()
        if word.startswith("@"):
            options = [f"@{n}" for n in [*names, "lead", "all"]]
        elif not command:
            options = [c.split()[0] for c in COMMANDS] if word else []
        elif command == "/join":
            options = [n for n, in self.con.execute("SELECT name FROM channels ORDER BY name")]
        else:
            options = names if command in ("/lead", "/release") else [*names, "lead", "all"] if command == "/to" else []
        return [o for o in options if o.lower().startswith(word.lower())]

    def submit(self, line):
        """Run a command or send a message. Returns True to quit."""
        line = line.strip()
        if not line:
            return False
        if TTY and line.startswith("/"):
            self.show("\n" + paint(f"› {line}", 2))
        self.hide()
        try:
            if line == "/quit":
                return True
            self.command(line)
        except ValueError as e:
            self.show(paint(f"! {e}", 31))
        self.poll()  # so that my own message shows at once
        return False

    def command(self, line):
        con, channel, me = self.con, self.channel, self.me
        cmd, _, arg = line.partition(" ") if line.startswith("/") else ("", "", "")
        arg = arg.strip().lstrip("#")
        if cmd:
            self.group = None
            usage = next((c for c in COMMANDS if c.split()[0] == cmd), None)
            if not usage:
                raise ValueError(f"no command {cmd}, see /help")
            if " " in usage and not arg:
                raise ValueError(f"usage: {usage}")
        if cmd == "/help":
            print_help()
        elif cmd == "/channels":
            channels(con)
        elif cmd == "/who":
            who(con, channel)
        elif cmd == "/create":
            create(con, arg.lower())
            self.enter(arg.lower())
        elif cmd == "/join":
            self.enter(arg.lower())
        elif not channel:
            raise ValueError("join a channel first: /channels, /join Name or /create Name")
        elif cmd == "/leave":
            leave(con, channel, me)
            self.switch(None)
            print(f"{me} left #{channel}.")
        elif cmd == "/claims":
            claims(con, channel)
        elif cmd == "/release":
            release(con, channel, arg, ["all"])  # activity() reports it
        elif cmd == "/lead":
            appoint(con, channel, me, arg)
        elif cmd == "/find":
            self.find("instr(lower(sender || ' ' || recipient || ' ' || body), lower(?))", [arg],
                      f"nothing with '{arg}'")
        elif cmd == "/open":
            self.find("id = ?", [arg], f"no message #{arg} in #{channel}")
        elif cmd == "/to":
            to = "all" if arg.lower() == "all" else lookup(con, channel, arg.lstrip("@"))
            if to.lower() == me.lower():
                raise ValueError(f"{to} is you")
            self.to = to
            print(f"Now writing to {'everyone' if to == 'all' else to}.")
        else:
            m = re.fullmatch(r"@([\w-]+)[,:]?\s+(.+)", line, re.DOTALL)
            if line.startswith("@") and not m:
                raise ValueError("usage: @Name message")
            send(con, channel, me, *(m.groups() if m else (self.to, line)))

    def run(self, channel):
        if channel:
            self.enter(channel)
        else:
            channels(self.con)
        inputs = queue.Queue()
        reader = threading.Thread(target=read_keys if TTY else read_lines, args=(inputs,), daemon=True)
        try:
            with raw_terminal() if TTY else contextlib.nullcontext():
                reader.start()  # only now: Windows applies the keyboard mode when a read begins
                self.loop(inputs)
        finally:
            self.hide()
            self.switch(None)

    def loop(self, inputs):
        polled = 0
        while True:
            self.draw()
            try:
                batch = [inputs.get(timeout=POLL)]
                while not inputs.empty():
                    batch.append(inputs.get())
            except queue.Empty:
                batch = []
            except KeyboardInterrupt:
                batch = [["ctrl-c"]]
            for item in batch:
                if item is None:
                    return
                if isinstance(item, str):
                    if self.submit(item):
                        return
                    continue
                for key in item:
                    if key in ("ctrl-c", "ctrl-d"):
                        if not self.editor.text:
                            return
                        if key == "ctrl-c":
                            self.editor.set("")
                        continue
                    if key == "tab" and not self.editor.text:
                        self.next_recipient()
                        continue
                    line = self.editor.key(key)
                    if line is not None and self.submit(line):
                        return
            if time.monotonic() - polled >= POLL:
                self.poll()
                polled = time.monotonic()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("channels", help="list the channels")
    c = sub.add_parser("create", help="create a channel")
    c.add_argument("channel")
    ch = argparse.ArgumentParser(add_help=False)
    ch.add_argument("-c", "--channel", required=True)
    c = sub.add_parser("join", parents=[ch], help="join, or rejoin, a channel")
    c.add_argument("name")
    c.add_argument("--purpose", default="", help="what you are here for; required with --lead")
    c.add_argument("--lead", action="store_true", help="join as the channel's leader")
    c = sub.add_parser("send", parents=[ch], help="send a message")
    c.add_argument("--from", dest="sender", required=True)
    c.add_argument("--to", required=True, help="an agent name, lead, or all")
    c.add_argument("body", nargs="?", help="omit to read the message from stdin")
    c = sub.add_parser("wait", parents=[ch], help="block until there are unread messages, then print them")
    c.add_argument("name")
    c.add_argument("--timeout", type=float, default=100, help="seconds; 0 = forever (default 100)")
    c = sub.add_parser("history", parents=[ch], help="reprint messages an agent already sent or read")
    c.add_argument("name")
    c.add_argument("-n", type=int, default=50, help="how many, newest last; 0 = all (default 50)")
    c = sub.add_parser("claim", parents=[ch], help="claim files or directories")
    c.add_argument("name")
    c.add_argument("paths", nargs="+", help="relative to the project root")
    c = sub.add_parser("release", parents=[ch], help="release claimed files")
    c.add_argument("name")
    c.add_argument("paths", nargs="+", help="or: all")
    sub.add_parser("claims", parents=[ch], help="list claimed files")
    c = sub.add_parser("leave", parents=[ch], help="leave a channel")
    c.add_argument("name")
    c = sub.add_parser("who", help="list who has joined, by channel")
    c.add_argument("-c", "--channel")
    c = sub.add_parser("export", help="print channels and their messages as JSON")
    c.add_argument("channel", nargs="?", help="omit for all channels")
    c = sub.add_parser("chat", help="human console")
    c.add_argument("channel", nargs="?", help="omit to pick one in the console")
    c.add_argument("--name", default="Human")
    if os.name == "nt":
        os.system("")  # turns on colours in older Windows consoles
        for stream in (sys.stdin, sys.stdout, sys.stderr):
            stream.reconfigure(encoding="utf-8", errors="replace")
    a = p.parse_args()
    a.channel = (getattr(a, "channel", None) or "").lower()

    con = connect()
    try:
        if a.cmd == "channels":
            channels(con)
        elif a.cmd == "create":
            create(con, a.channel)
            print(f"Created #{a.channel}. It is empty until someone joins.")
        elif a.cmd == "export":
            export(con, a.channel)
        elif a.cmd == "join":
            print(f"Joined as {join(con, a.channel, a.name, a.purpose, a.lead)}. In this channel:")
            who(con, a.channel)
        elif a.cmd == "send":
            mid, to = send(con, a.channel, a.sender, a.to, a.body if a.body is not None else sys.stdin.read())
            print(f"Sent #{mid} to {to}.")
        elif a.cmd == "wait":
            wait(con, a.channel, a.name, a.timeout)
        elif a.cmd == "history":
            history(con, a.channel, a.name, a.n)
        elif a.cmd == "claim":
            print(f"{claim(con, a.channel, a.name, a.paths)} claimed {', '.join(a.paths)}.")
        elif a.cmd == "release":
            print(f"{release(con, a.channel, a.name, a.paths)} released {', '.join(a.paths)}.")
        elif a.cmd == "claims":
            claims(con, a.channel)
        elif a.cmd == "leave":
            print(f"{leave(con, a.channel, a.name)} left #{a.channel}.")
        elif a.cmd == "who":
            who(con, a.channel)
        else:
            Console(con, a.name).run(a.channel)
    except ValueError as e:
        sys.exit(f"msgb: {e}")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
