"""Merge wave-1 scorecard-verified dates into the combined log."""
import json
import pandas as pd

# match -> (verified_date, confidence). None date = tournament/tour had no fixture
# in the window (stale odds-board entry) or unresolved.
V = {
 'Afghanistan U19 v South Africa U19': ('2026-01-16', 'high'),
 'Australia U19 v Ireland U19': ('2026-01-16', 'high'),
 'Australia v England 2nd': (None, 'low'),
 'India U19 v USA U19': ('2026-01-15', 'high'),
 'Up Warriorz W v Gujarat Giants W': ('2026-01-22', 'medium'),
 'MI Emirates v Dubai Capitals': ('2025-12-17', 'medium'),
 'MI Emirates v Sharjah Warriors': ('2025-12-14', 'medium'),
 'Northern Brave W v Otago Sparks W': ('2026-01-18', 'high'),
 'Northern Brave W v Wellington Blaze W': ('2026-01-11', 'high'),
 'Otago Sparks W v Auckland Hearts W': ('2026-01-12', 'high'),
 'Otago Sparks W v Canterbury Magicians W': ('2026-01-21', 'high'),
 'Otago Sparks W v Central Hinds W': ('2026-01-24', 'high'),
 'MI Cape Town v Paarl Royals': (None, 'low'),
 'Mumbai Indians W v Delhi Capitals W': ('2026-01-10', 'medium'),
 'Paarl Royals v Pretoria Capitals': ('2026-01-15', 'high'),
 'Chattogram Royals v Noakhali Express': ('2026-01-16', 'high'),
 'Dhaka Capitals v Rajshahi Warriors': ('2026-01-12', 'high'),
 'Durban Super Giants v Pretoria Capitals': ('2026-01-07', 'medium'),
 'Gulf Giants v Abu Dhabi Knight Riders': (None, 'low'),
 'Perth Scorchers v Adelaide Strikers': ('2026-01-04', 'medium'),
 'Perth Scorchers v Hobart Hurricanes': (None, 'low'),
 'Perth Scorchers v Melbourne Renegades': ('2026-01-15', 'high'),
 'Pretoria Capitals v Joburg Super Kings': ('2025-12-27', 'medium'),
 'Sunrisers Eastern Cape v Paarl Royals': ('2026-01-23', 'high'),
 'Sydney Sixers v Melbourne Stars': ('2026-01-08', 'medium'),
 'Sydney Thunder v Melbourne Renegades': ('2026-01-12', 'high'),
 'Sydney Thunder v Perth Scorchers': ('2025-12-30', 'medium'),
 'Brisbane Heat v Adelaide Strikers': ('2025-12-27', 'medium'),
 'MI Cape Town v Pretoria Capitals': ('2025-12-31', 'medium'),
 'Adelaide Strikers v Melbourne Stars': ('2026-01-13', 'high'),
 'Adelaide Strikers v Perth Scorchers': ('2026-01-11', 'high'),
 'Adelaide Strikers v Sydney Thunder': ('2026-01-06', 'high'),
 'Brisbane Heat v Sydney Thunder': ('2026-01-10', 'high'),
 'Hobart Hurricanes v Adelaide Strikers': ('2026-01-09', 'high'),
 'Hobart Hurricanes v Brisbane Heat': ('2026-01-14', 'high'),
 'Hobart Hurricanes v Melbourne Renegades': ('2025-12-29', 'medium'),
 'Hobart Hurricanes v Perth Scorchers': ('2026-01-01', 'medium'),
 'Auckland Aces v Otago Volts': ('2026-01-12', 'high'),
 'Auckland Hearts W v Otago Sparks W': ('2026-01-12', 'high'),
 'Canterbury Kings v Auckland Aces': ('2026-01-14', 'high'),
 'Central Hinds W v Auckland Hearts W': ('2026-01-16', 'high'),
 'Central Hinds W v Canterbury Magicians W': ('2026-01-03', 'medium'),
 'Central Hinds W v Wellington Blaze W': ('2026-01-07', 'medium'),
 'Central Stags v Canterbury Kings': ('2026-01-03', 'medium'),
 'Central Stags v Northern Brave': ('2026-01-13', 'high'),
 'Assam v Jammu And Kashmir': ('2025-12-26', 'high'),
 'Assam v Uttar Pradesh': ('2025-12-31', 'high'),
 'Baroda v Chandigarh': ('2026-01-08', 'high'),
 'Bengal v Chandigarh': ('2025-12-29', 'high'),
 'Bengal v Hyderabad': ('2026-01-06', 'high'),
 'Jharkhand v Rajasthan': ('2025-12-26', 'high'),
 'Punjab v Madhya Pradesh': ('2026-01-13', 'high'),
 'Saurashtra v Punjab': ('2026-01-16', 'high'),
 'Uttar Pradesh v Saurashtra': ('2026-01-12', 'high'),
 'Baroda v Vidarbha': ('2026-01-03', 'high'),
 'Delhi v Vidarbha': ('2026-01-13', 'high'),
 'Jharkhand v Tamil Nadu': ('2025-12-31', 'high'),
 'Karnataka v Vidarbha': ('2026-01-15', 'high'),
 'Rajshahi Warriors v Rangpur Riders': ('2026-01-11', 'high'),
 'Sylhet Titans v Dhaka Capital': ('2026-01-01', 'medium'),
 'Sylhet Titans v Dhaka Capitals': ('2026-01-08', 'medium'),
 'Sylhet Titans v Noakhali Express': ('2026-01-05', 'medium'),
 'Sylhet Titans v Rajshahi Warriors': ('2026-01-16', 'medium'),
 'Sylhet Titans v Rangpur Riders': ('2026-01-12', 'high'),
 'Northern Brave v Canterbury Kings': ('2026-01-25', 'medium'),
 'Canterbury Kings v Central Stags': ('2026-01-03', 'low'),
 'South Africa U19 v India U19': ('2026-01-05', 'low'),
 'Sylhet Titans v Chattogram Royals': ('2026-01-04', 'low'),
 'Wellington Blaze W v Auckland Hearts W': ('2026-01-02', 'low'),
 'Central Stags v Auckland Aces': ('2026-01-16', 'high'),
 'Pretoria Capitals v MI Cape Town': ('2026-01-12', 'high'),
 'Dhaka Capitals v Noakhali Express': ('2026-01-11', 'medium'),
 'Mumbai Indians W v Gujarat Giants W': ('2026-01-13', 'high'),
 'Melbourne Renegades v Melbourne Stars': ('2026-01-10', 'medium'),
 'Melbourne Renegades v Perth Scorchers': ('2026-01-15', 'high'),
 'Melbourne Renegades v Sydney Sixers': ('2026-01-01', 'medium'),
 'Melbourne Stars v Adelaide Strikers': ('2026-01-13', 'high'),
 'Melbourne Stars v Sydney Sixers': ('2026-01-08', 'medium'),
 'Melbourne Stars v Sydney Thunder': ('2025-12-28', 'medium'),
 'Karnataka v Madhya Pradesh': ('2026-01-22', 'high'),
 'Karnataka v Mumbai': ('2026-01-12', 'high'),
 'Karnataka v Tripura': ('2026-01-03', 'medium'),
 'Kerala v Madhya Pradesh': ('2025-12-29', 'medium'),
 'Kerala v Puducherry': ('2026-01-06', 'medium'),
 'Northern Brave v Otago Volts': ('2026-01-18', 'high'),
 'Northern Brave v Wellington Firebirds': ('2026-01-11', 'high'),
 'Otago Volts v Auckland Aces': ('2026-01-12', 'high'),
 'Otago Volts v Canterbury Kings': ('2026-01-21', 'medium'),
 'Otago Volts v Central Stags': ('2026-01-24', 'high'),
 'Wellington Blaze W v Central Hinds W': ('2026-01-07', 'high'),
 'Wellington Blaze W v Northern Brave W': ('2026-01-11', 'high'),
 'Wellington Firebirds v Auckland Aces': ('2025-12-29', 'medium'),
 'Wellington Firebirds v Central Stags': ('2026-01-07', 'high'),
 'Wellington Firebirds v Northern Brave': ('2026-01-11', 'high'),
 'Wellington Firebirds v Otago Volts': ('2026-01-09', 'high'),
 'Canterbury Magicians W v Central Hinds W': ('2026-01-03', 'high'),
 'India v New Zealand': ('2026-01-11', 'medium'),
 'India v South Africa': (None, 'low'),
 'Auckland Aces v Canterbury Kings': ('2026-01-14', 'high'),
 'Chattogram Royals v Rajshahi Warriors': ('2026-01-17', 'high'),
 'Australia v England': (None, 'low'),
 'Noakhali Express v Rangpur Riders': ('2026-01-18', 'high'),
 'Perth Scorchers v Sydney Sixers': ('2026-01-20', 'high'),
 'Rajshahi Warriors v Sylhet Titans': ('2026-01-16', 'medium'),
 'Central Stags v Wellington Firebirds': (None, 'low'),
 'Dhaka Capitals v Rangpur Riders': ('2026-01-17', 'high'),
 'Noakhali Express v Chattogram Royals': ('2025-12-26', 'medium'),
 'Noakhali Express v Rajshahi Warriors': ('2026-01-08', 'medium'),
 'Pakistan U19 v England U19': ('2026-01-16', 'high'),
 'New Zealand v West Indies': (None, 'low'),
 'Sri Lanka v Pakistan': ('2026-01-11', 'low'),
 'Chattogram Royals v Rangpur Riders': ('2026-01-06', 'low'),
 'Desert Vipers v MI Emirates': (None, 'low'),
 'UP Warriorz W v Delhi Capitals W': ('2026-01-14', 'high'),
 'Northern Brave W v Auckland Hearts W': ('2026-01-21', 'high'),
 'Otago Volts v Wellington Firebirds': ('2026-01-15', 'high'),
 'Sydney Sixers v Hobart Hurricanes': ('2026-01-23', 'high'),
 'Wellington Blaze W v Otago Sparks W': ('2026-01-15', 'high'),
 'Adelaide Strikers v Brisbane Heat': (None, 'low'),
}

