import os, sys, json, time, random
import numpy as np
import torch
import torch.nn as nn
from torchvision import datasets, transforms, models
from sklearn.metrics import accuracy_score
from collections import defaultdict

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(SCRIPT_DIR, 'data')
RESULTS_DIR = os.path.join(SCRIPT_DIR, 'R16')
os.makedirs(RESULTS_DIR, exist_ok=True)

SEEDS = [23, 42, 123]
NUM_OLD = 80
NUM_NEW = 20
WAVES = 5
CANARY_THRESHOLD = 0.80
CONFLICT_THRESHOLD = 2.0
BATCH_SIZE = 128

TRANSFORM = transforms.Compose([
    transforms.Resize((224, 224)),
    transforms.ToTensor(),
    transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225])
])

class LedgerModule:
    def __init__(self, prototype, status='active'):
        self.prototype = np.array(prototype, dtype=np.float64)
        self.status = status

class CanaryLedger:
    def __init__(self, canary_thr, conflict_thr):
        self.canary_thr = canary_thr
        self.conflict_thr = conflict_thr
        self.modules = {}
        self.rollbacks = []

    def query(self, feat):
        if not self.modules:
            return -1, 0.0
        best_cls, best_dist = -1, float('inf')
        for cid, mod in self.modules.items():
            if mod.status != 'active':
                continue
            d = float(np.linalg.norm(feat - mod.prototype))
            if d < best_dist:
                best_dist = d
                best_cls = cid
        return best_cls, best_dist

    def canary_gate(self, new_feat, new_lbl, old_prototypes):
        proto = new_feat.mean(axis=0)
        if not old_prototypes:
            return True, float('inf')
        old_arr = np.array(list(old_prototypes.values()))
        dists = np.linalg.norm(old_arr - proto, axis=1)
        min_dist = float(dists.min())
        if min_dist < self.conflict_thr:
            pred_old = list(old_prototypes.keys())[int(np.argmin(dists))]
            old_pred = self.query_batch(new_feat, old_prototypes)
            if old_pred is not None and old_pred == pred_old:
                return False, min_dist
        return True, min_dist

    def query_batch(self, feats, prototypes_dict):
        if not prototypes_dict:
            return None
        proto_arr = np.array([prototypes_dict[c].prototype for c in sorted(prototypes_dict.keys())])
        proto_ids = sorted(prototypes_dict.keys())
        preds = []
        for f in feats:
            dists = np.linalg.norm(proto_arr - f, axis=1)
            preds.append(proto_ids[int(np.argmin(dists))])
        return preds

    def write(self, cls_id, prototype, canary_pass, min_dist):
        if canary_pass and min_dist >= self.conflict_thr:
            self.modules[cls_id] = LedgerModule(prototype, 'active')
            return 'write_new'
        elif canary_pass:
            nearest = self._nearest_old_class(prototype)
            if nearest >= 0 and nearest in self.modules:
                self.modules[nearest].prototype = (
                    self.modules[nearest].prototype * 0.5 + prototype * 0.5)
                return f'share_{nearest}'
            else:
                self.modules[cls_id] = LedgerModule(prototype, 'active')
                return 'write_fallback'
        else:
            self.modules[cls_id] = LedgerModule(prototype, 'canary_failed')
            self.rollbacks.append(cls_id)
            return 'rollback'

    def _nearest_old_class(self, proto):
        best, best_d = -1, float('inf')
        for cid, mod in self.modules.items():
            if mod.status != 'active':
                continue
            d = float(np.linalg.norm(proto - mod.prototype))
            if d < best_d:
                best_d = d
                best = cid
        return best

def load_backbone():
    model = models.resnet50(weights=models.ResNet50_Weights.IMAGENET1K_V1)
    model.eval()
    backbone = nn.Sequential(*list(model.children())[:-1])
    for p in backbone.parameters():
        p.requires_grad = False
    return backbone

def extract_features(backbone, loader, device):
    feats, labels = [], []
    with torch.no_grad():
        for imgs, lbls in loader:
            imgs = imgs.to(device)
            f = backbone(imgs).squeeze(-1).squeeze(-1)
            feats.append(f.cpu().numpy())
            labels.append(lbls.numpy())
    return np.concatenate(feats), np.concatenate(labels)

