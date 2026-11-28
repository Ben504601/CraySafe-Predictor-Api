import os
import time
import pymysql
import pandas as pd
import numpy as np
from sklearn.linear_model import LinearRegression
from datetime import datetime, timezone

# ─── Configuration ───
DB_HOST = "gateway01.ap-northeast-1.prod.aws.tidbcloud.com"
DB_PORT = 4000
DB_USER = "25KVKu6VjDWLNUV.root"
DB_PASS = os.environ.get("TIDB_PASSWORD")
DB_NAME = "defaultdb"

def get_ttd(values, timestamps, rng):
    if len(values) < 21:
        return None
        
    start_time = timestamps[0]
    hours_since_start = np.array([(t - start_time).total_seconds() / 3600 for t in timestamps])
    hours_of_day = np.array([t.hour for t in timestamps])

    X = np.column_stack((
        hours_since_start,
        np.sin(2 * np.pi * hours_of_day / 24),
        np.cos(2 * np.pi * hours_of_day / 24)
    ))
    y = np.array(values)

    model = LinearRegression().fit(X, y)
    
    # Create ALL future timestamps at once
    future_hours = np.arange(0.1, 720, 0.1)
    current_hours = hours_since_start[-1]
    current_hour_of_day = hours_of_day[-1]
    
    future_time_hours = current_hours + future_hours
    future_hour_of_day = (current_hour_of_day + future_hours) % 24
    
    # Build the future X matrix
    X_future = np.column_stack((
        future_time_hours,
        np.sin(2 * np.pi * future_hour_of_day / 24),
        np.cos(2 * np.pi * future_hour_of_day / 24)
    ))
    
    # Predict all 7,200 values in ONE function call
    predictions = model.predict(X_future)
    
    # Find the first time it breaches the threshold
    breaches = np.where((predictions >= rng[1]) | (predictions <= rng[0]))[0]
    
    if len(breaches) > 0:
        first_breach_idx = breaches[0]
        return int(round(future_hours[first_breach_idx] * 60)) # Return minutes
        
    return None

def process_tank(cursor, tank_id, mode):
    # Fetch last 100 readings
    cursor.execute("""
        SELECT temperature, ph_level, turbidity, timestamp 
        FROM sensor_data 
        WHERE tank_id = %s 
        ORDER BY timestamp DESC LIMIT 100
    """, (tank_id,))
    rows = cursor.fetchall()
    
    if len(rows) < 21:
        return None
    
    # Reverse to chronological order
    rows.reverse()
    df = pd.DataFrame(rows, columns=['temp', 'ph', 'turb', 'timestamp'])
    df['timestamp'] = pd.to_datetime(df['timestamp'])

    # Define thresholds
    if mode == 'Breeding':
        t_range, p_range, turb_range = (18, 26), (6.8, 8.7), (0, 30)
    else:
        t_range, p_range, turb_range = (20, 28), (6.5, 8.5), (0, 50)

    results = {'temperature': None, 'ph': None, 'turbidity': None}

    # Calculate for each parameter
    for param, col, rng in [('temperature', 'temp', t_range), ('ph', 'ph', p_range), ('turbidity', 'turb', turb_range)]:
        if df[col].iloc[-1] >= rng[1] or df[col].iloc[-1] <= rng[0]:
            continue # Already critical, leave as None
            
        minutes = get_ttd(df[col].tolist(), df['timestamp'].tolist(), rng)
        results[param] = minutes
                
    return results

def main():
    print("Starting CraySafe Prediction Worker...")
    if not DB_PASS:
        print("❌ ERROR: TIDB_PASSWORD is empty.")
        return
    
    try:
        conn = pymysql.connect(
            host=DB_HOST, port=DB_PORT, user=DB_USER, 
            password=DB_PASS, database=DB_NAME, 
            ssl={'ca': '/etc/ssl/certs/ca-certificates.crt'}, # Or your local CA path
            connect_timeout=15
        )
        cursor = conn.cursor()
        
        # Get all tanks and their modes
        cursor.execute("SELECT TankID, Mode FROM dashboard")
        tanks = cursor.fetchall()
        print(f"Found {len(tanks)} tanks to process.")
        
        for tank_id, mode in tanks:
            try:
                print(f"Processing Tank {tank_id} ({mode})...")
                preds = process_tank(cursor, tank_id, mode)

                if preds is not None:
                    # Upsert into tank_predictions
                    cursor.execute("""
                        INSERT INTO tank_predictions (tank_id, temperature_ttd, ph_ttd, turbidity_ttd)
                        VALUES (%s, %s, %s, %s)
                        ON DUPLICATE KEY UPDATE 
                            temperature_ttd = VALUES(temperature_ttd),
                            ph_ttd = VALUES(ph_ttd),
                            turbidity_ttd = VALUES(turbidity_ttd)
                    """, (tank_id, preds['temperature'], preds['ph'], preds['turbidity']))
                    print(f"  -> Saved predictions for Tank {tank_id}: {preds}")
                else:
                    print(f"  -> Skipped Tank {tank_id} (Not enough data)")

            except Exception as e:
                print(f"  ❌ Error processing Tank {tank_id}: {e}")
                # We continue to the next tank even if this one failed
        
        conn.commit()
        conn.close()
        print("Finished processing all tanks successfully.")
        
    except Exception as e:
        print(f"FATAL DATABASE ERROR: {e}")

if __name__ == "__main__":
    main()