# Gold mosaic

Verified Gold → Helium tiles behind a small API, and a lean prompt for small models
(Haiku, Grok mini, local models such as Hydrogen or Adam).

## What it holds

`mosaic/tiles.jsonl`: 1,327 tiles harvested from every locked Gold file in gold and helium
(162 files). Each tile is one English Gold block paired with the Helium that `gold build`
checked and locked. Fields follow Mosaic's tile record v1 where they overlap:
`id, kind, lang, target, name, summary, gold, body, defines, calls, imports, provenance, checks`.

Rebuild after new locks land:

    python3 -I tools/mosaic/harvest.py . ../helium -o mosaic/tiles.jsonl

## API

    python3 -I tools/mosaic/mosaic.py stats
    python3 -I tools/mosaic/mosaic.py search "format a real to fixed decimals"
    python3 -I tools/mosaic/mosaic.py get <tile id>
    python3 -I tools/mosaic/mosaic.py prompt some.gold [--budget small|medium]
    python3 -I tools/mosaic/mosaic.py serve --port 8766

HTTP routes (`route()` is mountable in Mosaic's server under `/api/gold`):

    GET  /api/gold/stats
    GET  /api/gold/search?q=<words>&k=5
    GET  /api/gold/tile/<id>
    GET  /api/gold/exact?text=<gold block>&target=amni|he     # reuse with zero model calls
    POST /api/gold/prompt {"gold": "...", "budget": "small"}

## Why the prompt is smaller

Gold today sends, on every call: the whole primer (amni 15.6k chars, he 45.8k chars), 70 API
signatures (about 30k chars), and three random code samples. The mosaic prompt sends:

- the primer's intro and Core section, plus the 2 other sections that match the blocks
- 4 solved Gold blocks from the mosaic that match the task (from other files), as worked examples
- the exact signatures those examples call, plus the 24 best matching API entries
- the same Gold program, Task and `@@@ i` reply format, so replies parse exactly as before

On the eight heavyweight programs the first call drops from about 13.6k to 4.9k tokens (64% less).

## Quality test

    python3 -I tools/mosaic/eval.py --model replay                       # harness self-test, no calls
    python3 -I tools/mosaic/eval.py --model claude:haiku                 # ~16 calls
    python3 -I tools/mosaic/eval.py --model openai:http://127.0.0.1:18790/v1:hydrogen
    XAI_API_KEY=... python3 -I tools/mosaic/eval.py --model openai:https://api.x.ai/v1:grok-3-mini

Each heavyweight program is translated once per prompt style (`base` = the exact prompt gold sends,
captured by running gold_bin against a stand-in `claude` that spends nothing; `mosaic` = the lean
prompt, with the program's own file left out of retrieval). The result is built with `hc` and run on a
small input, and its output must match the locked program's. Scores are first try, no repair rounds.
Results go to `mosaic/eval-results.json`. `--max-calls` (default 40) caps spending.

Set `HC` to the hc binary and `HELIUM_DIR` if helium isn't next to gold.
