import os
import pandas as pd
import numpy as np
from pathlib import Path

# Force paths to resolve inside the correct workspace
os.environ["CRICKET_ROOT"] = "C:/Users/Kanav Chopra/cricketantigravity"

import xgboost as xgb
from sklearn.model_selection import train_test_split
from sklearn.metrics import mean_squared_error, r2_score

HERE = Path(__file__).resolve().parent
try:
    from cricketlib.paths import PROCESSED
    DATA_DIR = PROCESSED / "sim_ratings"
except Exception:
    DATA_DIR = HERE.parent.parent / "data" / "processed" / "sim_ratings"

INPUT_CSV = DATA_DIR / "xgb_training_data.csv"
MODEL_JSON = DATA_DIR / "xgb_inplay_model.json"

def train():
    if not INPUT_CSV.exists():
        print(f"Error: training data {INPUT_CSV} not found. Run generate_sim_dataset.py first.")
        return
        
    df = pd.read_csv(INPUT_CSV)
    print(f"Loaded dataset with {len(df)} rows.")
    
    features = [
        "is_second_innings", "overs_completed", "runs_t1", "wickets_t1",
        "runs_t2", "wickets_t2", "venue_factor"
    ]
    target = "win_probability"
    
    X = df[features]
    y = df[target]
    
    X_train, X_val, y_train, y_val = train_test_split(X, y, test_size=0.2, random_state=42)
    print(f"Split: {len(X_train)} train rows, {len(X_val)} validation rows.")
    
    # Initialize and train XGBoost
    model = xgb.XGBRegressor(
        n_estimators=120,
        max_depth=6,
        learning_rate=0.08,
        random_state=42,
        objective="reg:squarederror"
    )
    
    print("Training XGBoost Regressor model...")
    model.fit(X_train, y_train)
    
    # Evaluate
    preds_train = model.predict(X_train)
    preds_val = model.predict(X_val)
    
    r2_train = r2_score(y_train, preds_train)
    r2_val = r2_score(y_val, preds_val)
    
    mse_val = mean_squared_error(y_val, preds_val)
    
    print("\n--- Model Evaluation Results ---")
    print(f"Train R2:      {r2_train:.4f}")
    print(f"Validation R2: {r2_val:.4f}")
    print(f"Validation MSE: {mse_val:.6f}")
    
    # Save the model
    MODEL_JSON.parent.mkdir(parents=True, exist_ok=True)
    model.save_model(str(MODEL_JSON))
    print(f"\nSaved trained model to {MODEL_JSON}")

if __name__ == "__main__":
    train()
