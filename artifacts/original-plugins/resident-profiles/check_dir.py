import os
d = os.path.join('G:', 'research-loop', 'workspace', '持续学习_台账法_接手_Hermes', 'ROUNDS', 'R17')
print('dir exists:', os.path.exists(d))
print('files:', os.listdir(d) if os.path.exists(d) else 'N/A')
d2 = os.path.join('G:', 'research-loop', 'workspace', '持续学习_台账法_接手_Hermes', 'ROUNDS', 'R17', 'data')
print('data dir exists:', os.path.exists(d2))
