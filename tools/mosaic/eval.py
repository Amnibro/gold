#!/usr/bin/env python3
"""Measure Helium output quality from a model: Gold's default prompt vs the mosaic's lean prompt.

Each case is a whole Gold program with a known-good locked translation. For every case and prompt style
we ask the model once, put its blocks into a file, `hc build` it, run it on a small input, and compare
the output with the locked program's output. Nothing is repaired, so the score is first-try (pass@1).

    # self-test the harness with the locked code standing in for a perfect model (no model calls)
    python3 -I tools/mosaic/eval.py --model replay

    # Haiku through the Claude Code CLI (needs `claude` signed in)
    python3 -I tools/mosaic/eval.py --model claude:haiku

    # any OpenAI-compatible server: a local llama-server (Hydrogen, Adam), or xAI for Grok
    python3 -I tools/mosaic/eval.py --model openai:http://127.0.0.1:18790/v1:hydrogen
    XAI_API_KEY=... python3 -I tools/mosaic/eval.py --model openai:https://api.x.ai/v1:grok-3-mini

Options: --styles base,mosaic  --cases fib,ack  --budget small|medium  --out results.json
"base" is the exact prompt gold sends today, captured by running gold_bin against a stand-in `claude`
that records the prompt and spends nothing (so gold_bin must be built; see README).
"""
import argparse, json, os, re, shutil, subprocess, sys, tempfile, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
GOLD = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)
from harvest import parse_gold, parse_lock  # noqa: E402
from mosaic import Mosaic, SYSMSG, est_tokens  # noqa: E402

HELIUM = os.environ.get("HELIUM_DIR", os.path.join(os.path.dirname(GOLD), "helium"))
HC = os.environ.get("HC", os.path.join(HELIUM, "build", "hc"))
HW = os.path.join(HELIUM, "bench", "heavyweights", "helium")
# name -> small input; outputs are compared with the locked program run on the same input.
CASES = {"fib": "25", "ack": "6", "mandelbrot": "100", "fannkuch": "7", "spectral": "50",
         "nbody": "1000", "bintrees": "8", "strmap": "2000"}


def hc_env():
    e = dict(os.environ)
    e["HC_LIB"] = os.path.join(HELIUM, "hc", "lib")
    return e


def build_run(src_path, arg, work):
    exe = os.path.join(work, "a.out")
    b = subprocess.run([HC, "build", src_path, "-o", exe], cwd=work, env=hc_env(), capture_output=True, text=True, timeout=600)
    if b.returncode != 0 or not os.path.exists(exe):
        return False, (b.stdout + b.stderr)[-1500:]
    r = subprocess.run([exe, arg], cwd=work, capture_output=True, text=True, timeout=120)
    return True, r.stdout


# ---- model backends ------------------------------------------------------------------------------
def ask(model, system, prompt, case=None):
    """Returns (reply text, input tokens, output tokens, cost usd)."""
    if model == "replay":
        return replay_reply(case), est_tokens(system + prompt), 0, 0.0
    if model.startswith("claude:"):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write(prompt)
        cmd = ["claude", "-p", "--model", model[7:], "--setting-sources", "", "--strict-mcp-config", "--tools", "",
               "--no-session-persistence", "--output-format", "json", "--system-prompt", system]
        r = subprocess.run(cmd, stdin=open(f.name), capture_output=True, text=True, timeout=600)
        os.unlink(f.name)
        d = json.loads(r.stdout or "{}")
        if d.get("is_error"):
            raise RuntimeError(str(d.get("result"))[:300])
        u = d.get("usage", {})
        tin = u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
        return d.get("result", ""), tin, u.get("output_tokens", 0), d.get("total_cost_usd", 0.0)
    if model.startswith("openai:"):
        url, _, name = model[7:].rpartition(":")
        key = os.environ.get("XAI_API_KEY") if "x.ai" in url else os.environ.get("OPENAI_API_KEY", "")
        body = {"model": name, "temperature": 0.2, "messages": [{"role": "system", "content": system},
                                                                {"role": "user", "content": prompt}]}
        req = urllib.request.Request(url.rstrip("/") + "/chat/completions", json.dumps(body).encode(),
                                     {"Content-Type": "application/json", **({"Authorization": f"Bearer {key}"} if key else {})})
        d = json.loads(urllib.request.urlopen(req, timeout=900).read())
        u = d.get("usage", {})
        return d["choices"][0]["message"]["content"], u.get("prompt_tokens", 0), u.get("completion_tokens", 0), 0.0
    raise SystemExit(f"unknown model {model}")


def replay_reply(case):
    head, blocks, _ = parse_gold(open(os.path.join(HW, case + ".gold")).read())
    lock = parse_lock(open(os.path.join(HW, case + ".gold.lock")).read())
    eng = [i for i, b in enumerate(blocks) if b["kind"] == 0]
    return "".join(f"@@@ {i}\n{he}\n" for i, (_, he) in zip(eng, lock))


def parse_reply(text):
    text = re.sub(r"(?m)^```[a-z]*\s*$", "", text)
    out, cur = {}, None
    for line in text.split("\n"):
        m = re.match(r"^@@@\s*(\d+)\s*$", line.strip())
        if m:
            cur = int(m.group(1)); out[cur] = []
        elif cur is not None:
            out[cur].append(line)
    return {k: "\n".join(v).strip("\n") for k, v in out.items()}


