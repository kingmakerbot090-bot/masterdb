"""Merge all enrich/batch_*_out.json (+ pilot_out) into the combined sheet.
Adds venue, actual_runs, out, lay_computed, result_check; also upgrades date to the
scorecard date when an enrichment provides a better one. Idempotent — re-run anytime."""
import glob
import json
import pandas as pd

df = pd.read_csv('playertoday_combined.csv')
for c in ['venue', 'actual_runs', 'out', 'lay_computed', 'result_check']:
    if c not in df.columns:
        df[c] = pd.Series([pd.NA] * len(df), dtype=object)
    else:
        df[c] = df[c].astype(object)

ven, look, mdate = {}, {}, {}
files = sorted(glob.glob('enrich/*_out.json'))
for f in files:
    try:
        data = json.load(open(f, encoding='utf-8'))
    except Exception:
        continue
    for m in data:
        mm = m.get('match')
        if not mm:
            continue
        if m.get('venue'):
            ven[mm] = m['venue']
        if m.get('date') and str(m['date'])[:4] in ('2025', '2026'):
            mdate[mm] = str(m['date'])[:10]
        for p in m.get('players', []):
            look[(mm, str(p.get('player')).strip())] = (p.get('actual_runs'), p.get('out'))

n_players = n_venue = 0
for i, r in df.iterrows():
    m = r['match']
    if m in ven:
        df.at[i, 'venue'] = ven[m]; n_venue += 1
    if m in mdate and r.get('date_source') != 'scorecard':
        df.at[i, 'date'] = mdate[m]; df.at[i, 'date_source'] = 'scorecard'
    key = (m, str(r['player']).strip())
    if key in look and r['market'] == 'player runs':
        a, o = look[key]
        if a is not None:
            df.at[i, 'actual_runs'] = a
            df.at[i, 'out'] = o
            if pd.notna(r['line']):
                comp = 'won' if a < float(r['line']) else 'lost'
                df.at[i, 'lay_computed'] = comp
                df.at[i, 'result_check'] = 'match' if comp == str(r['result']) else 'DIFF'
            n_players += 1

df.to_csv('playertoday_combined.csv', index=False)
df.to_excel('playertoday_combined.xlsx', index=False)

enriched_matches = len(ven)
chk = df[df['result_check'].isin(['match', 'DIFF'])]
agree = (chk['result_check'] == 'match').sum()
tot = len(chk)
print(f'merged {len(files)} out-files: {enriched_matches} matches w/ venue, {n_players} player scores')
if tot:
    print(f'validation vs your colours: {agree}/{tot} match ({agree/tot*100:.0f}%)')
print('sheet dates:', df['date'].dropna().min(), '->', df['date'].dropna().max())
