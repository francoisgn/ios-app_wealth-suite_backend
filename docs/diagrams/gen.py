#!/usr/bin/env python3
"""Build the two README diagrams as .excalidraw files (light + dark).

Usage: python3 gen.py OUTDIR
Writes functional (how bank data reaches the phone) and architecture (what the
backend is made of), each as NAME.excalidraw and NAME-dark.excalidraw. Layout
as code: fixed coordinates, fixed seeds, so a second run gives the same files.
"""

import json
import random
import sys

LIGHT = {"bg": "#ffffff", "ink": "#1e1e1e", "muted": "#6b737c", "claude": "#d97757", "stop": "#c92a2a"}
DARK = {"bg": "#0d1117", "ink": "#d0d7de", "muted": "#8b949e", "claude": "#d97757", "stop": "#ff8787"}
# light fill -> dark fill (same hue, low luminance)
FILLS = {
    "blue": ("#a5d8ff", "#1b3a57"),
    "green": ("#b2f2bb", "#1d4428"),
    "teal": ("#c3fae8", "#143f37"),
    "red": ("#ffc9c9", "#562525"),
    "violet": ("#d0bfff", "#35275c"),
    "yellow": ("#ffec99", "#4a3f12"),
    "claude": ("#f9d9cb", "#5c2f1f"),
    "gray": ("#e9ecef", "#262c33"),
    "none": ("transparent", "transparent"),
}
EXCALIFONT = 5
CHAR_W = 0.5  # average glyph width / font size, enough to size free text


class Scene:
    def __init__(self, dark):
        self.dark = dark
        self.pal = DARK if dark else LIGHT
        self.els = []
        self.n = 0
        self.rnd = random.Random(42)  # noqa: S311 - fixed seeds, not a secret

    def _base(self, kind, x, y, w, h, **kw):
        self.n += 1
        el = {
            "id": f"{kind[:2]}{self.n}",
            "type": kind,
            "x": x,
            "y": y,
            "width": w,
            "height": h,
            "angle": 0,
            "strokeColor": self.pal["ink"],
            "backgroundColor": "transparent",
            "fillStyle": "solid",
            "strokeWidth": 2,
            "strokeStyle": "solid",
            "roughness": 1,
            "opacity": 100,
            "groupIds": [],
            "frameId": None,
            "roundness": None,
            "seed": self.rnd.randint(1, 2**31 - 1),
            "version": 1,
            "versionNonce": self.rnd.randint(1, 2**31 - 1),
            "isDeleted": False,
            "boundElements": [],
            "updated": 1,
            "link": None,
            "locked": False,
        }
        el.update(kw)
        self.els.append(el)
        return el

    def text(self, x, y, s, size=20, align="left", w=None, color=None, container=None, valign="top"):
        lines = s.split("\n")
        h = len(lines) * size * 1.25
        if w is None:
            w = max(len(line) for line in lines) * size * CHAR_W
        return self._base(
            "text",
            x,
            y,
            w,
            h,
            text=s,
            originalText=s,
            fontSize=size,
            fontFamily=EXCALIFONT,
            textAlign=align,
            verticalAlign=valign,
            containerId=container,
            lineHeight=1.25,
            autoResize=True,
            strokeColor=self.pal.get(color, color) or self.pal["ink"],
        )

    def note(self, x, y, s, size=18, color="muted"):
        return self.text(x, y, s, size=size, color=color)

    def box(self, x, y, w, h, label="", fill="gray", size=20, dashed=False, ellipse=False, stroke=None, width=2):
        el = self._base(
            "ellipse" if ellipse else "rectangle",
            x,
            y,
            w,
            h,
            backgroundColor=FILLS[fill][1 if self.dark else 0],
            strokeStyle="dashed" if dashed else "solid",
            strokeWidth=width,
            strokeColor=self.pal.get(stroke, stroke) or self.pal["ink"],
            roundness=None if ellipse else {"type": 3},
        )
        if label:
            th = (label.count("\n") + 1) * size * 1.25
            t = self.text(
                x + 6, y + (h - th) / 2, label, size=size, align="center", w=w - 12, container=el["id"], valign="middle"
            )
            el["boundElements"].append({"type": "text", "id": t["id"]})
        return el

    def frame(self, x, y, w, h, title, size=22, stroke="muted", width=2):
        el = self.box(x, y, w, h, fill="none", dashed=True, stroke=stroke, width=width)
        if title:
            self.text(x + 14, y + 10, title, size=size, color=stroke)
        return el

    def arrow(self, pts, both=False, dashed=False, start=None, end=None, color=None):
        x0, y0 = pts[0]
        rel = [[px - x0, py - y0] for px, py in pts]
        xs = [p[0] for p in rel]
        ys = [p[1] for p in rel]
        el = self._base(
            "arrow",
            x0,
            y0,
            max(xs) - min(xs),
            max(ys) - min(ys),
            points=rel,
            lastCommittedPoint=None,
            startArrowhead="arrow" if both else None,
            endArrowhead="arrow",
            elbowed=False,
            strokeStyle="dashed" if dashed else "solid",
            strokeColor=self.pal.get(color, color) or self.pal["ink"],
            roundness={"type": 2} if len(pts) == 2 else None,
            startBinding=None,
            endBinding=None,
        )
        for key, tgt in (("startBinding", start), ("endBinding", end)):
            if tgt is not None:
                el[key] = {"elementId": tgt["id"], "focus": 0, "gap": 4}
                tgt["boundElements"].append({"type": "arrow", "id": el["id"]})
        return el

    def doc(self):
        return {
            "type": "excalidraw",
            "version": 2,
            "source": "https://excalidraw.com",
            "elements": self.els,
            "appState": {"viewBackgroundColor": self.pal["bg"], "gridSize": None},
            "files": {},
        }


