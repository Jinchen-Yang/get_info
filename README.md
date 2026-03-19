# get_info

Dump BUPT portal pages (list + details) to local HTML for later DOM analysis.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
cp .env.example .env
```

If `python -m playwright install chromium` fails, you can use your locally installed Chrome instead:

```bash
echo "BROWSER_CHANNEL=chrome" >> .env
```

Edit `.env` and fill `BUPT_USERNAME` / `BUPT_PASSWORD`.

## Run

```bash
source .venv/bin/activate
python dump_portal.py
```

Outputs:
- `dump/entry.html`: the entry page after login
- `dump/list.html`: 校内通知列表页（wbtreeid=1154）
- `dump/details/*.html`: detail pages (first `MAX_ITEMS`)
- `dump/meta.json`: extracted links and basic metadata
 - `dump/debug/*.png`: screenshots for each detail page

If a captcha/slider appears, the browser will stay open. Solve it manually, then return to terminal and press Enter.

## Parse demo

```bash
source .venv/bin/activate
python portal_parser.py
```

## Tooled pipeline (DB + LLM + Feishu)

1) Run dumper to update `dump/` (manual login/captcha if prompted):

```bash
source .venv/bin/activate
python dump_portal.py
```

2) Import into SQLite and view status:

```bash
source .venv/bin/activate
python -c "import tools; print(tools.refresh_portal_tool())"
python -c "import tools; print(tools.get_status_tool())"
```

3) Run LLM + push (demo for first pending notice):

```bash
source .venv/bin/activate
python - <<'PY'
import tools
r = tools.get_new_notices_tool(limit=1)
item = (r.get('data', {}).get('items') or [None])[0]
print('pending:', item)
if item:
    nid = item['notice_id']
    print(tools.classify_and_summarize_tool(notice_id=nid))
    print(tools.push_to_feishu_tool(notice_id=nid))
PY
```

If you don't have Feishu yet, leave `FEISHU_WEBHOOK_URL` empty.
The push step will run in **dry-run mode** and print the would-be card payload to terminal.

## Agent runner CLI

```bash
source .venv/bin/activate

# one-click (optional: add --dump to open browser and re-dump first)
python agent_runner.py run --limit 10

python agent_runner.py status
python agent_runner.py refresh
python agent_runner.py llm --limit 10
python agent_runner.py push --limit 10
```
