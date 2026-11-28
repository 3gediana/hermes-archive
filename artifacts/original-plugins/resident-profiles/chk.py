import os, json
p = '<DATA_ROOT>'
f = os.path.join(p, 'results.json')
print('exists:', os.path.exists(f))
if os.path.exists(f):
    d = json.load(open(f, 'r', encoding='utf-8'))
    print('round:', d.get('round'))
    print('verdict:', d.get('verdict'))
    s = d.get('summary', {})
    for k,v in s.items():
        print(f'{k}: {v}')
