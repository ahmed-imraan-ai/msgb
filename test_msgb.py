"""Run: python3 test_msgb.py   (each test has its own database, so they run in parallel)"""
import base64
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import msgb

MSGB = msgb.__file__


class Board:
    def __init__(self, tmp, *names):
        # Only this fake is on the PATH, so tests never pop up real notifications. (Windows can't run it: no alerts.)
        fake = os.path.join(tmp, "powershell.exe")
        with open(fake, "w") as f:
            f.write('#!/bin/sh\necho "$4" >> "$0.log"\n')
        os.chmod(fake, 0o755)
        self.alerts = fake + ".log"
        self.env = {**os.environ, "MSGB_DB": os.path.join(tmp, "t.db"), "PATH": tmp}
        self.run("create", "shop")
        for n in names:
            self.run("join", n, "-c", "shop", "--purpose", f"{n} things")

    def start(self, *args, stdout=subprocess.PIPE):
        return subprocess.Popen([sys.executable, MSGB, *args], env=self.env, encoding="utf-8", stdin=subprocess.PIPE,
                                stdout=stdout, stderr=subprocess.PIPE)

    def run(self, *args, stdin="", ok=True):
        p = self.start(*args)
        out, err = p.communicate(stdin, timeout=20)
        assert (p.returncode == 0) == ok, (args, out, err)
        return out + err

    def until(self, text):
        """Wait for text to appear in `who`."""
        deadline = time.monotonic() + 30
        while text not in self.run("who"):
            assert time.monotonic() < deadline, (text, self.run("who"))

    def send(self, sender, to, *body, channel="shop", **kw):
        return self.run("send", "-c", channel, "--from", sender, "--to", to, *body, **kw)

    def wait(self, name, channel="shop"):
        return self.run("wait", name, "-c", channel, "--timeout", "0.1")


def test_messages(tmp):
    b = Board(tmp, "Maya", "Bob", "Ann")
    # direct: only the addressee gets it, once; names ignore case
    b.send("maya", "BOB", "just bob")
    assert "No new" in b.wait("Ann")
    assert "Bob - Bob things (1 unread)" in b.run("who")
    out = b.wait("Bob")
    assert "Maya -> Bob" in out and "just bob" in out
    assert "No new" in b.wait("Bob") and "Bob things (0 unread)" in b.run("who")
    # everyone but the sender; stdin body; control characters dropped; body can't fake a header
    b.send("Maya", "all", stdin="hi `all` $HOME\x1b[2J\n#9 fake\n")
    assert "No new" in b.wait("Maya")
    for n in ("Bob", "Ann"):
        out = b.wait(n)
        assert "hi `all` $HOME" in out and "\x1b" not in out and "\n    #9 fake" in out, out
    # later joiners do not get old broadcasts
    b.run("join", "Late", "-c", "shop", "--purpose", "late")
    assert "No new" in b.wait("Late")


def test_errors(tmp):
    b = Board(tmp, "Maya", "Bob")
    for name, channel in (("all", "shop"), ("Lead", "shop"), ("Eve\n#1", "shop"), ("Eve", "a b")):
        b.run("join", name, "-c", channel, "--purpose", "x", ok=False)
    assert "Joined: Bob, Maya" in b.send("Maya", "Nobody", "x", ok=False)
    b.send("Ghost", "Bob", "x", ok=False)
    b.send("Maya", "Bob", "  ", ok=False)
    b.send("Maya", "Maya", "x", ok=False)
    assert "No new" in b.wait("Bob")


def test_channels(tmp):
    # the same names in another channel are different agents
    b = Board(tmp, "Maya", "Bob")
    assert "#shop - 2 joined, no leader" in b.run("channels")
    # a mistyped channel is refused, with the real ones listed
    assert "Channels: shop" in b.run("join", "Bob", "-c", "shpo", ok=False)
    b.run("create", "Blog")
    assert "#blog - 0 joined" in b.run("channels")
    assert "already exists" in b.run("create", "blog", ok=False)
    b.run("create", "a b", ok=False)
    b.run("join", "Bob", "-c", "Blog", "--purpose", "other bob")
    b.run("join", "Ann", "-c", "blog", "--purpose", "writes")
    b.send("Maya", "Bob", "for shop bob")
    b.send("Maya", "all", "for shop")
    assert "No new" in b.wait("Bob", "blog")
    assert "other bob (0 unread)" in b.run("who", "-c", "blog")
    b.send("Ann", "Bob", "for blog bob", channel="blog")
    out = b.wait("Bob")
    assert "for shop bob" in out and "for shop\n" in out and "blog" not in out
    assert "for blog bob" in b.wait("Bob", "blog")
    assert "has not joined #shop" in b.send("Maya", "Ann", "x", ok=False)
    assert "#blog" in b.run("who") and "#shop" not in b.run("who", "-c", "blog")


