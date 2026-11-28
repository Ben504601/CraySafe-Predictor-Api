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

def get_ttd(values, timestamps):
    if len(values) < 21:
        return None
        
    # Check if already critical (return null to match Laravel logic)
    # Note: Thresholds are passed in based on mode below
    
    # Convert timestamps to hours since start
    start_time = timestamps[0]
    hours_since_start = [(t - start_time).total_seconds() / 3600 for t in timestamps]
    hours_of_day = [t.hour for t in timestamps]

    # Build the X matrix: [Time, Sin(hour), Cos(hour)]
    X = np.column_stack((
        hours_since_start,
        np.sin(2 * np.pi * np.array(hours_of_day) / 24),
        np.cos(2 * np.pi * np.array(hours_of_day) / 24)
    ))
    y = np.array(values)

    # Fit MLR
    model = LinearRegression().fit(X, y)
    
    # Predict into the future
    current_hours = hours_since_start[-1]
    current_hour_of_day = hours_of_day[-1]
    
    # Loop up to 30 days (720 hours) in 0.1 hour (6 min) increments
    for future_hours in np.arange(0.1, 720, 0.1):
        future_time_hours = current_hours + future_hours
        future_hour_of_day = (current_hour_of_day + future_hours) % 24
        
        f_sin = np.sin(2 * np.pi * future_hour_of_day / 24)
        f_cos = np.cos(2 * np.pi * future_hour_of_day / 24)
        
        # Predict
        pred = model.predict([[future_time_hours, f_sin, f_cos]])[0]
        
        # NOTE: The thresholds are checked in the main loop below
        yield future_hours * 60, pred # yields minutes, predicted_value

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
            
        for minutes, pred in get_ttd(df[col].tolist(), df['timestamp'].tolist()):
            if pred >= rng[1] or pred <= rng[0]:
                results[param] = int(round(minutes))
                break
                
    return results

def main():
    print("Starting CraySafe Prediction Worker...")
    while True:
        try:
            conn = pymysql.connect(
                host=DB_HOST, port=DB_PORT, user=DB_USER, 
                password=DB_PASS, database=DB_NAME, 
                ssl={'ca': '/etc/ssl/certs/ca-certificates.crt'} # Or your local CA path
            )
            cursor = conn.cursor()
            
            # Get all tanks and their modes
            cursor.execute("SELECT TankID, Mode FROM dashboard")
            tanks = cursor.fetchall()
            
            for tank_id, mode in tanks:
                print(f"Processing Tank {tank_id} ({mode})...")
                preds = process_tank(cursor, tank_id, mode)
                
                if preds:
                    # Upsert into tank_predictions
                    cursor.execute("""
                        INSERT INTO tank_predictions (tank_id, temperature_ttd, ph_ttd, turbidity_ttd)
                        VALUES (%s, %s, %s, %s)
                        ON DUPLICATE KEY UPDATE 
                            temperature_ttd = VALUES(temperature_ttd),
                            ph_ttd = VALUES(ph_ttd),
                            turbidity_ttd = VALUES(turbidity_ttd)
                    """, (tank_id, preds['temperature'], preds['ph'], preds['turbidity']))
            
            conn.commit()
            conn.close()
            print(f"Finished processing at {datetime.now(timezone.utc)}. Sleeping for 5 minutes...")
            
        except Exception as e:
            print(f"Error: {e}")
            time.sleep(10) # Wait briefly before retrying on error
            continue

        time.sleep(300) # Sleep for 5 minutes (300 seconds)

if __name__ == "__main__":
    main()