import subprocess, sys
result = subprocess.run([sys.executable, '<DATA_ROOT>'], capture_output=True, text=True, timeout=180)
print(result.stdout)
if result.stderr:
    print('STDERR:', result.stderr)
print('Return code:', result.returncode)
