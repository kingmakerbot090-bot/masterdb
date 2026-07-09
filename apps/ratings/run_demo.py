"""
DEMO: put all four layers together.

Simulates 5,000 matches between two classic IPL line-ups built from players
in the dataset, then prices the match and compares against a hypothetical
bookmaker's odds -- exactly the fair-odds-vs-market-odds comparison that
generates a syndicate's "edge".
"""
import numpy as np
from simulator import Engine, fair_odds, edge_and_kelly

# Line-ups drawn from players that actually appear in the 2008-2016 data.
CSK = {
    "name": "Chennai Super Kings",
    "xi": ["MEK Hussey", "M Vijay", "SK Raina", "MS Dhoni", "S Badrinath",
           "RA Jadeja", "DJ Bravo", "R Ashwin", "DL Vettori", "SB Jakati",
           "M Muralitharan"],
    "attack": ["SB Jakati", "DL Vettori", "R Ashwin", "DJ Bravo", "M Muralitharan"],
}
MI = {
    "name": "Mumbai Indians",
    "xi": ["SR Tendulkar", "RG Sharma", "AT Rayudu", "KA Pollard", "KD Karthik",
           "CJ Anderson", "Harbhajan Singh", "KH Pandya", "MJ McClenaghan",
           "JJ Bumrah", "SL Malinga"],
    "attack": ["KH Pandya", "Harbhajan Singh", "MJ McClenaghan", "JJ Bumrah", "SL Malinga"],
}

if __name__ == "__main__":
    eng = Engine()
    print(f"Simulating: {CSK['name']} (bat first) vs {MI['name']}  x 5,000 matches...\n")
    res = eng.sim_match(CSK, MI, n=5000)

    scores = res["first_innings_scores"]
    print(f"First-innings score:  mean {scores.mean():.0f},  "
          f"middle 80% of sims between {np.percentile(scores,10):.0f} "
          f"and {np.percentile(scores,90):.0f}")
    print(f"\nModel win probability:")
    print(f"  {CSK['name']:<22} {res['p1']:.1%}   -> fair odds {fair_odds(res['p1']):.2f}")
    print(f"  {MI['name']:<22} {res['p2']:.1%}   -> fair odds {fair_odds(res['p2']):.2f}")
    print(f"  Tie                    {res['p_tie']:.1%}")

    # ---- Layer 4: suppose a bookmaker prices the first team at 2.10 -------
    market = 2.10
    p = res["p1"]
    ev, kelly = edge_and_kelly(p, market)
    print(f"\nHypothetical market odds on {CSK['name']}: {market:.2f}")
    print(f"  Model fair odds: {fair_odds(p):.2f}")
    if ev > 0:
        print(f"  EDGE FOUND: expected value {ev:+.1%} per unit staked")
        print(f"  Kelly criterion says stake {kelly:.1%} of bankroll")
        print(f"  (a real syndicate would stake a fraction of Kelly, on")
        print(f"   thousands of such matches, and profit from the average)")
    else:
        print(f"  No edge: expected value {ev:+.1%} -- a disciplined bettor passes.")

    print("\nLimitations to remember: no venue/pitch/toss/dew effects, fixed")
    print("batting order, no chase-pressure modelling, 2008-2016 data only.")
    print("Every one of these is a place YOU can extend the model.")
