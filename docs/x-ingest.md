# X (Twitter) ingest

X's API is paid/restricted and most public nitter instances are dead, so the
reliable path is **manual import**. Drop hand-exported tweets into:

```
data/manual/<kol_id>/        e.g. data/manual/x_blogger/
```

Any mix of these file types is read (sorted by filename):

### `.jsonl` — one tweet object per line (recommended)
```json
{"id": "111", "text": "看多比特币", "created_at": "2026-05-01"}
{"url": "https://x.com/xguy/status/222", "full_text": "减仓黄金"}
```

### `.json` — a list, or `{"tweets": [...]}` / `{"data": [...]}`
```json
{"tweets": [{"id": 333, "text": "现金为王", "timestamp": 1740000000}]}
```

### `.txt` — plain text, tweets separated by blank lines
```
第一条推文

第二条推文
```

**Field flexibility** (first match wins):
- text: `text` / `full_text` / `content` / `tweet`
- url:  `url` / `link` / `permalink` — else built from `id`/`id_str` + handle
- date: `date` / `created_at` / `timestamp` (epoch) / `time` — else unknown

`.txt` tweets get a synthetic `manual://...` url and no date (still distillable;
they just won't carry a real source link / effective date).

### Optional: nitter (best-effort)
If you have a working nitter instance, set `DKOL_X_NITTER_BASE=https://your.nitter`
and it'll try `<base>/<handle>/rss` first, then fall back to the manual folder.
Expect this to be flaky — manual import is the dependable route.

### Run
```bash
python -m distillation_kol.cli ingest --kol x_blogger
python -m distillation_kol.cli distill --kol x_blogger
```
