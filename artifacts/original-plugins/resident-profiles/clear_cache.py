import os
p = r'<DATA_ROOT>'
if os.path.exists(p):
    for f in os.listdir(p):
        if f.startswith('r17'):
            os.remove(os.path.join(p, f))
            print('removed', f)
print('done')
