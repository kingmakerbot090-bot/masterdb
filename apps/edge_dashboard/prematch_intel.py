import os
import json
import re
import requests
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent.parent

try:
    from cricketlib.paths import LIVE
    INTEL_FILE = LIVE / "prematch_intel.json"
except Exception:
    INTEL_FILE = PROJECT_ROOT / "data" / "live" / "prematch_intel.json"

DEFAULT_INTEL = {
    "venue_par_adjust": 1.0,
    "dew_multiplier": 1.03,
    "swing_seam_early": False,
    "overs_reduction_risk": False,
    "pitch_type": "balanced",
    "pitch_note": "No API key found. Using default neutral conditions.",
    "weather_note": "No API key found. Using default neutral conditions."
}

def _get_api_key() -> str | None:
    # 1. Check environment variable
    k = os.environ.get("GEMINI_API_KEY")
    if k:
        return k.strip()
    # 2. Check local project .env file
    env_file = PROJECT_ROOT / ".env"
    if env_file.exists():
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                if line.startswith("GEMINI_API_KEY="):
                    return line.split("=", 1)[1].strip()
        except Exception:
            pass
    return None

def fetch_prematch_intel(match_name: str, venue: str = "") -> dict:
    """Queries Gemini API with Google Search grounding to fetch real-time pre-match
    pitch and weather reports, forming a structured opinion."""
    api_key = _get_api_key()
    if not api_key:
        print("[prematch_intel] GEMINI_API_KEY not found. Writing default neutral state.")
        write_intel(DEFAULT_INTEL)
        return DEFAULT_INTEL

    print(f"[prematch_intel] Querying Gemini for match: {match_name} at {venue}...")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    
    prompt = (
        f"Perform a search for the upcoming cricket match: '{match_name}' at '{venue}'. "
        f"Find the pitch report, boundary sizes, and weather forecast (including temperature, humidity, dew, and rain probability). "
        f"Based on this information, output a single JSON object containing:\n"
        f"1. 'venue_par_adjust': float (e.g. 1.0 for neutral, 1.12 for high-scoring road, 0.88 for spinning/sticky deck)\n"
        f"2. 'dew_multiplier': float (e.g. 1.03 for standard chase bias, increase up to 1.08 if heavy dew is forecast, decrease to 1.0 if dry/cold conditions)\n"
        f"3. 'swing_seam_early': bool (true if overcast/humid/green pitch helps swing/seam bowlers early)\n"
        f"4. 'overs_reduction_risk': bool (true if high probability of rain disrupting the match)\n"
        f"5. 'pitch_type': string ('road', 'balanced', 'spinning', 'green_seam')\n"
        f"6. 'pitch_note': string (concise explanation of the pitch report)\n"
        f"7. 'weather_note': string (concise explanation of the weather report)\n\n"
        f"Ensure your response is valid JSON wrapped in a ```json code block."
    )

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "tools": [{"googleSearch": {}}]
    }
    headers = {"Content-Type": "application/json"}

    try:
        r = requests.post(url, json=payload, headers=headers, timeout=20)
        r.raise_for_status()
        res_json = r.json()
        
        # Extract text response
        text = res_json["candidates"][0]["content"]["parts"][0]["text"]
        
        # Parse JSON from markdown code blocks
        m = re.search(r"```json\s*(.*?)\s*```", text, re.DOTALL)
        json_str = m.group(1) if m else text
        
        intel = json.loads(json_str)
        
        # Ensure all required keys exist
        required_keys = ["venue_par_adjust", "dew_multiplier", "swing_seam_early", 
                         "overs_reduction_risk", "pitch_type", "pitch_note", "weather_note"]
        
        for k in required_keys:
            if k not in intel:
                raise ValueError(f"Missing key in Gemini response: {k}")
                
        print(f"[prematch_intel] Successfully resolved and generated pitch/weather report!")
        write_intel(intel)
        return intel

    except Exception as e:
        print(f"[prematch_intel] Failed to fetch or parse Gemini response: {e}. Falling back to default.")
        write_intel(DEFAULT_INTEL)
        return DEFAULT_INTEL

def write_intel(intel: dict) -> None:
    try:
        INTEL_FILE.parent.mkdir(parents=True, exist_ok=True)
        INTEL_FILE.write_text(json.dumps(intel, indent=2), encoding="utf-8")
        print(f"[prematch_intel] Wrote pre-match intel to {INTEL_FILE}")
    except Exception as e:
        print(f"[prematch_intel] Error writing intel file: {e}")

if __name__ == "__main__":
    # Test execution
    fetch_prematch_intel("India vs Australia T20", "Wankhede Stadium, Mumbai")
