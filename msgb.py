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
import datetime
import json
import os
import posixpath
import re
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
import uuid

try:
    import readline  # line editing, and lets the console redraw a half-typed line
    msvcrt = None
except ImportError:  # Windows
    readline = None
    import msvcrt

DB = os.environ.get("MSGB_DB") or os.path.expanduser("~/.msgb/msgb.db")
POLL = 0.5  # seconds
BEAT = 5  # seconds between signs of life from a running wait or console
TTY = sys.stdout.isatty()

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


def render(me, leader, mid, sender, to, body, at, unread):
    """One message as the human console shows it."""
    def label(name):
        if name.lower() == me.lower():
            return paint(" you ", "1;30;43") if name == to else paint("you", 1)
        if name == "all":
            return "everyone"
        return paint(name, f"1;{color(name)}") + (" ★" if name == leader else "")

    width = max(20, min(shutil.get_terminal_size().columns - 6, 100))
    lines = []
    for line in body.expandtabs(4).split("\n"):
        indent = line[:len(line) - len(line.lstrip())]
        lines += textwrap.wrap(line, width, subsequent_indent=indent, break_long_words=False,
                               break_on_hyphens=False) or [""]
    head = f"{paint(at[11:16], 2)}  {label(sender)} → {label(to)}  {paint(f'#{mid}', 2)}"
    if unread:
        head += paint(f"  not read by {', '.join(unread)}", 2)
    # The bar runs down the whole body, so its text can't pass for another message.
    bar = paint("│", color(sender))
    return "\n" + "\n".join([head, *(f"  {bar} {line}" for line in lines)])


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


def status(waiter, last):
    age = time.time() - last
    if waiter and age < 3 * BEAT:
        return "listening now"
    if age < 60:
        return "active just now"
    n, unit = (age / 60, "min") if age < 3600 else (age / 3600, "h") if age < 86400 else (age / 86400, "d")
    return f"last active {int(n)} {unit} ago"


def who(con, channel=None):
    last = None
    for ch, name, lead, purpose, waiter, at, unread in con.execute(
            "SELECT channel, name, lead, purpose, waiter, seen, (SELECT count(*) FROM receipts r JOIN messages m "
            "ON m.id = r.message_id WHERE m.channel = a.channel AND r.agent = a.name AND r.read_at IS NULL) "
            "FROM agents a WHERE ? IN (channel, '') ORDER BY channel, lead DESC, name", (channel or "",)):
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


typed = []  # the half-typed line, where there is no readline


def read_line(prompt):
    if readline or not (TTY and sys.stdin.isatty()):
        return input(prompt)
    # ponytail: Windows gets typing, backspace and paste, but no arrow keys or line history
    typed.clear()
    print(prompt, end="", flush=True)
    while True:
        key = msvcrt.getwch()
        if key in "\r\n":
            print()
            line = "".join(typed)
            typed.clear()
            return line
        if key == "\x03":
            raise KeyboardInterrupt
        if key == "\x1a":
            raise EOFError
        if key in "\x00\xe0" and msvcrt.kbhit():
            msvcrt.getwch()  # second half of an arrow or function key
        elif key == "\b":
            if typed:
                typed.pop()
                print("\b \b", end="", flush=True)
        elif key.isprintable():
            typed.append(key)
            print(key, end="", flush=True)


HELP = """Type to message the channel, @Name or @lead to message one agent.
/channels  /create Name  /join Name  /leave  /who  /lead Name  /claims  /release Name  /quit"""