def functional(dark):
    """From a Powens webhook to the phone, with the checks along the way."""
    s = Scene(dark)
    s.text(40, 20, "Wealth backend: how bank data reaches your iPhone", size=30)
    s.note(40, 66, "solid: this repository · dashed: outside it")
    x, w, mid = 250, 380, 440
    right = x + w

    powens = s.box(x, 110, w, 84, "Powens (cloud)\nreads your banks", fill="violet", dashed=True)
    sig = s.box(x, 260, w, 84, "Signed by Powens?\nHMAC and a recent date", fill="yellow")
    no_sig = s.box(690, 260, 220, 84, "Refused: 401\n(503 without a key)", fill="red", stroke="stop", size=18)
    who = s.box(x, 410, w, 84, "Your Powens user?\nthe one set up on this host", fill="yellow")
    aside = s.box(690, 410, 220, 84, "Set aside\nanswered, not stored", fill="gray", size=18)
    state = (
        "SQLite, at your home\nraw event once, kept 90 days\nstate: accounts, transactions,\ninvestments, your edits"
    )
    db = s.box(x, 560, w, 124, state, fill="teal")
    calls = s.box(30, 572, 160, 100, "Calls to Powens\nwith the token\nkept at home", fill="green", size=18)
    api = s.box(x, 770, w, 84, "/api\nserves the state, takes your edits", fill="green")
    cert = s.box(x, 920, w, 84, "Client certificate?\nchecked by Caddy, then by the app", fill="yellow")
    no_cert = s.box(690, 920, 220, 84, "Refused: 403", fill="red", stroke="stop", size=18)
    phone = s.box(x, 1080, w, 90, "You, on the iPhone app\n(another repository)", fill="blue", dashed=True)

    s.arrow([(mid, 194), (mid, 260)], start=powens, end=sig)
    s.text(mid + 14, 214, "webhook", size=18)
    s.arrow([(right, 302), (690, 302)], start=sig, end=no_sig, color="stop")
    s.text(right + 14, 272, "no", size=18, color="stop")
    s.arrow([(mid, 344), (mid, 410)], start=sig, end=who)
    s.text(mid + 14, 364, "yes", size=18)
    s.arrow([(right, 452), (690, 452)], start=who, end=aside)
    s.text(right + 14, 422, "no", size=18)
    s.arrow([(mid, 494), (mid, 560)], start=who, end=db)
    s.text(mid + 14, 514, "yes", size=18)

    # What the backend asks Powens: after a stored sync event, or when the phone asks.
    s.arrow([(x, 622), (190, 622)], both=True, start=db, end=calls)
    s.text(124, 516, "after a sync:\ninvestments", size=18)
    s.arrow([(x, 812), (60, 812), (60, 672)], start=api, end=calls)
    s.text(74, 744, "refresh banks,\nlink to add one", size=18)
    s.arrow([(110, 572), (110, 152), (x, 152)], start=calls, end=powens)

    s.arrow([(mid, 684), (mid, 770)], both=True, start=db, end=api)
    s.arrow([(mid, 920), (mid, 854)], start=cert, end=api)
    s.text(mid + 14, 874, "yes", size=18)
    s.arrow([(right, 962), (690, 962)], start=cert, end=no_cert, color="stop")
    s.text(right + 14, 932, "no", size=18, color="stop")
    s.arrow([(mid, 1080), (mid, 1004)], start=phone, end=cert)
    s.text(mid + 14, 1030, "HTTPS request", size=18)
    s.arrow([(right, 1125), (940, 1125), (940, 152), (right, 152)], start=phone, end=powens)
    s.text(right + 20, 1136, "you add a bank on the\nPowens web page, not here", size=18)
    return s.doc()


