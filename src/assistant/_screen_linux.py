"""Read and press the controls of ONE window through the accessibility bus.

Runs under the system python (which has gi) as a child of `screen.py`: one JSON
request per line on stdin, one JSON answer per line on stdout, and it leaves by
itself when idle. A password field is reported by role only; its name and
contents are never read.
"""
from __future__ import annotations

import json
import select
import sys
import time

MAX_NODES = 4000
SECONDS = 4.0
IDLE_S = 120
FIELDS = {"entry", "text", "spin button", "combo box", "terminal", "document text",
          "paragraph", "editbar", "search box", "section"}
PRESS = ("press", "click", "activate", "jump", "toggle", "select", "dodefault",
         "do default", "open", "expand or collapse", "showmenu")


def fail(reason):
    return {"error": reason}


def answer(ask, Atspi):
    state, role_of = Atspi.StateType, Atspi.Role
    desktop = Atspi.get_desktop(0)
    windows = []
    for i in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(i)
        if app is None or app.get_process_id() != ask["pid"]:
            continue
        windows += [w for w in (app.get_child_at_index(j) for j in range(app.get_child_count()))
                    if w is not None]
    if len(windows) > 1:
        # One process, several windows: only an unambiguous title will do.
        named = [w for w in windows if (w.get_name() or "") == ask["title"]]
        if len(named) != 1:
            named = [w for w in windows if w.get_state_set().contains(state.ACTIVE)] \
                if ask.get("focused") else []
        windows = named
    if len(windows) != 1:
        return fail("no-window")

    controls, nodes = [], []
    stack, seen, stop = [windows[0]], 0, time.monotonic() + SECONDS
    whole = True
    while stack:
        node = stack.pop()
        seen += 1
        if seen > MAX_NODES or time.monotonic() > stop:
            whole = False
            break
        try:
            states = node.get_state_set()
            if node is not windows[0] and not states.contains(state.SHOWING):
                continue
            role = (node.get_role_name() or "").lower()
            if node.get_role() == role_of.PASSWORD_TEXT or role == "password text":
                controls.append({"name": "", "role": "password text", "secret": True})
                nodes.append(node)
                continue
            action = node.get_action_iface()
            verbs = [(action.get_action_name(k) or "").lower()
                     for k in range(action.get_n_actions())] if action else []
            press = next((verbs.index(v) for v in PRESS if v in verbs), None)
            field = states.contains(state.EDITABLE) and (role in FIELDS)
            if press is not None or field:
                box = node.get_component_iface()
                r = box.get_extents(Atspi.CoordType.WINDOW) if box else None
                if r is None or (r.width > 0 and r.height > 0):
                    controls.append({
                        "name": (node.get_name() or "")[:120], "role": role,
                        "press": press, "field": bool(field),
                        "on": states.contains(state.SENSITIVE) or states.contains(state.ENABLED),
                        "checked": states.contains(state.CHECKED),
                        "focused": states.contains(state.FOCUSED),
                        "at": [r.x, r.y, r.width, r.height] if r else None})
                    nodes.append(node)
            for k in reversed(range(min(node.get_child_count(), 400))):
                child = node.get_child_at_index(k)
                if child is not None:
                    stack.append(child)
        except Exception:
            whole = False

    if ask["do"] == "list":
        return {"controls": controls, "whole": whole}

    # Acting: the caller names what it saw; anything but one match is refused.
    want = ask["control"]
    same = [i for i, c in enumerate(controls)
            if c["role"] == want["role"] and c["name"] == want["name"]
            and not c.get("secret")]
    if len(same) > 1:
        same = [i for i in same if controls[i].get("at") == want.get("at")]
    if len(same) != 1:
        return fail("gone")
    node, control = nodes[same[0]], controls[same[0]]
    if ask["do"] == "press":
        if not control["on"]:
            return fail("disabled")
        if control["press"] is None or not node.get_action_iface().do_action(control["press"]):
            return fail("refused")
        time.sleep(0.15)
        try:
            checked = node.get_state_set().contains(state.CHECKED)
        except Exception:
            checked = None                      # the press closed its window
        return {"ok": True, "was": control["checked"], "checked": checked}
    if ask["do"] in ("insert", "read", "focus"):
        if not control["field"]:
            return fail("not-a-field")
        reader = node.get_text_iface()

        def text():
            return Atspi.Text.get_text(reader, 0, -1) if reader else None
        if ask["do"] == "read":
            return {"text": text()}
        box = node.get_component_iface()
        if box:
            box.grab_focus()
            time.sleep(0.15)
        if ask["do"] == "insert":
            editor = node.get_editable_text_iface()
            if editor:
                before = text()
                at = Atspi.Text.get_caret_offset(reader) if reader else 0
                editor.insert_text(max(at, 0), ask["text"], len(ask["text"].encode()))
                time.sleep(0.1)
                if text() != before:
                    return {"ok": True, "text": text()}
        return {"ok": False, "text": text(),
                "focused": node.get_state_set().contains(state.FOCUSED)}
    return fail("unknown")


def main():
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi, GLib

    Atspi.init()
    Atspi.set_timeout(1500, 3000)
    events = GLib.MainContext.default()
    while select.select([sys.stdin], [], [], IDLE_S)[0]:
        line = sys.stdin.readline()
        if not line:
            break
        while events.pending():                 # let cached names and states catch up
            events.iteration(False)
        try:
            Atspi.get_desktop(0).clear_cache()
            made = answer(json.loads(line), Atspi)
        except Exception as exc:
            made = fail(type(exc).__name__)
        print(json.dumps(made), flush=True)


if __name__ == "__main__":
    main()
