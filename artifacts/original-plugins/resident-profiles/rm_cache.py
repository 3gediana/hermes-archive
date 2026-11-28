import os, shutil
p = r'<DATA_ROOT>'
if os.path.exists(p):
    shutil.rmtree(p)
    print('removed data dir')
os.makedirs(p, exist_ok=True)
print('done')
