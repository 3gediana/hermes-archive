import json, os
d = json.load(open(os.path.join('G:', os.sep, 'research-loop', 'workspace', '持续学习_台账法_接手_Hermes', 'ROUNDS', 'R17', 'results.json'), 'r', encoding='utf-8'))
print('keys:', list(d.keys()))
print('verdict:', json.dumps(d.get('verdict'), ensure_ascii=False, indent=2))
print('runtime:', d.get('runtime_sec'))
