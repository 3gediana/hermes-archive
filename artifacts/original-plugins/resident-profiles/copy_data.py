import shutil, os
src = os.path.join('G:', 'research-loop', 'workspace', '持续学习_台账法_接手_Hermes', 'ROUNDS', 'R16', 'data', 'cifar-100-python.tar.gz')
dst_dir = os.path.join('G:', 'research-loop', 'workspace', '持续学习_台账法_接手_Hermes', 'ROUNDS', 'R17', 'data')
os.makedirs(dst_dir, exist_ok=True)
dst = os.path.join(dst_dir, 'cifar-100-python.tar.gz')
shutil.copy2(src, dst)
print('copied:', os.path.exists(dst))
