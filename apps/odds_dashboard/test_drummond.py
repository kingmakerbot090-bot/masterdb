"""Isolated test for _base() — extracts only constants + function."""
import re, sys, json
from typing import Optional
from pathlib import Path

src_lines = open('live_dashboard.py', encoding='utf-8').read().splitlines()

def find_line(pat):
    for i, l in enumerate(src_lines):
        if pat in l:
            return i
    return -1

# Extract: PLAYER_KW block, _MULTI_WORD_TEAMS, _NAME_SPORT_WORDS, alias funcs, _base function
L_pkw    = find_line('PLAYER_KW: dict[str, str] = {')
L_multi  = find_line('_MULTI_WORD_TEAMS = frozenset({')
L_sport  = find_line('_NAME_SPORT_WORDS = frozenset({')
L_alias  = find_line('_ALIASES_PATH  = Path(__file__)')
L_base   = find_line('def _base(name: str) -> str:')
L_thresh = find_line('def _threshold(base: str)')

# End of alias block = first line starting with '#' or 'class' or '@' after _save_alias
L_save_alias = find_line('def _save_alias(')
L_alias_end = L_save_alias + 1
while L_alias_end < len(src_lines):
    l = src_lines[L_alias_end].strip()
    if l.startswith('#') or l.startswith('@') or l.startswith('class ') or l.startswith('def '):
        break
    L_alias_end += 1

snippet_lines = (
    ['from typing import Optional', 'import re, json', 'from pathlib import Path',
     'from loguru import logger',
     '__file__ = ' + repr(str(Path('live_dashboard.py').resolve())),
     '_sr_roster: dict = {}',
     'def _register_sr_player(name): pass']
    + src_lines[L_pkw:L_multi]           # PLAYER_KW
    + src_lines[L_multi:L_sport]         # _MULTI_WORD_TEAMS
    + src_lines[L_sport:L_sport+6]       # _NAME_SPORT_WORDS (just the frozenset)
    + src_lines[L_alias:L_alias_end]     # _ALIASES_PATH + _get_aliases + _save_alias
    + src_lines[L_base:L_thresh]         # _base function
)
snippet = '\n'.join(snippet_lines)

glb = {}
try:
    exec(compile(snippet, 'extracted', 'exec'), glb)
except Exception as e:
    print('Snippet exec error:', e)
    sys.exit(1)

_base = glb.get('_base')
if not _base:
    print('_base not found in snippet'); sys.exit(1)

