import os, signal

# Resolve .pid/ relative to this repo (src/.. = repo root) instead of hardcoding
# /home/pi/... so the module also works on dev machines; on the Pi this is the
# same /home/pi/repos/ambilight-server/.pid directory as before.
PID_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".pid")

def check_pid(pid):        
    """ Check For the existence of a unix pid. """
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    else:
        return True

def update_pid_file(pid_filename):    
    pid_filepath = os.path.join(PID_DIR, pid_filename)
    
    print(f"pid_filepath: {pid_filepath}")

    if os.path.exists(pid_filepath):
        with open(pid_filepath) as f:
            try:
                last_pid = int(f.readline())
                if check_pid(last_pid):
                    print(f"PID {last_pid} is running, killing it...",end="")
                    os.kill(last_pid, signal.SIGKILL)
                    print("done")
            except ValueError:  # catch the case where the file exists but is empty or malformed
                pass
    
    curr_pid = os.getpid()
    os.makedirs(PID_DIR, exist_ok=True)
    with open(pid_filepath, 'w') as f:
        print(f"Creating file with PID {curr_pid}")
        f.write(str(curr_pid))