def build_class_features(feats, labels, class_ids):
    result = {}
    for cid in class_ids:
        mask = labels == cid
        if mask.sum() > 0:
            result[cid] = feats[mask].mean(axis=0)
    return result

def run_baseline(feats_old, labels_old, feats_new, labels_new, class_map):
    old_feats = {class_map[c]: feats_old[labels_old == c] for c in np.unique(labels_old)}
    new_feats = {class_map[c]: feats_new[labels_new == c] for c in np.unique(labels_new)}
    all_feats = {**old_feats, **new_feats}
    old_protos = {c: f.mean(axis=0) for c, f in old_feats.items()}
    all_protos = {c: f.mean(axis=0) for c, f in all_feats.items()}

    old_preds = _predict(feats_old, old_protos)
    new_preds = _predict(feats_new, all_protos)
    return float(accuracy_score(labels_old, old_preds)), float(accuracy_score(labels_new, new_preds)), len(new_feats)

def run_control(feats_old, labels_old, feats_new, labels_new, class_map):
    old_feats = {class_map[c]: feats_old[labels_old == c] for c in np.unique(labels_old)}
    old_protos = {c: f.mean(axis=0) for c, f in old_feats.items()}
    old_preds = _predict(feats_old, old_protos)
    new_preds = _predict(feats_new, old_protos)
    return float(accuracy_score(labels_old, old_preds)), float(accuracy_score(labels_new, new_preds)), 0

def run_ledger(feats_old, labels_old, feats_new, labels_new, class_map):
    old_feats = {class_map[c]: feats_old[labels_old == c] for c in np.unique(labels_old)}
    old_protos = {c: f.mean(axis=0) for c, f in old_feats.items()}

    ledger = CanaryLedger(CANARY_THRESHOLD, CONFLICT_THRESHOLD)
    for c, p in old_protos.items():
        ledger.modules[c] = LedgerModule(p, 'active')

    old_preds = _predict(feats_old, {c: ledger.modules[c] for c in old_protos})

    unique_new = np.unique(labels_new)
    actions = []
    written, shared, rolled = 0, 0, 0
    for cls in unique_new:
        mask = labels_new == cls
        feat_cls = feats_new[mask]
        proto = feat_cls.mean(axis=0)
        mapped = class_map[cls]
        canary_pass, min_dist = ledger.canary_gate(feat_cls, cls, old_protos)
        action = ledger.write(mapped, proto, canary_pass, min_dist)
        actions.append({'class': int(cls), 'mapped': mapped, 'action': action, 'min_dist': float(min_dist)})
        if action.startswith('write'):
            written += 1
        elif action.startswith('share'):
            shared += 1
        else:
            rolled += 1

    new_active = {c: m for c, m in ledger.modules.items() if m.status == 'active'}
    new_preds = _predict(feats_new, new_active)
    return (float(accuracy_score(labels_old, old_preds)),
            float(accuracy_score(labels_new, new_preds)),
            written, shared, rolled, actions)

def _predict(feats, protos_dict):
    if not protos_dict:
        return np.full(len(feats), -1)
    ids = sorted(protos_dict.keys())
    arr = np.array([protos_dict[i].prototype if hasattr(protos_dict[i], 'prototype') else protos_dict[i] for i in ids])
    preds = []
    for f in feats:
        dists = np.linalg.norm(arr - f, axis=1)
        preds.append(ids[int(np.argmin(dists))])
    return np.array(preds)

