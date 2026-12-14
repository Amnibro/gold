#!/usr/bin/env python3
"""Gold mosaic: verified Gold -> Helium tiles behind a small API, and a lean prompt for small models.

    python3 -I tools/mosaic/mosaic.py search "parse an int from text"      # top tiles
    python3 -I tools/mosaic/mosaic.py get <tile id>                        # one tile in full
    python3 -I tools/mosaic/mosaic.py prompt demos/x.gold [--model-class small]
    python3 -I tools/mosaic/mosaic.py stats
    python3 -I tools/mosaic/mosaic.py serve [--port 8766]                   # GET /api/gold/...

The API mirrors Mosaic's tile record v1 (id, kind, lang, name, summary, body, use, checks) so a
Gold tile can sit in the same catalog as the Helium mosaic's tiles. Routes:

    GET /api/gold/search?q=<words>&k=5        -> {"tiles": [{id, name, summary, score, use}]}
    GET /api/gold/tile/<id>                   -> full tile (gold text, helium body, calls, imports)
    GET /api/gold/exact?text=<gold block>     -> {"hit": tile or null}   (zero-model-call reuse)
    POST /api/gold/prompt {"gold": "...", "budget": "small"} -> {"prompt": "...", "tokens": n}
    GET /api/gold/stats
"""
import argparse, hashlib, json, math, os, re, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harvest import parse_gold  # noqa: E402

STOP = set("the and for with from that this into then each when its are was all any use make it of to in on or by is be as at if an we so do not should must will can write function return given value list a".split())
SYSMSG = ("You are the Gold translator. Gold is a programming language written in plain English; you turn each Gold "
          "block into working Helium code that does exactly what the block says. Reply with code only, in the block "
          "format requested, never prose or markdown fences. Never write comments or blank lines inside code. Call the "
          "existing API listed in the prompt instead of reimplementing it. Tiles (modules under tiles/) are verified "
          "copies of other languages' built-ins: when a block names one by its phrase, such as Python's int() or like "
          "toFixed, call that tile instead of writing the behavior again.")

# Prompt budgets, in estimated tokens. "small" is for Haiku-class and local 3B-30B models.
BUDGETS = {"small": {"examples": 4, "api": 24, "sections": 2, "example_chars": 1600},
           "medium": {"examples": 6, "api": 40, "sections": 3, "example_chars": 2400}}


def toks(text):
    out = []
    for w in re.findall(r"[A-Za-z0-9_]+", text):
        for p in re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", w.replace("_", " ")):
            p = p.lower()
            if len(p) > 3 and p.endswith("s") and not p.endswith("ss"):
                p = p[:-1]
            if len(p) >= 2 and p not in STOP:
                out.append(p)
    return out


def est_tokens(text):
    return int(len(text) / 3.6) + 1


def norm_ws(s):
    return " ".join(s.split())


class BM25:
    def __init__(self, docs, k1=1.4, b=0.7):
        self.docs = [toks(d) for d in docs]
        self.n = len(docs)
        self.avg = sum(len(d) for d in self.docs) / max(1, self.n)
        self.df = {}
        for d in self.docs:
            for w in set(d):
                self.df[w] = self.df.get(w, 0) + 1
        self.k1, self.b = k1, b
        self.tf = [{} for _ in self.docs]
        for i, d in enumerate(self.docs):
            for w in d:
                self.tf[i][w] = self.tf[i].get(w, 0) + 1

    def scores(self, query):
        q = set(toks(query))
        out = []
        for i, tf in enumerate(self.tf):
            s, L = 0.0, len(self.docs[i])
            for w in q:
                f = tf.get(w)
                if not f:
                    continue
                idf = math.log(1 + (self.n - self.df[w] + 0.5) / (self.df[w] + 0.5))
                s += idf * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * L / self.avg))
            out.append(s)
        return out