def chat(con, channel, me):
    check_name(me)
    prompt, typing, follower, stop = f"{me}> ", False, None, threading.Event()

    def show(text):
        # ponytail: redraws one line only; use curses if long wrapped input gets messy
        if TTY:
            line = readline.get_line_buffer() if readline else "".join(typed)
            text = f"\r\033[K{text}\n{prompt}{line if typing else ''}"
        print(text, end="" if TTY else "\n", flush=True)

    def alerts(last):
        """Notify me of messages sent to me by name, in any channel."""
        con = connect()
        while True:
            rows = con.execute("SELECT id, channel, sender, body FROM messages "
                               "WHERE id > ? AND recipient = ? COLLATE NOCASE ORDER BY id", (last, me)).fetchall()
            if rows:
                last = rows[-1][0]
                for _, ch, sender, _ in rows:
                    if ch != channel:
                        show(f"\n  ✉ {sender} messaged you in #{ch} (/join {ch})")
                if len(rows) == 1:
                    notify(f"{rows[0][2]} in #{rows[0][1]}", rows[0][3][:200])
                else:
                    senders = sorted({f"{r[2]} in #{r[1]}" for r in rows})
                    notify(f"{len(rows)} messages for you", ", ".join(senders)[:200])
            time.sleep(POLL)

    def follow(channel, stop, last_here):
        con, last, pending, day, live = connect(), 0, set(), "", False
        token, beat = listen(con, channel, me), time.monotonic() + BEAT
        while not stop.is_set():
            if time.monotonic() >= beat:
                seen(con, channel, me)
                beat = time.monotonic() + BEAT
            leader = con.execute("SELECT name FROM agents WHERE channel = ? AND lead", (channel,)).fetchone()
            new = []
            for *msg, unread in con.execute(
                    "SELECT id, sender, recipient, body, at, (SELECT group_concat(agent) FROM receipts "
                    "WHERE message_id = id AND read_at IS NULL AND agent <> ?) "
                    "FROM messages WHERE channel = ? AND id > ? ORDER BY id", (me, channel, last)).fetchall():
                at, names = msg[4], unread.split(",") if unread else []
                if at[:10] != day:
                    day = at[:10]
                    show(rule(datetime.date.fromisoformat(day).strftime("%A %d %B %Y")))
                if last_here and at > last_here:
                    if last:
                        show(rule("new since you were last here"))
                    last_here = None
                last = msg[0]
                new.append(last)
                pending |= {(last, n) for n in names}
                # A message that just arrived is unread by everyone; that is only news in old ones.
                show(render(me, leader and leader[0], *msg, unread=[] if live else names))
            mark_read(con, me, new)
            live = True
            still = set(con.execute("SELECT message_id, agent FROM receipts WHERE read_at IS NULL"))
            read = {}
            for mid, name in sorted(pending - still):
                read.setdefault(name, []).append(f"#{mid}")
            for name, mids in read.items():
                show(paint(f"  ✓ {name} read {' '.join(mids)}", 2))
            pending &= still
            stop.wait(POLL)
        unlisten(con, token)

    def switch(new, last_here=None):
        """Show another channel, or none."""
        nonlocal channel, prompt, follower, stop
        stop.set()
        if follower:
            follower.join()
        channel, follower, stop = new, None, threading.Event()
        prompt = f"#{new} {me}> " if new else f"{me}> "
        if new:
            who(con, new)
            follower = threading.Thread(target=follow, args=(new, stop, last_here), daemon=True)
            follower.start()

    def enter(new):
        row = con.execute("SELECT seen FROM agents WHERE channel = ? AND name = ?", (new, me)).fetchone()
        join(con, new, me, "human operator")
        switch(new, row and time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row[0])))

    newest, = con.execute("SELECT coalesce(max(id), 0) FROM messages").fetchone()
    threading.Thread(target=alerts, args=(newest,), daemon=True).start()
    print(HELP)
    if channel:
        enter(channel)
    else:
        channels(con)
    while True:
        try:
            typing = True
            line = read_line(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            switch(None)
            return print()
        finally:
            typing = False
        cmd, _, arg = line.partition(" ")
        arg = arg.strip().lstrip("#")
        try:
            if not line:
                continue
            if cmd == "/quit":
                return switch(None)
            if cmd == "/channels":
                channels(con)
            elif cmd == "/who":
                who(con, channel)
            elif cmd == "/create" and arg:
                create(con, arg.lower())
                enter(arg.lower())
            elif cmd == "/join" and arg:
                enter(arg.lower())
            elif cmd.startswith("/") and not (cmd in ("/leave", "/claims") or cmd in ("/lead", "/release") and arg):
                raise ValueError(HELP)
            elif not channel:
                raise ValueError("join a channel first: /channels, /join Name or /create Name")
            elif cmd == "/leave":
                leave(con, channel, me)
                print(f"{me} left #{channel}.")
                switch(None)
            elif cmd == "/claims":
                claims(con, channel)
            elif cmd == "/release":
                name = release(con, channel, arg, ["all"])
                print(f"Released everything {name} had claimed.")
            elif cmd == "/lead":
                appoint(con, channel, me, arg)
            else:
                m = re.fullmatch(r"@([\w-]+)[,:]?\s+(.+)", line)
                if line.startswith("@") and not m:
                    raise ValueError("usage: @Name message")
                send(con, channel, me, *(m.groups() if m else ("all", line)))
                if TTY:
                    print("\033[A\r\033[K", end="", flush=True)  # the board echoes it
        except ValueError as e:
            print(paint(f"! {e}", 31))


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
            chat(con, a.channel, a.name)
    except ValueError as e:
        sys.exit(f"msgb: {e}")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
