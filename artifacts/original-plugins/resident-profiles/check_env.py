import torch
print('torch', torch.__version__)
try:
    import torchvision
    print('torchvision', torchvision.__version__)
except:
    print('no torchvision')
import numpy
print('numpy', numpy.__version__)
import sklearn
print('sklearn', sklearn.__version__)