def architecture(dark):
    """The files of the repository, where they run, and what they talk to."""
    s = Scene(dark)
    s.text(40, 20, "Wealth backend: what it is made of", size=30)
    s.note(40, 66, "solid: this repository · dashed: outside it, or files kept on the host")

    powens = s.box(100, 110, 270, 84, "Powens (cloud)\nbank aggregation API", fill="violet", dashed=True)
    phone = s.box(430, 110, 300, 84, "iPhone app\nios-app_wealth-suite", fill="blue", dashed=True)

    host = s.frame(80, 270, 835, 545, "")
    s.text(596, 284, "Home Docker host: compose.yaml", size=18, color="muted")
    caddy = s.box(
        230, 330, 440, 90, "Caddy container: Caddyfile\nTLS, client certificates, 404 elsewhere", fill="yellow"
    )
    certs = s.box(725, 330, 170, 90, "certs/\nserver cert,\nclient CA", fill="gray", dashed=True, size=18)
    app = s.box(100, 480, 795, 150, fill="none", stroke="claude", width=4)
    s.text(172, 492, "app container: Dockerfile, app/", size=18, color="claude")
    client = s.box(115, 530, 210, 80, "powens.py\nPowens API client", fill="green", size=18)
    server = s.box(385, 530, 240, 80, "server.py, signature.py\nroutes, HMAC check", fill="green", size=18)
    store = s.box(685, 530, 195, 80, "store.py, extras.py\nstate and edits", fill="green", size=18)
    env = s.box(115, 700, 330, 90, "secrets.env\nPowens client keys, webhook key", fill="gray", dashed=True, size=18)
    data = s.box(560, 700, 320, 90, "data/\nSQLite, Powens user token", fill="teal", dashed=True, size=18)

    s.arrow([(300, 194), (300, 330)], start=powens, end=caddy)
    s.text(314, 218, "webhooks", size=18)
    s.arrow([(570, 194), (570, 330)], start=phone, end=caddy)
    s.text(584, 218, "/api with its certificate", size=18)
    s.arrow([(145, 530), (145, 194)], start=client, end=powens)
    s.text(159, 218, "API calls", size=18)
    s.arrow([(725, 375), (670, 375)], start=certs, end=caddy)
    s.arrow([(600, 420), (600, 530)], start=caddy, end=server)
    s.text(614, 438, "app port never published", size=18)
    s.arrow([(385, 570), (325, 570)], start=server, end=client)
    s.arrow([(625, 570), (685, 570)], both=True, start=server, end=store)
    s.arrow([(780, 610), (780, 700)], both=True, start=store, end=data)
    s.arrow([(280, 700), (280, 630)], start=env, end=app)
    s.text(294, 654, "environment", size=18)

    s.frame(80, 890, 835, 190, "")
    s.text(415, 902, "Operator's Mac", size=20, color="muted")
    deploy = s.box(100, 940, 260, 120, "deploy/\ndeploy.sh, set-secrets.sh,\npowens-hmac.sh", fill="green", size=18)
    keys = s.box(420, 960, 160, 80, "macOS\nkeychain", fill="violet", dashed=True, size=18)
    mtls = s.box(640, 940, 255, 120, "mtls/\nmake-ca.sh,\nissue-client.sh", fill="green", size=18)
    s.arrow([(230, 940), (230, 815)], start=deploy, end=host)
    s.text(244, 838, "over ssh: the code, secrets.env, the client CA", size=18)
    s.arrow([(420, 1000), (360, 1000)], both=True, start=keys, end=deploy)
    s.arrow([(640, 1000), (580, 1000)], both=True, start=mtls, end=keys)
    s.arrow([(895, 1000), (955, 1000), (955, 152), (730, 152)], dashed=True, start=mtls, end=phone)
    s.text(748, 122, "one .p12 per device", size=18)

    ci = "GitHub Actions: .github/workflows/ci.yml\nlinters, tests/ and a secret scan; it never deploys"
    s.box(80, 1120, 835, 84, ci, fill="gray")
    return s.doc()


def main():
    out = sys.argv[1]
    for name, fn in (("functional", functional), ("architecture", architecture)):
        for dark, suffix in ((False, ""), (True, "-dark")):
            with open(f"{out}/{name}{suffix}.excalidraw", "w") as f:
                json.dump(fn(dark), f, indent=1)
                f.write("\n")


if __name__ == "__main__":
    main()
