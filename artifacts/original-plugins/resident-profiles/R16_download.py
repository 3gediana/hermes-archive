import os, sys, urllib.request, tarfile, time

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
os.makedirs(DATA_DIR, exist_ok=True)

CIFAR_URL = 'https://www.cs.toronto.edu/~kriz/cifar-100-python.tar.gz'
TAR_PATH = os.path.join(DATA_DIR, 'cifar-100-python.tar.gz')
EXTRACT_DIR = os.path.join(DATA_DIR, 'cifar-100-batches-py')

if os.path.isdir(EXTRACT_DIR) and os.path.exists(os.path.join(EXTRACT_DIR, 'train')):
    print('[OK] CIFAR-100 already extracted')
    sys.exit(0)

if os.path.exists(TAR_PATH) and os.path.getsize(TAR_PATH) >= 160_000_000:
    print(f'[OK] tar.gz exists ({os.path.getsize(TAR_PATH)} bytes), skipping download')
else:
    if os.path.exists(TAR_PATH):
        os.remove(TAR_PATH)
    print(f'[DL] Downloading CIFAR-100 to {TAR_PATH} ...')
    t0 = time.time()
    urllib.request.urlretrieve(CIFAR_URL, TAR_PATH, reporthook=lambda c, bs, sz: None)
    print(f'[DL] Done in {time.time()-t0:.0f}s, size={os.path.getsize(TAR_PATH)}')

print('[EX] Extracting ...')
with tarfile.open(TAR_PATH, 'r:gz') as tar:
    tar.extractall(DATA_DIR)
print('[EX] Done')
