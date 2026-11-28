import os
f = os.path.join('G:', 'research-loop', 'workspace',
                 '持续学习_台账法_接手_Hermes', 'ROUNDS', 'R17', 'results.json')
print('exists:', os.path.exists(f))
if os.path.exists(f):
    print('size:', os.path.getsize(f))
    import json
    d = json.load(open(f, 'r', encoding='utf-8'))
    print('round:', d.get('round'))
    print('verdict:', d.get('verdict'))