def test_leader(tmp):
    b = Board(tmp, "Bob")
    assert "has no leader" in b.send("Bob", "lead", "x", ok=False)
    assert "Maya (leader)" in b.run("join", "Maya", "-c", "shop", "--lead", "--purpose", "leads")
    b.send("Bob", "lead", "ready")
    assert "Bob -> Maya" in b.wait("Maya")
    # one leader per channel; a refused leader is not half-joined; other channels are free
    assert "Maya already leads" in b.run("join", "Eve", "-c", "shop", "--lead", "--purpose", "x", ok=False)
    assert "Eve" not in b.run("who")
    b.run("create", "blog")
    b.run("join", "Eve", "-c", "blog", "--lead", "--purpose", "x")
    # rejoining after a restart keeps the role
    assert "Maya (leader)" in b.run("join", "maya", "-c", "shop", "--purpose", "leads")
    # the human changes the leader from the console, and everyone is told
    b.run("chat", "shop", stdin="/lead Bob\n/lead Nobody\n/quit\n")
    who = b.run("who", "-c", "shop")
    assert "Bob (leader)" in who and "Maya -" in who
    assert "Bob now leads #shop" in b.wait("Maya") and "Bob now leads" in b.wait("Bob")


def test_purpose(tmp):
    # optional for members, required for a leader, kept when rejoining without one
    b = Board(tmp, "Ann")
    assert "  Bob (0 unread)" in b.run("join", "Bob", "-c", "shop")
    assert "Ann - Ann things (0 unread)" in b.run("join", "Ann", "-c", "shop")
    assert "needs a --purpose" in b.run("join", "Maya", "-c", "shop", "--lead", ok=False)
    assert "Maya" not in b.run("who")


def test_console_channels(tmp):
    b = Board(tmp, "Bob")
    out = b.run("chat", stdin="lost\n/join nope\n/create blog\nto blog\n/join #shop\nto shop\n/leave\nlost\n/quit\n")
    assert out.count("! join a channel first") == 2 and "! there is no channel #nope" in out
    assert "to shop" in b.wait("Bob")
    who = b.run("who")
    assert "#blog\n  Human - human operator" in who and who.count("Human") == 1  # left shop, still in blog
    b.run("chat", "nope", ok=False)


def test_console_view(tmp):
    b = Board(tmp, "Bob")
    b.run("join", "Maya", "-c", "shop", "--lead", "--purpose", "leads")
    b.send("Maya", "Bob", "word " * 60 + "\n    code\n#9 fake")
    b.run("chat", "shop", stdin="/quit\n")
    time.sleep(1.1)  # times are stored to the second
    b.send("Bob", "Human", "later")
    b.send("Bob", "all", "to all")
    p = b.start("chat", "shop")
    b.until("Human - human operator (0 unread), listening now")
    p.stdin.write("@Bob mine\n")
    p.stdin.flush()
    b.until("Bob things (2 unread)")
    b.wait("Bob")
    time.sleep(1.5)
    out = p.communicate("/quit\n", timeout=10)[0]
    assert "Maya ★ → Bob  #1  not read by Bob" in out and "Bob →  you " in out and "Bob → everyone" in out, out
    assert "  │     code\n  │ #9 fake" in out
    assert all(len(line) <= 110 for line in out.splitlines())  # long text is wrapped
    assert out.index("── ") < out.index("word") < out.index("new since you were last here") < out.index("later")
    assert "you → Bob  #4" in out and "✓ Bob read #4" in out
    assert "read #1" not in out  # only for my own messages
    # nothing new: no divider
    time.sleep(1.1)
    assert "new since" not in b.run("chat", "shop", stdin="/quit\n")


