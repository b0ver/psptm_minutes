import subprocess
import sys
for script in ['/fixture/journey.py','/rel06/shared_queue.py']:
    subprocess.run([sys.executable,script],check=True)