class Mosaic:
    def __init__(self, tiles_path=None, api_path=None, primer_dir=None):
        tiles_path = tiles_path or os.path.join(ROOT, "mosaic", "tiles.jsonl")
        api_path = api_path or os.path.join(ROOT, "packs", "std", "api.tsv")
        self.primer_dir = primer_dir or os.path.join(ROOT, "primers")
        self.tiles = [json.loads(l) for l in open(tiles_path)]
        self.by_id = {t["id"]: t for t in self.tiles}
        self.exact_idx = {}
        for t in self.tiles:
            self.exact_idx.setdefault((norm_ws(t["gold"]), t["target"]), t)
        self.tile_bm = BM25([f"{t['name']} {t['gold']}" for t in self.tiles])
        self.api = []
        if os.path.exists(api_path):
            for line in open(api_path, encoding="utf-8", errors="replace"):
                p = line.rstrip("\n").split("\t")
                if len(p) >= 5:
                    self.api.append({"name": p[0], "kind": int(p[1]) if p[1].isdigit() else 0, "sig": p[2],
                                     "file": p[3], "doc": p[5] if len(p) > 5 else ""})
        self.api_by_name = {}
        for a in self.api:
            self.api_by_name.setdefault(a["name"], a)
        self.api_bm = BM25([f"{a['name']} {a['file']} {a['doc']}" for a in self.api])

    # ---- API surface -------------------------------------------------------------------------
    def search(self, q, k=5, exclude_file=None, target=None):
        sc = self.tile_bm.scores(q)
        idx = sorted(range(len(sc)), key=lambda i: -sc[i])
        out = []
        for i in idx:
            if sc[i] <= 0 or len(out) >= k:
                break
            t = self.tiles[i]
            if exclude_file and t["provenance"]["file"].endswith(exclude_file):
                continue
            if target and t["target"] != target and len(out) < k:
                pass
            out.append((sc[i], t))
        return out

    def exact(self, gold_text, target):
        return self.exact_idx.get((norm_ws(gold_text), target))

    def api_for(self, q, k, exclude=()):
        sc = self.api_bm.scores(q)
        idx = sorted(range(len(sc)), key=lambda i: -sc[i])
        return [self.api[i] for i in idx[:k] if sc[i] > 0 and self.api[i]["name"] not in exclude]

    def stats(self):
        from collections import Counter
        return {"tiles": len(self.tiles), "targets": dict(Counter(t["target"] for t in self.tiles)),
                "gold_words": sum(t["gold_words"] for t in self.tiles),
                "helium_words": sum(t["helium_words"] for t in self.tiles),
                "files": len({t["provenance"]["file"] for t in self.tiles}), "api_symbols": len(self.api)}

    @staticmethod
    def card(t, score=None):
        d = {"id": t["id"], "name": t["name"], "summary": t["summary"], "target": t["target"],
             "use": " ".join(t["imports"]) or f"defined in {t['provenance']['file']}"}
        if score is not None:
            d["score"] = round(score, 3)
        return d

    # ---- Lean prompt ---------------------------------------------------------------------------
    def primer_sections(self, lang):
        """Split the primer for `lang` into (title, text) sections. The core is always sent."""
        src = open(os.path.join(self.primer_dir, f"{'he' if lang == 'he' else 'amni'}.md")).read()
        parts = re.split(r"(?m)^(## .*)$", src)
        head = parts[0]
        secs = [(parts[i].strip(), parts[i + 1]) for i in range(1, len(parts), 2)]
        return head, secs

    def core_card(self, lang):
        """Always-on reference: the primer's intro and Core section, trimmed of the Goose history."""
        head, secs = self.primer_sections(lang)
        core = dict(secs).get("## Core", "")
        head = re.sub(r"(?s)Coming from Goose.*?three ways:\n", "", head)
        head = re.sub(r"(?m)^Run: .*\n", "", head)
        head = re.sub(r"(?m)^The rest of this page is.*\n", "", head)
        return head.strip() + "\n\n## Core" + core.rstrip() + "\n"

    def pick_sections(self, query, lang, n):
        head, secs = self.primer_sections(lang)
        cand = [(t, s) for t, s in secs if t not in ("## Core", "## Web")]
        bm = BM25([t + " " + s for t, s in cand])
        sc = bm.scores(query)
        order = sorted(range(len(cand)), key=lambda i: -sc[i])
        return [cand[i] for i in order[:n] if sc[i] > 0]

    def prompt(self, gold_src, gold_path="", budget="small", exclude_file=None):
        """Build the same Task format Gold uses, with mosaic examples in place of the full primer."""
        B = BUDGETS[budget]
        head, blocks, expect = parse_gold(gold_src)
        lang = head.get("lang") or ("amni" if head.get("into", "").endswith(".amni") else ("he" if head.get("into") else "amni"))
        eng = [b for b in blocks if b["kind"] == 0]
        text = "\n".join(b["src"] for b in eng)
        ex = self.search(text, k=B["examples"] * 3, exclude_file=exclude_file)
        # Prefer examples in the target syntax, then the rest; one per source file for variety.
        chosen, files = [], set()
        for s, t in sorted(ex, key=lambda st: (st[1]["target"] != lang, -st[0])):
            f = t["provenance"]["file"]
            if f in files or len(t["body"]) > B["example_chars"]:
                continue
            chosen.append(t); files.add(f)
            if len(chosen) >= B["examples"]:
                break
        used = set()
        for t in chosen:
            used.update(t["calls"])
        api = [self.api_by_name[c] for c in sorted(used) if c in self.api_by_name]
        api += self.api_for(text, B["api"], exclude={a["name"] for a in api})
        api = api[:B["api"] + 8]
        mods = {}
        for a in api:
            mods.setdefault(a["file"], []).append(a)
        query = text + "\n" + "\n".join(t["body"] for t in chosen)
        p = ["# Language reference (core)\n", self.core_card(lang)]
        for title, body in self.pick_sections(query, lang, B["sections"]):
            p.append(f"\n{title}{body.rstrip()}\n")
        if chosen:
            p.append("\n# Solved Gold blocks from the mosaic (each was checked by hc; match this style)\n")
            for t in chosen:
                p.append(f"## {t['id']}\nGold: {norm_ws(t['gold'])}\nHelium:\n{t['body']}\n")
        if api:
            p.append("\n# Existing API you can call (import the module shown; call these instead of rewriting them)\n")
            for f, xs in mods.items():
                mod = os.path.splitext(f)[0].replace("/", ".")
                p.append(f"## std: {f} (import {mod};)\n" + "\n".join(a["sig"] + (f"  // {a['doc'][:160]}" if a["doc"] else "") for a in xs) + "\n")
        p.append(gold_task(head, blocks, expect, lang))
        s = "".join(p)
        return {"system": SYSMSG, "prompt": s, "tokens": est_tokens(SYSMSG + s), "lang": lang,
                "examples": [t["id"] for t in chosen], "api": [a["name"] for a in api]}