json.dump([{'match': k, 'verified_date': v[0], 'confidence': v[1]} for k, v in V.items()],
          open('verify_results.json', 'w', encoding='utf-8'), indent=1)

df = pd.read_csv('playertoday_combined.csv')
df['date_source'] = 'ladder'
df['verify_conf'] = ''
norm = lambda s: str(s).strip().lower()
Vn = {norm(k): v for k, v in V.items()}
upd_rows = 0
upd_matches = set()
for i, r in df.iterrows():
    key = norm(r['match'])
    if key in Vn:
        vd, conf = Vn[key]
        df.at[i, 'verify_conf'] = conf
        if vd:
            df.at[i, 'date'] = vd
            df.at[i, 'date_source'] = 'scorecard'
            df.at[i, 'date_conf'] = 'verified'
            upd_rows += 1
            upd_matches.add(r['match'])

df.to_csv('playertoday_combined.csv', index=False)
df.to_excel('playertoday_combined.xlsx', index=False)
ok = sum(1 for v in V.values() if v[0])
print(f'verify_results.json: {len(V)} matches, {ok} dated, {len(V)-ok} unresolved(stale/null)')
print(f'combined sheet: updated {upd_rows} bet-rows across {len(upd_matches)} matches to scorecard dates')
print('new date range:', df['date'].dropna().min(), '->', df['date'].dropna().max())
