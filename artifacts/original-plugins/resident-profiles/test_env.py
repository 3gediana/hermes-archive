import torch
import torchvision
print('torch', torch.__version__)
print('torchvision', torchvision.__version__)
print('cuda', torch.cuda.is_available())
import numpy as np
import sklearn
print('numpy', np.__version__)
print('sklearn', sklearn.__version__)
import os
print('RESEARCH_DATA:', os.environ.get('RESEARCH_DATA', 'NOT SET'))
for d in ['<DATA_ROOT>', '<DATA_ROOT>', '/tmp/research_data']:
    print(d, 'exists:', os.path.exists(d))