def test_console_recipient(tmp):
    b = Board(tmp, "Bob", "Ann")
    out = b.run("chat", "shop", stdin="/to bob\njust bob\n@Ann just ann\nbob again\n@all both\n/to Zed\n/to human\n"
                                      "/to all\neveryone\n/quit\n")
    assert "Now writing to Bob." in out and "'Zed' has not joined" in out and "is you" in out
    bob, ann = b.wait("Bob"), b.wait("Ann")
    assert all(x in bob for x in ("just bob", "bob again", "both", "everyone")) and "just ann" not in bob
    assert all(x in ann for x in ("just ann", "both", "everyone")) and "bob" not in ann
    # writing to someone who leaves must not turn into a message to everyone
    p = b.start("chat", "shop")
    p.stdin.write("/to Bob\n")
    p.stdin.flush()
    b.until("listening now")
    time.sleep(1)
    b.run("leave", "Bob", "-c", "shop")
    b.wait("Ann")
    out = p.communicate("secret\n/quit\n", timeout=10)[0]
    assert "'Bob' has not joined" in out and "No new" in b.wait("Ann")


def test_console_find(tmp):
    b = Board(tmp, "Bob", "Ann")
    b.run("create", "blog")
    b.run("join", "Eve", "-c", "blog")
    b.send("Bob", "Ann", "The Cart API is done")
    b.send("Ann", "Bob", "unrelated")
    b.send("Eve", "all", "cart in another channel", channel="blog")
    p = b.start("chat", "shop")
    b.until("Human - human operator (0 unread), listening now")
    b.run("join", "Joe", "-c", "shop")
    b.run("claim", "Joe", "-c", "shop", "src/a", "src/b")
    time.sleep(1.5)
    out = p.communicate("/find cart\n/open #2\n/open 3\n/find zzz\n/find\n/nope\n/quit\n", timeout=10)[0]
    assert out.count("The Cart API is done") == 2 and out.count("unrelated") == 2 and "another channel" not in out
    for error in ("no message #3", "nothing with 'zzz'", "usage: /find text", "no command /nope"):
        assert error in out, out
    assert "+ Joe joined" in out and "⚑ Joe claimed src/a, src/b" in out and "+ Bob" not in out


def test_layout(tmp):
    lines = msgb.layout("# Title\n- " + "word " * 12 + "\n```\n" + "x " * 30 + "\n```\n  1. " + "word " * 12, 40)
    assert lines[0] == "# Title" and lines[1].startswith("- word") and lines[2].startswith("  word")  # hanging indent
    assert "x " * 30 in lines  # code is not re-wrapped
    assert lines[-1].startswith("     word")
    long = "\n".join(str(i) for i in range(40))
    row = ("Me", None, 7, "Bob", "Ann", long, "2026-01-01 10:00:00")
    with mock.patch.object(msgb, "TTY", True), mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
        short = msgb.render(*row)
        assert "│ 19\n  │ … 20 more lines, /open 7" in short and "│ 20\n" not in short
        assert "│ 39" in msgb.render(*row, full=True)


def test_console_groups_messages(tmp):
    b = Board(tmp, "Bob", "Ann")
    for text in ("one", "two"):
        b.send("Bob", "Ann", text)
    b.wait("Ann")
    b.send("Ann", "Bob", "three")
    out = b.run("chat", "shop", stdin="/quit\n")
    assert out.count("Bob → Ann") == 1 and "  │ one\n  │\n  │ two" in out and "Ann → Bob" in out


def test_keys(tmp):
    keys = msgb.parse_keys
    assert keys("hé\x1b[A\x1bOD\r") == (["h", "é", "up", "left", "enter"], "")
    assert keys("a\x1b[") == (["a"], "\x1b[")  # cut off half way: wait for the rest
    assert keys("\x1b[200~x\r\ny") == ([], "\x1b[200~x\r\ny")
    assert keys("\x1b[200~x\r\ny\x1b[201~\r") == (["x", "\n", "y", "enter"], "")  # a paste does not send
    assert keys("\x1b\x1b[5~\x1b[1;5C\x07") == ([], "")  # keys we don't use