cases = [
    ('Daniel Bell-Drummond Ken', 'drummond'),
    ('Daniel Bell-Drummond',     'drummond'),
    ('Drummond',                 'drummond'),
    ('D Bell-Drummond',          'drummond'),
    ('Cooper Connolly',          'connolly'),      # build_data appends ' run' for single-word ≥5
    ('C Connolly',               'connolly'),
    ('45 Over AFG',              '45 over afg'),
    ('45 Over IND',              '45 over ind'),
    ('Steve Smith',              'smith'),
    ('New Zealand',              'new zealand'),
    ('India Total',              'india total'),
    # Wicket fall normalization — country/county suffixes strip so all sites merge
    ('1st Wkt AFG',              '1 wkt'),
    ('Fall of 1st Wkt',          '1 wkt'),
    ('2nd Wkt IND',              '2 wkt'),
    ('Fall Of 2nd Wkt',          '2 wkt'),
    ('3rd Wicket ENG',           '3 wkt'),
    ('1St 4 Wicket Runs Kent',   '4 wkt'),
    ('1st 4 Wicket Kent',        '4 wkt'),
    ('1st 5 Wicket Kent',        '5 wkt'),
    ('5Th Wicket Ken',           '5 wkt'),
    ('6Th Wicket Ken',           '6 wkt'),
    # Women's team token: "Ind W" (Peach/Tom, spaced) vs "Indw" (Sky, concatenated)
    # must collapse so the row spans all site columns instead of splitting.
    ('1 Wicket Ind W',                 '1 wkt'),
    ('1 Wicket Indw',                  '1 wkt'),
    ('2 Wicket Runs Ind W',            '2 wkt'),
    ('2 Wicket Indw',                  '2 wkt'),
    ('1 Wicket Caught Out Ind W',      '1 wkt caught out'),
    ('1 Wicket Caught Out Indw @ 1',   '1 wkt caught out'),
    ('1 Wicket Lost To Ind W Balls',   '1 wkt lost to balls'),
    ('1 Wicket Lost To Indw Balls',    '1 wkt lost to balls'),
    ('1 Wicket Pship Boundaries Ind W','1 wkt pship boundaries'),
    ('1 Wicket Pship Boundaries Indw', '1 wkt pship boundaries'),
    ('Fall of 1st Wkt',          '1 wkt'),
    ('Fall of 4th Wkt',          '4 wkt'),
    ('Rahmat Shah',              'rahmat run'),
    # Balls faced normalization
    ('H M.B Face By S Billings',  'billings ball'),
    ('H M.B Face By Z Crawley',   'crawley ball'),
    ('H M.B Face By D Bell-Drummond', 'drummond ball'),
    ('S Billings How Many Balls', 'billings ball'),
    ('How Many Balls S Billings', 'billings ball'),
    ('Billings How Many Balls',   'billings ball'),
    # HMB acronym in every spelling (spaced / period / concatenated) + SkyExch
    # team decoration "INDW" must all converge to the SAME "[surname] ball" key
    # as Peach's "How Many Balls" form — so the row spans columns, not Other.
    ('HMB Faced S Verma',             'verma ball'),
    ('H.M.B Faced S Verma',           'verma ball'),
    ('S Verma HMB',                   'verma ball'),
    ('Hmb Faced By S Verma',          'verma ball'),
    ('H M B Faced By S Verma INDW',   'verma ball'),
    ('HMB Faced By S Verma Ind W',    'verma ball'),
    ('How Many Balls S Verma',        'verma ball'),
    # Wyatt-Hodge name normalization
    ('Danielle Wyatt',            'hodge run'),
    ('Danni Wyatt-Hodge Eng (W)', 'hodge run'),
    ('Hodge',                     'hodge run'),
    ('Wyatt-Hodge',               'hodge run'),
    # Richa Ghosh normalization
    ('Richa',                     'ghosh run'),
    ('Richa Ghosh',               'ghosh run'),
    ('R Ghosh',                   'ghosh run'),
    ('Ghosh',                     'ghosh run'),
    ('16 Over Session Wor',      '16 over'),
    ('16 Over Session',          '16 over'),
    ('17 Over Session Only Wor', '17 over'),
    # Over-session / team-total: women's "Indw" (Sky) respelled to "Ind W" (Peach/
    # Tom) so the SAME team merges, while different teams stay distinct.
    ('3.3 Over Ind W',           '3.3 over ind w'),
    ('3.3 Over Indw',            '3.3 over ind w'),
    ('10 Over Ind W',            '10 over ind w'),
    ('10 Over Indw',             '10 over ind w'),
    ('45 Over Ausw',             '45 over aus w'),   # stays distinct from "ind w"
    ('45 Over IND',              '45 over ind'),     # different team → own row
    # Descriptive "Run"/"Runs" token on over-totals: one site writes "11 Over
    # Ind W", another "11 Over Run Ind W" — same cumulative market, must merge.
    ('11 Over Ind W',            '11 over ind w'),
    ('11 Over Run Ind W',        '11 over ind w'),
    ('11 Over Runs Indw',        '11 over ind w'),
    ('15 Over Run INDW',         '15 over ind w'),
    # 3-word player names collapse to surname (same key as 2-word forms)
    ('Quinton De Kock',          'kock'),    # build_data appends ' run' (single word ≥4)
    ('De Kock',                  'kock'),
    ('Q De Kock',                'kock'),
    ('Van Der Dussen Runs',      'dussen run'),
    ('Rachin Ravindra 25.5',     'ravindra 25.5'),
]
all_ok = True
for name, expected in cases:
    got = _base(name)
    ok = got == expected
    if not ok:
        all_ok = False
    status = 'OK  ' if ok else 'FAIL'
    print(status + ' ' + repr(name).ljust(35) + ' -> ' + repr(got) + '  (expected ' + repr(expected) + ')')

print()
print('ALL PASSED' if all_ok else 'SOME FAILURES')
