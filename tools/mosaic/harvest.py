#!/usr/bin/env python3
"""Harvest the Gold mosaic: every Gold block that already built, paired with the Helium its lock holds.

A tile is one Gold block (plain English) and the checked Helium that Gold wrote for it. The lock
(`f.gold.lock`) stores one `=== <hash>` entry per English block, in file order, for the last good
build, so blocks and lock entries pair up by position. Files whose counts disagree are skipped.

    python3 -I tools/mosaic/harvest.py <root> [<root> ...] -o mosaic/tiles.jsonl
"""
import argparse, hashlib, json, os, re, sys

IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*")


def parse_gold(src):
    """Port of gold.amni parse_gold: header, English blocks (kind 0), literal/table fences (kind 1), expect."""
    head = {"use": [], "into": "", "lang": "", "namespace": "", "dialect": []}
    blocks, expect = [], []
    cur, fence, exp, is_head = [], False, False, True

    def add(kind, lines):
        text = "\n".join(lines).strip("\n")
        if kind != 1 and not text.strip():
            return
        blocks.append({"kind": kind, "src": text})

    for raw in src.split("\n"):
        line = raw.rstrip()
        t = line.strip()
        if fence:
            if t == "```":
                add(1, cur); cur = []; fence = False
            else:
                cur.append(line)
            continue
        if exp:
            if not t:
                exp = False
            else:
                expect.append(line)
            continue
        if t.startswith("```"):
            add(0, cur); cur = []; fence = True; is_head = False
            continue
        if t.startswith("#"):
            continue
        if is_head:
            if not t:
                continue
            w = t.split()
            k = w[0]
            if k == "use":
                head["use"] += " ".join(w[1:]).replace(",", " ").split(); continue
            if k in ("into", "lang", "namespace") and len(w) == 2:
                head[k] = w[1]; continue
            if k == "dialect":
                head["dialect"] += w[1:]; continue
            is_head = False
        if t.startswith("expect:"):
            add(0, cur); cur = []; exp = True
            r = t[7:].strip()
            if r:
                expect.append(r)
            continue
        if not t:
            add(0, cur); cur = []; continue
        cur.append(t)
    add(1 if fence else 0, cur)
    return head, blocks, expect


def parse_lock(text):
    out, key, buf = [], None, []
    for line in text.split("\n"):
        if line.startswith("=== "):
            if key is not None:
                out.append((key, "\n".join(buf).rstrip()))
            key, buf = line[4:].strip(), []
        else:
            buf.append(line)
    if key is not None:
        out.append((key, "\n".join(buf).rstrip()))
    return out


def defined_names(he):
    """Top-level names a Helium block defines (fn headers, structs, vars), for the tile's `use` line."""
    names = []
    for line in he.split("\n"):
        if not line or line[0] in " \t}":
            continue
        s = line.strip()
        for pre in ("fn ", "struct ", "enum ", "var ", "let ", "const ", "class "):
            if s.startswith(pre):
                s = s[len(pre):]
                break
        m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*[\(<{ =:]", s)
        if m and m.group(1) not in ("import", "use", "namespace", "if", "for", "while", "return"):
            names.append(m.group(1))
    return sorted(set(names))


def calls(he):
    """Qualified calls (mod::fn) the Helium makes: the API surface a tile depends on."""
    return sorted({m for m in IDENT.findall(he) if "::" in m})


def imports(he):
    out = []
    for line in he.split("\n"):
        s = line.strip()
        if s.startswith("import ") or (s.startswith("use ") and not s.startswith("use(")):
            out.append(s.rstrip(";"))
    return sorted(set(out))


def summary(src):
    s = " ".join(src.split())
    cut = re.split(r"(?<=[.!?])\s", s, maxsplit=1)[0]
    return (cut if len(cut) <= 300 else cut[:297] + "...")


def slug(path, i, src):
    base = re.sub(r"[^a-z0-9]+", "-", os.path.splitext(os.path.basename(path))[0].lower()).strip("-")
    m = re.search(r"`([A-Za-z_][A-Za-z0-9_]*)", src)
    name = re.sub(r"[^a-z0-9]+", "-", (m.group(1) if m else f"b{i}").lower()).strip("-")
    h = hashlib.sha1(src.encode()).hexdigest()[:6]
    return f"{base}.{name}-{h}"[:80]


def harvest(roots):
    tiles, skipped, files = [], [], 0
    for root in roots:
        for d, dirs, fs in os.walk(root):
            dirs[:] = [x for x in dirs if x not in (".git", "build", "node_modules")]
            for f in fs:
                if not f.endswith(".gold"):
                    continue
                p = os.path.join(d, f)
                lp = p + ".lock"
                if not os.path.exists(lp):
                    continue
                src = open(p, encoding="utf-8", errors="replace").read()
                head, blocks, expect = parse_gold(src)
                eng = [b for b in blocks if b["kind"] == 0]
                lock = parse_lock(open(lp, encoding="utf-8", errors="replace").read())
                files += 1
                if len(lock) != len(eng):
                    skipped.append({"file": os.path.relpath(p, root), "gold_blocks": len(eng), "lock_entries": len(lock)})
                    continue
                lang = head["lang"] or ("amni" if head["into"].endswith(".amni") else ("he" if head["into"] else "amni"))
                rel = os.path.relpath(p, os.path.dirname(os.path.abspath(root)))
                for i, (b, (key, he)) in enumerate(zip(eng, lock)):
                    if not he.strip():
                        continue
                    tiles.append({
                        "id": slug(p, i, b["src"]),
                        "kind": "gold",
                        "lang": "gold",
                        "target": lang,
                        "name": (defined_names(he) or [f"block{i}"])[0],
                        "summary": summary(b["src"]),
                        "gold": b["src"],
                        "body": he,
                        "defines": defined_names(he),
                        "calls": calls(he),
                        "imports": imports(he),
                        "header": {k: v for k, v in head.items() if v},
                        "expect": "\n".join(expect) if (expect and i == len(eng) - 1) else "",
                        "provenance": {"file": rel, "block": i, "lock_key": key},
                        "checks": {"locked": True, "tool": "gold build (hc check)"},
                        "gold_words": len(b["src"].split()),
                        "helium_words": len(he.split()),
                    })
    return tiles, skipped, files


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("roots", nargs="+")
    ap.add_argument("-o", "--out", default="mosaic/tiles.jsonl")
    a = ap.parse_args()
    tiles, skipped, files = harvest(a.roots)
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    seen = set()
    with open(a.out, "w") as fh:
        for t in tiles:
            if t["id"] in seen:
                t["id"] += "-" + hashlib.sha1(t["body"].encode()).hexdigest()[:4]
            seen.add(t["id"])
            fh.write(json.dumps(t, ensure_ascii=False) + "\n")
    print(f"harvest: {files} locked Gold files, {len(tiles)} tiles, {len(skipped)} files skipped (block/lock count mismatch)", file=sys.stderr)
    for s in skipped[:20]:
        print(f"  skipped {s['file']}: {s['gold_blocks']} blocks vs {s['lock_entries']} lock entries", file=sys.stderr)


if __name__ == "__main__":
    main()