def lang_name(l):
    return {"amni": "Helium (.amni)", "py": "Helium typed-Python dialect (.he file)"}.get(l, "Helium (.he layout syntax)")


def gold_task(head, blocks, expect, lang):
    """The Gold program and Task sections, in the exact format gold.amni sends (so replies parse the same)."""
    out = ["\n# Gold program\n", f"Target: {lang_name(lang)} file "]
    if head.get("into"):
        out.append(f"{head['into']} inside the product. It is a module: no main unless the Gold asks for one.\n")
    else:
        out.append("that is a standalone program; " + ("it needs exactly one fn main().\n" if lang == "amni" else "it needs exactly one main().\n"))
    if head.get("namespace"):
        out.append(f"Gold already starts the file with `namespace {head['namespace']}`; do not write it. Other files call these as {head['namespace']}::name.\n")
    if expect:
        out.append("Running it must print exactly:\n" + "\n".join(expect) + "\n")
    ids = []
    for i, b in enumerate(blocks):
        if b["kind"] == 0:
            out.append(f"[{i}] {b['src'].strip()}\n"); ids.append(i)
        else:
            out.append(f"[{i}] (literal Helium, kept as is)\n{b['src']}\n")
    out.append("\n# Task\nWrite Helium for Gold blocks " + ", ".join(map(str, ids)) + ".\n")
    out.append("\nReply with only these blocks, each starting with its marker line, in this exact format:\n")
    for i in ids:
        out.append(f"@@@ {i}\n<{lang_name(lang)} code for block {i}>\n")
    out.append("Each block's code is placed in file order between the others, so later blocks may use names from earlier ones. Put any import lines your code needs at the top of that block.\n")
    return "".join(out)


# ---- HTTP ---------------------------------------------------------------------------------------
def route(m, method, path, query, body):
    """Mountable handler: returns (status, json). Mosaic's server can call this for /api/gold/*."""
    q = {k: v[0] for k, v in parse_qs(query).items()}
    if path == "/api/gold/stats":
        return 200, m.stats()
    if path == "/api/gold/search":
        k = int(q.get("k", 5))
        return 200, {"tiles": [m.card(t, s) for s, t in m.search(q.get("q", ""), k=k)]}
    if path.startswith("/api/gold/tile/"):
        t = m.by_id.get(path.rsplit("/", 1)[1])
        return (200, t) if t else (404, {"error": "no such tile"})
    if path == "/api/gold/exact":
        t = m.exact(q.get("text", ""), q.get("target", "amni"))
        return 200, {"hit": t}
    if path == "/api/gold/prompt" and method == "POST":
        d = json.loads(body or "{}")
        r = m.prompt(d.get("gold", ""), budget=d.get("budget", "small"))
        return 200, r
    return 404, {"error": "unknown route"}


def serve(m, port):
    class H(BaseHTTPRequestHandler):
        def _go(self, method):
            u = urlparse(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n).decode() if n else ""
            st, obj = route(m, method, u.path, u.query, body)
            data = json.dumps(obj).encode()
            self.send_response(st)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

        def log_message(self, *a):
            pass
    print(f"gold mosaic on http://127.0.0.1:{port}/api/gold/stats", file=sys.stderr)
    HTTPServer(("127.0.0.1", port), H).serve_forever()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["search", "get", "prompt", "stats", "serve"])
    ap.add_argument("arg", nargs="?")
    ap.add_argument("-k", type=int, default=5)
    ap.add_argument("--budget", default="small")
    ap.add_argument("--port", type=int, default=8766)
    a = ap.parse_args()
    m = Mosaic()
    if a.cmd == "stats":
        print(json.dumps(m.stats(), indent=1))
    elif a.cmd == "search":
        for s, t in m.search(a.arg, k=a.k):
            print(f"{s:6.2f}  {t['id']:48s} {t['summary'][:90]}")
    elif a.cmd == "get":
        print(json.dumps(m.by_id[a.arg], indent=1))
    elif a.cmd == "prompt":
        src = open(a.arg).read()
        r = m.prompt(src, gold_path=a.arg, budget=a.budget, exclude_file=os.path.relpath(os.path.abspath(a.arg), os.path.dirname(ROOT)))
        print(r["prompt"])
        print(f"\n-- ~{r['tokens']} tokens, examples {r['examples']}", file=sys.stderr)
    elif a.cmd == "serve":
        serve(m, a.port)


if __name__ == "__main__":
    main()
