import os
import numpy as np
import pandas as pd
from pathlib import Path

# Force paths to resolve inside the correct workspace
os.environ["CRICKET_ROOT"] = "C:/Users/Kanav Chopra/cricketantigravity"

from simulator import Engine, OUTCOMES, RUNS, PHASE_OF_OVER

HERE = Path(__file__).resolve().parent
try:
    from cricketlib.paths import PROCESSED
    DATA_DIR = PROCESSED / "sim_ratings"
except Exception:
    DATA_DIR = HERE.parent.parent / "data" / "processed" / "sim_ratings"

OUTPUT_CSV = DATA_DIR / "xgb_training_data.csv"

# CSK vs MI classic rosters from run_demo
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

def sim_innings_from_state(engine, team_xi, opponent_attack, rng, runs_start, wickets_start, over_start, ball_start, venue_factor, chase_bias, target=None):
    over_bowler = engine._bowling_plan(opponent_attack)
    runs = runs_start
    wkts = wickets_start
    # Fallback to keep indices bounded
    striker = min(wickets_start, 10)
    non_striker = min(wickets_start + 1, 10)
    next_bat = wickets_start + 2
    
    inns_venue_factor = venue_factor * chase_bias if target is not None else venue_factor
    
    for over in range(over_start, 20):
        phase = PHASE_OF_OVER[over]
        bowler = over_bowler[over]
        start_b = ball_start if over == over_start else 0
        for _ in range(start_b, 6):
            probs = engine.ball_probs(team_xi[striker], bowler, phase, venue_factor=inns_venue_factor)
            out = rng.choice(7, p=probs)
            if OUTCOMES[out] == "W":
                wkts += 1
                if wkts == 10:
                    return runs, wkts
                striker = min(next_bat, 10)
                next_bat += 1
            else:
                r = RUNS[out]
                runs += r
                if r % 2 == 1:
                    striker, non_striker = non_striker, striker
            if target is not None and runs > target:
                return runs, wkts
        striker, non_striker = non_striker, striker
    return runs, wkts

def generate_data():
    engine = Engine()
    rng = np.random.default_rng(42)
    
    records = []
    n_states = 1000
    n_sims_per_state = 100
    
    print(f"Generating {n_states} random match states, running {n_sims_per_state} sims per state...")
    
    for i in range(n_states):
        if i > 0 and i % 250 == 0:
            print(f"  Processed {i} states...")
            
        # Randomize venue factor
        venue_factor = round(rng.uniform(0.75, 1.25), 3)
        
        # Decide if first or second innings
        is_second_inns = rng.choice([0, 1])
        
        if is_second_inns == 0:
            # First Innings
            over_completed = rng.integers(0, 20)
            balls_completed = rng.integers(0, 6)
            
            # Simple model for expected runs at this over
            # Expected runs/over ~ 7.5
            mean_runs = int((over_completed + balls_completed/6.0) * 7.5)
            runs_t1 = max(0, int(rng.normal(mean_runs, np.sqrt(mean_runs) + 2)))
            
            # Wickets: expected ~ 0.3 wickets per over
            mean_wkts = int((over_completed) * 0.3)
            wkts_t1 = min(9, max(0, int(rng.normal(mean_wkts, 1))))
            
            runs_t2 = 0
            wkts_t2 = 0
            over_completed_f = over_completed + balls_completed/6.0
            
            # Run simulations from here
            w1 = 0
            for _ in range(n_sims_per_state):
                # Finish T1 innings
                s1, _ = sim_innings_from_state(engine, CSK["xi"], MI["attack"], rng, runs_t1, wkts_t1, over_completed, balls_completed, venue_factor, 1.0)
                # Play T2 innings
                s2, _ = engine.sim_innings(MI["xi"], CSK["attack"], rng, target=s1, venue_factor=venue_factor, chase_bias=1.03)
                if s1 > s2:
                    w1 += 1
            win_prob = w1 / n_sims_per_state
            
        else:
            # Second Innings
            # First team must have finished batting
            runs_t1 = int(rng.uniform(100, 210))
            wkts_t1 = int(rng.uniform(2, 10))
            
            over_completed = rng.integers(0, 20)
            balls_completed = rng.integers(0, 6)
            over_completed_f = over_completed + balls_completed/6.0
            
            # Second team runs: must be less than T1 score
            mean_runs = int((over_completed + balls_completed/6.0) * (runs_t1 / 20.0))
            runs_t2 = min(runs_t1, max(0, int(rng.normal(mean_runs, np.sqrt(mean_runs) + 2))))
            
            mean_wkts = int(over_completed * 0.35)
            wkts_t2 = min(9, max(0, int(rng.normal(mean_wkts, 1.2))))
            
            # Run simulations from here
            w1 = 0
            for _ in range(n_sims_per_state):
                s2, _ = sim_innings_from_state(engine, MI["xi"], CSK["attack"], rng, runs_t2, wkts_t2, over_completed, balls_completed, venue_factor, 1.03, target=runs_t1)
                if runs_t1 > s2:
                    w1 += 1
            win_prob = w1 / n_sims_per_state
            
        records.append({
            "is_second_innings": is_second_inns,
            "overs_completed": round(over_completed_f, 2),
            "runs_t1": runs_t1,
            "wickets_t1": wkts_t1,
            "runs_t2": runs_t2,
            "wickets_t2": wkts_t2,
            "venue_factor": venue_factor,
            "win_probability": win_prob
        })
        
    df = pd.DataFrame(records)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    df.to_csv(OUTPUT_CSV, index=False)
    print(f"Dataset generated successfully! {len(df)} rows -> {OUTPUT_CSV}")

if __name__ == "__main__":
    generate_data()