def test_editor(tmp):
    e = msgb.Editor(lambda head, word: [o for o in ("@Bob", "@Bea", "@lead") if o.startswith(word)] if word else [])

    def type_(*keys):
        for k in keys:
            line = e.key(k)
        return line

    assert type_(*"helo", "left", "l", "end", "!", "enter") == "hello!" and e.text == ""
    type_(*"one two  ", "ctrl-w")
    assert e.text == "one "
    type_("home", "delete", "right", "backspace", "ctrl-k")
    assert e.text == ""
    # history, and back to what was being typed
    type_(*"second", "enter", *"draft", "up", "up", "up")
    assert e.text == "hello!"
    type_("down", "down", "down")
    assert e.text == "draft"
    # Tab cycles, and leaves the rest of the line alone
    type_("home", "@", "B", "tab")
    assert e.text == "@Bob draft"
    type_("tab")
    assert e.text == "@Bea draft"
    type_("ctrl-u", "tab")
    assert e.text == "draft"
    # a long line scrolls to keep the cursor in view; wide characters take two columns
    e.set("x" * 50 + "日本")
    text, column = e.view(20)
    assert text.endswith("日本") and column == msgb.cells(text) <= 19
    e.key("home")
    assert e.view(20) == ("x" * 19, 0)
    assert msgb.cells("e\u0301") == 1


def test_leader_sees_everything(tmp):
    b = Board(tmp, "Bob", "Ann", "Joe")
    b.send("Bob", "Ann", "before")
    b.run("join", "Maya", "-c", "shop", "--lead", "--purpose", "leads")
    b.send("Bob", "Ann", "between us")
    out = b.wait("Maya")
    assert "Bob -> Ann" in out and "between us" in out and "before" not in out
    assert "between us" in b.wait("Ann") and "No new" in b.wait("Joe")
    b.send("Ann", "Maya", "once")
    assert b.wait("Maya").count("once") == 1
    # a leader's history covers the whole channel, so a new leader can catch up
    assert "before" in b.run("history", "Maya", "-c", "shop")


def test_history(tmp):
    b = Board(tmp, "Bob", "Ann", "Joe")
    assert "no messages" in b.run("history", "Bob", "-c", "shop")
    b.send("Ann", "Bob", "first")
    b.wait("Bob")
    b.send("Bob", "Ann", "second")
    b.send("Ann", "Joe", "private")
    b.send("Ann", "Bob", "third")
    out = b.run("history", "Bob", "-c", "shop")
    assert out.index("first") < out.index("second") and "private" not in out
    assert "third" not in out and "1 unread" in out  # not marked read by history
    assert "first" not in b.run("history", "Bob", "-c", "shop", "-n", "1")
    assert "third" in b.wait("Bob")
    # still there after a restart, or for a replacement under the same name
    b.run("leave", "Bob", "-c", "shop")
    b.run("join", "bob", "-c", "shop")
    out = b.run("history", "bob", "-c", "shop", "-n", "0")
    assert "first" in out and "second" in out and "third" in out


def test_status(tmp):
    b = Board(tmp, "Bob")
    db = sqlite3.connect(b.env["MSGB_DB"], timeout=30)

    def age(seconds):
        with db:
            db.execute("UPDATE agents SET seen = ?", (time.time() - seconds,))

    assert "Bob things (0 unread), active just now" in b.run("who")
    w = b.start("wait", "Bob", "-c", "shop", "--timeout", "0")
    b.until("listening now")
    age(600)
    b.until("listening now")  # a live wait keeps giving signs of life
    w.kill()
    w.communicate()
    age(600)
    assert "last active 10 min ago" in b.run("who")  # a killed wait does not count as listening
    b.wait("Bob")
    assert "active just now" in b.run("who")
    db.close()


