# IPL Odds Comparison Dashboard

Compare Match Odds across **SATFair**, **ALLExchange**, and **TomExch** side-by-side with automatic arbitrage detection.

---

## Quick-Start (first time)

```
pip install -r requirements.txt
playwright install chromium
```

---

## Step 1 — Save login sessions (once per site)

The scrapers authenticate by replaying saved browser cookies.

```
python save_session.py satfair
python save_session.py allexchange
python save_session.py tomexch
```

Each command opens a real (headed) browser.  Log in manually, then press **Enter** here — cookies are saved to `sessions/<site>.json`.

> **Never commit `sessions/*.json`** — they contain your login state.

---

## Step 2 — Configure today's match

Edit **`config.py`**:

1. Set `"name"` to the match label (e.g. `"MI vs CSK"`).
2. Paste each site's direct **Match Odds market URL** (the page that shows the runners with back/lay prices).
3. Verify the CSS selectors (see below).

---

## Step 3 — Find the right CSS selectors

After pasting the URLs, open each page in a headed browser and inspect the DOM.

**Quick dump script** — saves the page HTML for offline inspection:

```python
# dump_page.py  (run once, then open page_dump.html in a browser)
import asyncio
from playwright.async_api import async_playwright

async def dump():
    async with async_playwright() as p:
        b = await p.chromium.launch(headless=False)
        ctx = await b.new_context(storage_state="sessions/satfair.json")
        page = await ctx.new_page()
        await page.goto("PASTE_YOUR_SATFAIR_URL_HERE")
        input("Inspect the page live, or press Enter to dump HTML…")
        open("page_dump.html", "w", encoding="utf-8").write(await page.content())
        await b.close()

asyncio.run(dump())
```

Then look for:

| SELECTORS key  | What to find in the HTML                                                    |
|----------------|-----------------------------------------------------------------------------|
| `runner_row`   | The container `<tr>` or `<div>` for each team (expect exactly 2 per match) |
| `runner_name`  | Element **inside** `runner_row` that holds the team name text               |
| `best_back`    | Innermost back-price cell inside `runner_row` (the **highest** back price)  |
| `best_lay`     | Innermost lay-price cell inside `runner_row` (the **lowest** lay price)     |

Update `SELECTORS` in `config.py` with the actual class names you find.

---

## Step 4 — Launch the dashboard

```
streamlit run dashboard.py
```

Open [http://localhost:8501](http://localhost:8501) and press **🔄 Refresh** to scrape live odds.

---

## Manual scrape (no dashboard)

```
python scrape_all.py
```

Results are saved to `ipl_odds.db` and the dashboard reads from there.

---

## Tests

```
pytest
```

The test suite covers Pydantic models and SQLite helpers.  
Playwright scraping is not tested automatically (requires live sites and sessions).

---

## Project layout

```
dash/
├── config.py          ← Edit before each match day
├── models.py          ← Pydantic data models
├── db.py              ← SQLite helpers (init / save / get_latest)
├── scrapers/
│   ├── __init__.py    ← scrape_all() coroutine
│   ├── base.py        ← Playwright base class (session, stealth, selectors)
│   ├── satfair.py
│   ├── allexchange.py
│   └── tomexch.py
├── scrape_all.py      ← CLI entry-point
├── save_session.py    ← One-time login helper
├── dashboard.py       ← Streamlit app
├── pytest.ini
├── requirements.txt
├── .gitignore
└── sessions/          ← Login cookies (gitignored)
```

---

## Arbitrage logic

A guaranteed-profit opportunity is flagged when:

```
(1 / best_back_team_a) + (1 / best_back_team_b) < 1
```

This means the sum of implied probabilities across the best available back prices on both teams is less than 100%.  
The dashboard shows the profit percentage and highlights the two cells to bet.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `No session file` warning | Run `save_session.py` for that site |
| `Only N runner(s) found` | Wrong `runner_row` selector — inspect the page |
| Prices show `–` | Wrong `best_back`/`best_lay` selector |
| Login page appears instead of market | Session expired — re-run `save_session.py` |
| `networkidle` timeout | Some sites stay "busy" — try `wait_until="load"` in `base.py` |
