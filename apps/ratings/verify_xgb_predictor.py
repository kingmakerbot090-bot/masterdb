import os
import time
import pandas as pd
import numpy as np
from pathlib import Path

# Force paths to resolve inside the correct workspace
os.environ["CRICKET_ROOT"] = "C:/Users/Kanav Chopra/cricketantigravity"

import xgboost as xgb

HERE = Path(__file__).resolve().parent
try:
    from cricketlib.paths import PROCESSED
    DATA_DIR = PROCESSED / "sim_ratings"
except Exception:
    DATA_DIR = HERE.parent.parent / "data" / "processed" / "sim_ratings"

MODEL_JSON = DATA_DIR / "xgb_inplay_model.json"

def verify():
    if not MODEL_JSON.exists():
        print(f"Error: model file {MODEL_JSON} not found. Run train_xgb_predictor.py first.")
        return
        
    model = xgb.XGBRegressor()
    model.load_model(str(MODEL_JSON))
    print(f"Loaded trained XGBoost model from {MODEL_JSON}\n")
    
    # Mock states
    # Features: ["is_second_innings", "overs_completed", "runs_t1", "wickets_t1", "runs_t2", "wickets_t2", "venue_factor"]
    mock_scenarios = [
        {
            "desc": "Baseline (Before match starts)",
            "state": [0, 0.0, 0, 0, 0, 0, 1.0]
        },
        {
            "desc": "Innings 1 - 10 overs completed, 80/2, Wankhede high-scoring venue",
            "state": [0, 10.0, 80, 2, 0, 0, 1.275]
        },
        {
            "desc": "Innings 1 - 18 overs completed, 130/7, bowling pitch (Bayuemas)",
            "state": [0, 18.0, 130, 7, 0, 0, 0.729]
        },
        {
            "desc": "Innings 2 - 5 overs completed, target 160, chasing team is 45/1, Wankhede",
            "state": [1, 5.0, 160, 5, 45, 1, 1.275]
        },
        {
            "desc": "Innings 2 - 19 overs completed, target 170, chasing team is 162/8 (requires 8 runs off last over), neutral",
            "state": [1, 19.0, 170, 7, 162, 8, 1.000]
        },
        {
            "desc": "Innings 2 - 19 overs completed, target 170, chasing team is 168/2 (requires 2 runs off last over, only 2 wickets down), neutral",
            "state": [1, 19.0, 170, 5, 168, 2, 1.000]
        }
    ]
    
    features = [
        "is_second_innings", "overs_completed", "runs_t1", "wickets_t1",
        "runs_t2", "wickets_t2", "venue_factor"
    ]
    
    print("--- Scenario Win Probability Projections ---")
    for sc in mock_scenarios:
        # Wrap in a DataFrame to match features
        df = pd.DataFrame([sc["state"]], columns=features)
        
        # Run prediction
        win_prob_t1 = model.predict(df)[0]
        win_prob_t2 = 1.0 - win_prob_t1
        
        print(f"\nScenario: {sc['desc']}")
        print(f"  Inputs: {sc['state']}")
        print(f"  Projected Win Prob (Team 1 batting first): {win_prob_t1:.1%}")
        print(f"  Projected Win Prob (Team 2 chasing):       {win_prob_t2:.1%}")
        
    # Latency benchmarking
    print("\n--- Latency Benchmarking (1,000 queries) ---")
    single_state = pd.DataFrame([[1, 10.0, 160, 4, 85, 3, 1.0]], columns=features)
    
    t0 = time.perf_counter()
    for _ in range(1000):
        _ = model.predict(single_state)
    t1 = time.perf_counter()
    
    avg_latency_ms = ((t1 - t0) / 1000.0) * 1000.0
    print(f"Average query execution time: {avg_latency_ms:.3f} ms")
    if avg_latency_ms < 1.0:
        print("PASS: Execution time is successfully under 1 millisecond!")
    else:
        print("WARNING: Execution time is above 1 millisecond. Optimize prediction environment.")

if __name__ == "__main__":
    verify()