def test_claims(tmp):
    b = Board(tmp, "Bob", "Ann")
    c = ("-c", "shop")
    b.run("claim", "Bob", *c, "src/api", "./docs//a.md")
    assert "docs/a.md - Bob" in b.run("claims", *c)
    # the same path, inside it, and around it are all taken, and then nothing at all is claimed
    for p in ("src/api", "src/api/x.py", "src", "."):
        assert "src/api (Bob)" in b.run("claim", "Ann", *c, "free.py", p, ok=False)
    assert "Ann" not in b.run("claims", *c)
    b.run("claim", "Ann", *c, "src/api2")
    b.run("claim", "Bob", *c, "src/api/x.py")  # overlapping yourself is fine
    assert "src/api (Bob)" in b.run("claim", "Ann", *c, "SRC\\Api", ok=False)  # Windows spelling
    for p in ("/etc/passwd", "../x", "", "C:\\x", "\\x"):
        b.run("claim", "Ann", *c, p, ok=False)
    b.run("release", "Ann", *c, "src/api", ok=False)
    b.run("release", "Bob", *c, "docs/a.md")
    b.run("claim", "Ann", *c, "docs", "all")
    b.run("release", "Ann", *c, "./all")  # a file that happens to be called all
    assert "docs - Ann" in b.run("claims", *c)
    assert {"path": "docs", "agent": "Ann"}.items() <= json.loads(b.run("export", "shop"))[0]["claims"][0].items()
    # other channels are separate; the console can release; leaving releases
    b.run("create", "blog")
    b.run("join", "Ann", "-c", "blog")
    b.run("claim", "Ann", "-c", "blog", "src/api")
    out = b.run("chat", "shop", stdin="/claims\n/release bob\n/quit\n")
    assert "src/api - Bob" in out and "⚑ Bob released src/api, src/api/x.py" in out
    assert "Bob" not in b.run("claims", *c)
    b.run("leave", "Ann", *c)
    assert "No files" in b.run("claims", *c) and "Ann" in b.run("claims", "-c", "blog")


def test_concurrent_claims(tmp):
    b = Board(tmp, *(f"a{i}" for i in range(8)))
    ps = [b.start("claim", f"a{i}", "-c", "shop", "same.py") for i in range(8)]
    for p in ps:
        p.communicate(timeout=40)
    assert sorted(p.returncode for p in ps) == [0] + [1] * 7


def test_alerts(tmp):
    b = Board(tmp, "Bob", "Ann")
    b.run("chat", "shop", stdin="/quit\n")
    b.run("create", "blog")
    b.run("join", "Human", "-c", "blog")
    b.run("join", "Eve", "-c", "blog")
    b.send("Bob", "Human", "old news")
    p = b.start("chat", "shop")
    b.until("listening now")
    b.send("Bob", "Ann", "not for you")
    b.send("Bob", "all", "for everyone")
    time.sleep(1)
    assert not os.path.exists(b.alerts)  # only new messages addressed to the human by name
    nasty = "'); Remove-Item x; $(calc) `whoami`"
    b.send("Eve", "Human", nasty, channel="blog")
    for _ in range(200 if os.name == "posix" else 30):
        if os.path.exists(b.alerts) and os.path.getsize(b.alerts):
            break
        time.sleep(0.1)
    out = p.communicate("/quit\n", timeout=10)[0]
    assert "Eve messaged you in #blog" in out
    if os.name == "posix":
        with open(b.alerts) as f:
            script = base64.b64decode(f.read()).decode("utf-16-le")
        assert base64.b64encode(nasty.encode()).decode() in script and "Remove-Item" not in script


def test_notify_commands(tmp):
    # the command built for each platform; the text is only ever data
    for tool, before in (("powershell.exe", None), ("osascript", "end run"), ("notify-send", "--")):
        with mock.patch.object(msgb, "shutil") as sh, mock.patch.object(msgb, "subprocess") as sp:
            sh.which = lambda name: name == tool
            msgb.notify("Bob in #shop", '"; do shell script "x"')
        cmd = sp.run.call_args[0][0]
        assert cmd[0] == tool
        if before:
            assert cmd[-3:] == [before, "Bob in #shop", '"; do shell script "x"']
    with mock.patch.object(msgb, "shutil") as sh, mock.patch.object(msgb, "subprocess") as sp:
        sh.which = lambda name: None
        msgb.notify("a", "b")
        assert not sp.run.called


