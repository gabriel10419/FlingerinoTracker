import sys
import os
import time
import subprocess
import json

# Ensure src is in path
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from src.core.tracker import TrackerThread
from src.data.storage import add_app, load_apps

def test_tracker():
    print("Starting verification...")
    
    # 1. Start Notepad
    notepad = subprocess.Popen(['notepad.exe'])
    print(f"Started Notepad with PID: {notepad.pid}")
    
    # 2. Add Notepad to tracked apps
    # We need to find where notepad is. Usually C:\Windows\System32\notepad.exe
    notepad_path = r"C:\Windows\System32\notepad.exe"
    if not os.path.exists(notepad_path):
        notepad_path = r"C:\Windows\notepad.exe"
    
    print(f"Tracking: {notepad_path}")
    # clear apps.json for test first? better not to mess if user has data, but here it's fresh.
    # We will just add it.
    app = add_app("Notepad Test", notepad_path, "dummy_icon.png")
    app_id = app['id']
    initial_time = app['total_time_seconds']
    print(f"Initial time: {initial_time}")

    # 3. Start Tracker
    tracker = TrackerThread()
    tracker.start()
    
    # 4. Wait 5 seconds
    print("Waiting 5 seconds...")
    time.sleep(5.5) 
    
    # 5. Stop Tracker
    tracker.stop()
    
    # 6. Check time
    apps = load_apps()
    for a in apps:
        if a['id'] == app_id:
            new_time = a['total_time_seconds']
            print(f"New time: {new_time}")
            if new_time >= initial_time + 4:
                print("SUCCESS: Time increased correctly.")
            else:
                print(f"FAILURE: Time did not increase enough. Diff: {new_time - initial_time}")
            break
            
    # Cleanup
    notepad.terminate()
    print("Test complete.")

if __name__ == "__main__":
    test_tracker()