def main():
    device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
    print(f'Device: {device}')

    backbone = load_backbone().to(device)

    all_results = {'baseline': [], 'control': [], 'ledger': []}

    for seed in SEEDS:
        print(f'\n=== Seed {seed} ===')
        random.seed(seed)
        np.random.seed(seed)
        torch.manual_seed(seed)

        train_ds = datasets.CIFAR100(root=DATA_DIR, train=True, download=False, transform=TRANSFORM)
        test_ds = datasets.CIFAR100(root=DATA_DIR, train=False, download=False, transform=TRANSFORM)

        all_classes = list(range(100))
        random.shuffle(all_classes)
        old_classes = set(all_classes[:NUM_OLD])
        new_classes = set(all_classes[NUM_OLD:NUM_OLD + NUM_NEW])

        class_map = {}
        for i, c in enumerate(sorted(old_classes)):
            class_map[c] = i
        for i, c in enumerate(sorted(new_classes)):
            class_map[c] = NUM_OLD + i

        train_old = [(img, class_map[lab]) for img, lab in train_ds if lab in old_classes]
        train_new = [(img, class_map[lab]) for img, lab in train_ds if lab in new_classes]
        test_old = [(img, class_map[lab]) for img, lab in test_ds if lab in old_classes]
        test_new = [(img, class_map[lab]) for img, lab in test_ds if lab in new_classes]

        old_loader = torch.utils.data.DataLoader(train_old, batch_size=BATCH_SIZE, shuffle=False)
        new_loader = torch.utils.data.DataLoader(train_new, batch_size=BATCH_SIZE, shuffle=False)
        test_old_loader = torch.utils.data.DataLoader(test_old, batch_size=BATCH_SIZE, shuffle=False)
        test_new_loader = torch.utils.data.DataLoader(test_new, batch_size=BATCH_SIZE, shuffle=False)

        print('Extracting features...')
        t0 = time.time()
        feats_old, labels_old = extract_features(backbone, old_loader, device)
        feats_new, labels_new = extract_features(backbone, new_loader, device)
        test_feats_old, test_labels_old = extract_features(backbone, test_old_loader, device)
        test_feats_new, test_labels_new = extract_features(backbone, test_new_loader, device)
        print(f'Features extracted in {time.time()-t0:.1f}s: old={feats_old.shape}, new={feats_new.shape}')

        old_acc_b, new_acc_b, n_mod = run_baseline(feats_old, labels_old, feats_new, labels_new, class_map)
        old_acc_c, new_acc_c, _ = run_control(feats_old, labels_old, feats_new, labels_new, class_map)
        old_acc_l, new_acc_l, w, s, r, acts = run_ledger(test_feats_old, test_labels_old, test_feats_new, test_labels_new, class_map)

        all_results['baseline'].append({'old_acc': old_acc_b, 'new_acc': new_acc_b, 'modules_added': n_mod})
        all_results['control'].append({'old_acc': old_acc_c, 'new_acc': new_acc_c, 'modules_added': 0})
        all_results['ledger'].append({'old_acc': old_acc_l, 'new_acc': new_acc_l,
                                       'written': w, 'shared': s, 'rolled': r, 'actions': acts})

        print(f'Baseline: old={old_acc_b:.4f} new={new_acc_b:.4f}')
        print(f'Control:  old={old_acc_c:.4f} new={new_acc_c:.4f}')
        print(f'LEDGER:   old={old_acc_l:.4f} new={new_acc_l:.4f} w={w} s={s} r={r}')

    def summarize(arr, keys):
        out = {}
        for k in keys:
            vals = [x[k] for x in arr if k in x]
            out[f'{k}_mean'] = float(np.mean(vals)) if vals else 0.0
            out[f'{k}_std'] = float(np.std(vals)) if vals else 0.0
        return out

    summary = {
        'baseline': summarize(all_results['baseline'], ['old_acc', 'new_acc', 'modules_added']),
        'control': summarize(all_results['control'], ['old_acc', 'new_acc']),
        'ledger': summarize(all_results['ledger'], ['old_acc', 'new_acc', 'written', 'shared', 'rolled'])
    }

    b_mean = summary['baseline']['new_acc_mean']
    l_mean = summary['ledger']['new_acc_mean']
    output = {
        'round': 16,
        'route': '换强底座',
        'track': '稳赛道',
        'config': {'num_old': NUM_OLD, 'num_new': NUM_NEW, 'seeds': SEEDS,
                   'canary_threshold': CANARY_THRESHOLD, 'conflict_threshold': CONFLICT_THRESHOLD,
                   'backbone': 'resnet50_imagenet1k_v1', 'dataset': 'cifar100'},
        'summary': summary,
        'per_seed': all_results,
        'judgement': {
            'ledger_new_ratio': l_mean / b_mean if b_mean > 0 else 0,
            'ledger_old_stable': summary['ledger']['old_acc_mean'] >= 0.95,
            'pass': (l_mean / b_mean >= 0.8 if b_mean > 0 else False) and summary['ledger']['old_acc_mean'] >= 0.95
        }
    }

    out_path = os.path.join(RESULTS_DIR, 'results.json')
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(output, f, indent=2, ensure_ascii=False)
    print(f'\nResults saved to {out_path}')
    print(json.dumps(output, indent=2, ensure_ascii=False))

if __name__ == '__main__':
    main()
