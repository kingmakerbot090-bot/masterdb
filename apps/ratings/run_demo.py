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
    
    # 1. Neutral baseline
    print("--- 1. Neutral Baseline Simulation ---")
    res_neutral = eng.sim_match(CSK, MI, n=5000)
    scores_neutral = res_neutral["first_innings_scores"]
    print(f"CSK (bat first) vs MI (chase) at Neutral Venue:")
    print(f"  First-innings score:  mean {scores_neutral.mean():.1f},  middle 80% range [{np.percentile(scores_neutral,10):.0f}, {np.percentile(scores_neutral,90):.0f}]")
    print(f"  Win Probabilities:   CSK {res_neutral['p1']:.1%} | MI {res_neutral['p2']:.1%} | Tie {res_neutral['p_tie']:.1%}")
    print(f"  Fair odds:           CSK {fair_odds(res_neutral['p1']):.2f} | MI {fair_odds(res_neutral['p2']):.2f}\n")
    
    # 2. High-scoring venue: Wankhede Stadium, Mumbai
    venue_high = "Wankhede Stadium, Mumbai"
    print(f"--- 2. High-Scoring Venue: {venue_high} ---")
    res_high = eng.sim_match(CSK, MI, n=5000, venue=venue_high)
    scores_high = res_high["first_innings_scores"]
    print(f"CSK vs MI at Wankhede Stadium (Venue Factor: {res_high['venue_factor_applied']}):")
    print(f"  First-innings score:  mean {scores_high.mean():.1f},  middle 80% range [{np.percentile(scores_high,10):.0f}, {np.percentile(scores_high,90):.0f}]")
    print(f"  Win Probabilities:   CSK {res_high['p1']:.1%} | MI {res_high['p2']:.1%} | Tie {res_high['p_tie']:.1%}")
    
    # 3. Low-scoring venue: Bayuemas Oval
    venue_low = "Bayuemas Oval, Kuala Lumpur"
    print(f"\n--- 3. Low-Scoring Venue: {venue_low} ---")
    res_low = eng.sim_match(CSK, MI, n=5000, venue=venue_low)
    scores_low = res_low["first_innings_scores"]
    print(f"CSK vs MI at Bayuemas Oval (Venue Factor: {res_low['venue_factor_applied']}):")
    print(f"  First-innings score:  mean {scores_low.mean():.1f},  middle 80% range [{np.percentile(scores_low,10):.0f}, {np.percentile(scores_low,90):.0f}]")
    print(f"  Win Probabilities:   CSK {res_low['p1']:.1%} | MI {res_low['p2']:.1%} | Tie {res_low['p_tie']:.1%}")

    # 4. Toss effect / Chase bias at Wankhede
    print(f"\n--- 4. Toss & Chase Bias at Wankhede ---")
    print("If MI win the toss and elect to BOWL, they chase under evening/dew conditions.")
    res_toss = eng.sim_match(CSK, MI, n=5000, venue=venue_high, toss_winner="Mumbai Indians", elected="bowl")
    print(f"CSK vs MI at Wankhede (MI elect to bowl -> chase bias: {res_toss['chase_bias_applied']}):")
    print(f"  Win Probabilities:   CSK {res_toss['p1']:.1%} | MI {res_toss['p2']:.1%} | Tie {res_toss['p_tie']:.1%}")
    print(f"  Fair odds:           CSK {fair_odds(res_toss['p1']):.2f} | MI {fair_odds(res_toss['p2']):.2f}\n")

    # Kelly Sizing comparison on CSK (Neutral vs Toss/Wankhede)
    market_odds = 2.10
    ev_neutral, kelly_neutral = edge_and_kelly(res_neutral["p1"], market_odds)
    ev_toss, kelly_toss = edge_and_kelly(res_toss["p1"], market_odds)
    print(f"CSK Market Odds: {market_odds:.2f}")
    print(f"  Neutral baseline:  EV {ev_neutral:+.1%}, Kelly stake {kelly_neutral:.1%}")
    print(f"  Wankhede + MI bowl: EV {ev_toss:+.1%}, Kelly stake {kelly_toss:.1%}")
    
    print("\nModel updated to support Pitch, Venue, & Toss effects!")