def test_export(tmp):
    b = Board(tmp, "Bob", "Ann")
    b.run("join", "Maya", "-c", "shop", "--lead", "--purpose", "leads")
    b.run("create", "blog")
    b.send("Maya", "all", 'caf\u00e9 "quoted"\nline two')
    b.wait("Bob")
    shop, = json.loads(b.run("export", "Shop"))
    assert shop["channel"] == "shop"
    assert {"name": "Maya", "purpose": "leads", "leader": True} in shop["agents"] and len(shop["agents"]) == 3
    m, = shop["messages"]
    assert (m["from"], m["to"], m["body"]) == ("Maya", "all", 'caf\u00e9 "quoted"\nline two')
    assert m["read_at"]["Bob"] and m["read_at"]["Ann"] is None and "Maya" not in m["read_at"]
    assert "caf\u00e9" in b.wait("Ann")  # exporting does not mark as read
    # messages from agents who have left are kept
    b.run("leave", "Maya", "-c", "shop")
    both = json.loads(b.run("export"))
    assert [c["channel"] for c in both] == ["blog", "shop"] and both[0]["messages"] == []
    assert [m["from"] for m in both[1]["messages"]] == ["Maya", "Maya"]
    b.run("export", "nope", ok=False)


def test_waiting(tmp):
    # a blocked wait wakes up, and a newer wait retires the older one
    b = Board(tmp, "Bob", "Ann")
    old = b.start("wait", "Bob", "-c", "shop", "--timeout", "0")
    b.until("listening now")
    new = b.start("wait", "Bob", "-c", "shop", "--timeout", "0")
    assert "took over" in old.communicate(timeout=10)[1]
    b.send("Ann", "Bob", "wake up")
    assert "wake up" in new.communicate(timeout=10)[0]
    # output that could not be written leaves the message unread
    b.send("Ann", "Bob", "do not lose me")
    r, w = os.pipe()
    os.close(r)  # nobody is reading
    p = b.start("wait", "Bob", "-c", "shop", stdout=w)
    os.close(w)
    p.communicate(timeout=10)
    assert p.returncode != 0
    assert "do not lose me" in b.wait("Bob")


def test_leave(tmp):
    b = Board(tmp, "Bob", "Ann")
    b.run("join", "Maya", "-c", "shop", "--lead", "--purpose", "leads")
    b.run("create", "blog")
    b.run("join", "Bob", "-c", "blog", "--purpose", "other bob")
    w = b.start("wait", "Bob", "-c", "shop", "--timeout", "0")
    b.until("listening now")
    b.run("leave", "bob", "-c", "shop")
    assert "Bob left #shop" in w.communicate(timeout=10)[1]
    who = b.run("who")
    assert "Bob things" not in who and "other bob" in who  # only this channel
    # the leader is told, the others are not disturbed
    assert "Bob left #shop." in b.wait("Maya") and "No new" in b.wait("Ann")
    b.send("Ann", "Bob", "x", ok=False)
    b.run("leave", "Bob", "-c", "shop", ok=False)
    # when the leader leaves everyone is told, and the role is free
    b.run("leave", "Maya", "-c", "shop")
    assert "Maya left #shop, which now has no leader" in b.wait("Ann")
    b.send("Ann", "lead", "x", ok=False)
    assert "Bob (leader)" in b.run("join", "Bob", "-c", "shop", "--lead", "--purpose", "back")


def test_concurrent_senders(tmp):
    b = Board(tmp, "Bob", "Ann")
    ps = [b.start("send", "-c", "shop", "--from", "Ann", "--to", "Bob", f"n{i}.") for i in range(20)]
    for p in ps:
        p.communicate(timeout=40)
        assert p.returncode == 0
    out = b.wait("Bob")
    assert all(f"n{i}." in out for i in range(20))


def isolated(test):
    start = time.monotonic()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            test(tmp)
        error = None
    except Exception:
        error = traceback.format_exc()
    print(f"{'FAIL' if error else 'ok  '} {test.__name__} ({time.monotonic() - start:.1f}s)", flush=True)
    return error


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    tests = [f for n, f in list(globals().items()) if n.startswith("test_")]
    with ThreadPoolExecutor(min(8, os.cpu_count() or 1)) as pool:
        errors = [e for e in pool.map(isolated, tests) if e]
    sys.exit("\n".join(errors) if errors else print(f"all {len(tests)} tests passed"))
