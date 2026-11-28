import os
p = r'<DATA_ROOT>'
if os.path.exists(p):
    for f in os.listdir(p):
        if f.startswith('r17'):
            fp = os.path.join(p, f)
            os.remove(fp)
            print('removed', f)
print('done')