def assemble(blocks, code):
    parts = []
    for i, b in enumerate(blocks):
        parts.append(b["src"] if b["kind"] == 1 else code.get(i, ""))
    # Gold hoists imports; do the same so a mid-file import never trips the checker.
    lines = "\n".join(parts).split("\n")
    imps = [l for l in lines if re.match(r"^\s*import\s+[\w.:]+\s*;\s*$", l)]
    rest = [l for l in lines if l not in imps]
    seen, imp = set(), []
    for l in imps:
        if l.strip() not in seen:
            seen.add(l.strip()); imp.append(l.strip())
    return "\n".join(imp + rest) + "\n"


# ---- prompts -----------------------------------------------------------------------------------
def base_prompt(case, gold_bin):
    """Run gold_bin against a stand-in `claude` that records the prompt and returns nothing."""
    work = tempfile.mkdtemp(prefix="goldbase-")
    fake = os.path.join(work, "bin"); os.makedirs(fake)
    cap = os.path.join(work, "cap"); os.makedirs(cap)
    with open(os.path.join(fake, "claude"), "w") as f:
        f.write(f"""#!/bin/bash
cat > '{cap}/prompt.txt'
for ((i=1;i<=$#;i++)); do if [ "${{!i}}" = "--system-prompt" ]; then j=$((i+1)); printf '%s' "${{!j}}" > '{cap}/sys.txt'; fi; done
echo '{{"result":"","is_error":false,"total_cost_usd":0,"usage":{{}}}}'
""")
    os.chmod(os.path.join(fake, "claude"), 0o755)
    shutil.copy(os.path.join(HW, case + ".gold"), work)
    env = hc_env(); env.update(PATH=fake + ":" + env["PATH"], GOLD_ROOT=GOLD, GOLD_TRIES="1", GOLD_MODEL="haiku")
    subprocess.run([gold_bin, "build", case + ".gold"], cwd=work, env=env, capture_output=True, timeout=600)
    p, s = open(os.path.join(cap, "prompt.txt")).read(), open(os.path.join(cap, "sys.txt")).read()
    shutil.rmtree(work, ignore_errors=True)
    return s, p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="replay")
    ap.add_argument("--styles", default="base,mosaic")
    ap.add_argument("--cases", default=",".join(CASES))
    ap.add_argument("--budget", default="small")
    ap.add_argument("--gold-bin", default=os.path.join(GOLD, "gold_bin"))
    ap.add_argument("--max-calls", type=int, default=40, help="stop before spending more calls than this")
    ap.add_argument("--out", default=os.path.join(GOLD, "mosaic", "eval-results.json"))
    a = ap.parse_args()
    m = Mosaic()
    work = tempfile.mkdtemp(prefix="goldeval-")
    rows, calls = [], 0
    for case in a.cases.split(","):
        arg = CASES[case]
        ok, want = build_run(os.path.join(HW, case + ".amni"), arg, work)
        if not ok:
            print(f"{case}: reference did not build, skipped\n{want}"); continue
        src = open(os.path.join(HW, case + ".gold")).read()
        head, blocks, _ = parse_gold(src)
        for style in a.styles.split(","):
            if calls >= a.max_calls:
                print("call limit reached"); break
            if style == "base":
                system, prompt = base_prompt(case, a.gold_bin)
            else:
                r = m.prompt(src, budget=a.budget, exclude_file=f"heavyweights/helium/{case}.gold")
                system, prompt = r["system"], r["prompt"]
            t0 = time.time()
            try:
                reply, tin, tout, cost = ask(a.model, system, prompt, case)
            except Exception as e:  # a failed call counts as a failed case
                reply, tin, tout, cost = "", 0, 0, 0.0
                print(f"  {case}/{style}: model call failed: {e}")
            calls += a.model != "replay"
            code = parse_reply(reply)
            path = os.path.join(work, f"{case}_{style}.amni")
            open(path, "w").write(assemble(blocks, code))
            built, got = build_run(path, arg, work)
            passed = built and got.strip() == want.strip()
            rows.append({"case": case, "style": style, "built": built, "passed": passed,
                         "prompt_tokens_est": est_tokens(system + prompt), "input_tokens": tin, "output_tokens": tout,
                         "cost_usd": cost, "seconds": round(time.time() - t0, 1),
                         "error": "" if built else got[-400:]})
            print(f"{case:11s} {style:7s} {'PASS' if passed else ('built, wrong output' if built else 'did not build'):20s} "
                  f"prompt~{est_tokens(system + prompt):6d} tok")
    for style in a.styles.split(","):
        rs = [r for r in rows if r["style"] == style]
        if rs:
            print(f"{style:7s} pass@1 {sum(r['passed'] for r in rs)}/{len(rs)}  builds {sum(r['built'] for r in rs)}/{len(rs)}  "
                  f"avg prompt~{sum(r['prompt_tokens_est'] for r in rs) // len(rs)} tok  cost ${sum(r['cost_usd'] for r in rs):.3f}")
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    json.dump({"model": a.model, "budget": a.budget, "rows": rows}, open(a.out, "w"), indent=1)
    shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
