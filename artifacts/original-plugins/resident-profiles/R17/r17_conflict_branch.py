import os, json, numpy as np
from sklearn.neural_network import MLPClassifier
from sklearn.datasets import make_classification
from sklearn.preprocessing import StandardScaler
from sklearn.metrics import accuracy_score

SEEDS = [23, 42, 123]
N_BASE = 5
N_NEW = 5
N_FEATURES = 30
N_SAMPLES = 80
BASE_SEP = 1.5
NEW_SEP = 1.2
CONFLICT_THRESHOLD = 3.5
OUTPUT_DIR = '<DATA_ROOT>'
os.makedirs(OUTPUT_DIR, exist_ok=True)

def generate_wave_data(n_base, n_new, n_features, n_samples, base_sep, new_sep, seed):
    np.random.seed(seed)
    X_base, y_base = make_classification(
        n_samples=n_base * n_samples, n_features=n_features,
        n_informative=n_features, n_redundant=0, n_clusters_per_class=1,
        n_classes=n_base, class_sep=base_sep, random_state=seed)
    X_new_list, y_new_list = [], []
    for i in range(n_new):
        Xi, yi = make_classification(
            n_samples=n_samples * 2, n_features=n_features,
            n_informative=n_features, n_redundant=0, n_clusters_per_class=1,
            n_classes=2, class_sep=new_sep, random_state=seed + 100 + i,
            weights=[0.5, 0.5])
        mask = (yi == 0)
        Xi = Xi[mask]; yi = np.full(mask.sum(), n_base + i)
        X_new_list.append(Xi); y_new_list.append(yi)
    X_new = np.vstack(X_new_list); y_new = np.concatenate(y_new_list)
    return X_base, y_base, X_new, y_new

def extract_features(mlp, X):
    act = X
    for w, b in zip(mlp.coefs_[:-1], mlp.intercepts_[:-1]):
        z = act @ w + b
        act = np.maximum(0, z)
    return act

def build_prototypes(features, labels, class_ids):
    prototypes = {}
    for cid in class_ids:
        mask = (labels == cid)
        prototypes[cid] = features[mask].mean(axis=0) if mask.sum() > 0 else np.zeros(features.shape[1])
    return prototypes

def compute_conflict(new_proto, old_prototypes):
    old_arr = np.array(list(old_prototypes.values()))
    dists = np.linalg.norm(old_arr - new_proto, axis=1)
    return float(dists.min()), int(dists.argmin())

def classify_by_prototypes(features, prototypes):
    proto_arr = np.array(list(prototypes.values()))
    proto_ids = np.array(list(prototypes.keys()))
    preds = []
    for f in features:
        dists = np.linalg.norm(proto_arr - f, axis=1)
        preds.append(int(proto_ids[np.argmin(dists)]))
    return np.array(preds)

def run_arm(seed, arm_name):
    X_base, y_base, X_new, y_new = generate_wave_data(
        N_BASE, N_NEW, N_FEATURES, N_SAMPLES, BASE_SEP, NEW_SEP, seed)
    scaler = StandardScaler()
    X_base_s = scaler.fit_transform(X_base)
    X_new_s = scaler.transform(X_new)

    backbone = MLPClassifier(hidden_layer_sizes=(64,), max_iter=500,
                                 random_state=seed, alpha=0.01)
    backbone.fit(X_base_s, y_base)
    base_feat = extract_features(backbone, X_base_s)
    new_feat = extract_features(backbone, X_new_s)

    old_prototypes = build_prototypes(base_feat, y_base, range(N_BASE))
    new_prototypes = {}
    for i in range(N_NEW):
        mask = (y_new == N_BASE + i)
        new_prototypes[i] = new_feat[mask].mean(axis=0) if mask.sum() > 0 else np.zeros(N_FEATURES)

    if arm_name == 'baseline':
        all_prototypes = dict(old_prototypes)
        for i in range(N_NEW):
            all_prototypes[N_BASE + i] = new_prototypes[i]
        old_pred = classify_by_prototypes(base_feat, old_prototypes)
        new_pred = classify_by_prototypes(new_feat, all_prototypes)
        return {'new_acc': float(accuracy_score(y_new, new_pred)),
                'old_acc': float(accuracy_score(y_base, old_pred)),
                'modules_added': N_NEW}

    if arm_name == 'control':
        old_pred = classify_by_prototypes(base_feat, old_prototypes)
        new_pred = classify_by_prototypes(new_feat, old_prototypes)
        return {'new_acc': float(accuracy_score(y_new, new_pred)),
                'old_acc': float(accuracy_score(y_base, old_pred)),
                'modules_added': 0}

    if arm_name == 'conflict_driven':
        all_prototypes = dict(old_prototypes)
        modules_added = 0
        conflict_dists = []
        shared_count = 0
        for i in range(N_NEW):
            conflict_dist, nearest_old = compute_conflict(new_prototypes[i], old_prototypes)
            conflict_dists.append(conflict_dist)
            if conflict_dist >= CONFLICT_THRESHOLD:
                all_prototypes[N_BASE + i] = new_prototypes[i]
                modules_added += 1
            else:
                shared_count += 1
        old_pred = classify_by_prototypes(base_feat, old_prototypes)
        new_pred = classify_by_prototypes(new_feat, all_prototypes)
        return {'new_acc': float(accuracy_score(y_new, new_pred)),
                'old_acc': float(accuracy_score(y_base, old_pred)),
                'modules_added': modules_added,
                'shared_count': shared_count,
                'conflict_distances': conflict_dists}

results = {'baseline': [], 'control': [], 'conflict_driven': []}
for seed in SEEDS:
    for arm in ['baseline', 'control', 'conflict_driven']:
        results[arm].append(run_arm(seed, arm))

def summarize(arr):
    return {'new_acc_mean': float(np.mean([x['new_acc'] for x in arr])),
            'new_acc_std': float(np.std([x['new_acc'] for x in arr])),
            'old_acc_mean': float(np.mean([x['old_acc'] for x in arr])),
            'old_acc_std': float(np.std([x['old_acc'] for x in arr])),
            'modules_added_mean': float(np.mean([x['modules_added'] for x in arr]))}

summary = {arm: summarize(results[arm]) for arm in results}

all_conflict_driven_dists = [d for r in results['conflict_driven'] for d in r.get('conflict_distances', [])]
all_shared = [r.get('shared_count', 0) for r in results['conflict_driven']]

output = {
    'round': 17,
    'route': '冲突才分叉',
    'track': '炼丹',
    'knead': '冲突检测阈值决定模块增长：低冲突共享旁路，高冲突才建新分支，对比逐类新增模块基线与纯路由对照',
    'doing_plain': '测试冲突才分叉：新类先测与旧原型距离，低冲突共享模块、高冲突才建分支，3seed三策略对照',
    'standard_plain': '冲突驱动分支的新题精度不低于基线80%且模块数显著少于基线，旧题零退化即达标',
    'function_words': ['conflict-driven module growth',
                       'selective branching on knowledge conflict',
                       'shared bypass for compatible new knowledge'],
    'kb_queries': ['conflict-driven incremental learning module branching',
                   'selective memory allocation continual learning',
                   'knowledge conflict detection module growth'],
    'config': {'n_base': N_BASE, 'n_new': N_NEW, 'n_features': N_FEATURES,
               'n_samples': N_SAMPLES, 'base_sep': BASE_SEP, 'new_sep': NEW_SEP,
               'hidden_size': 64, 'conflict_threshold': CONFLICT_THRESHOLD},
    'num_seeds': len(SEEDS),
    'summary': summary,
    'per_seed_detail': results,
    'conflict_analysis': {
        'all_conflict_distances': all_conflict_driven_dists,
        'mean_conflict_dist': float(np.mean(all_conflict_driven_dists)),
        'std_conflict_dist': float(np.std(all_conflict_driven_dists)),
        'shared_counts_per_seed': all_shared,
        'total_shared': sum(all_shared),
        'total_branched': sum(r['modules_added'] for r in results['conflict_driven']),
        'threshold': CONFLICT_THRESHOLD
    },
    'judgement': {
        'conflict_driven_new_acc_ratio': summary['conflict_driven']['new_acc_mean'] / summary['baseline']['new_acc_mean'] if summary['baseline']['new_acc_mean'] > 0 else 0,
        'conflict_driven_modules_savings': 1 - summary['conflict_driven']['modules_added_mean'] / summary['baseline']['modules_added_mean'] if summary['baseline']['modules_added_mean'] > 0 else 0,
        'old_acc_stable': summary['conflict_driven']['old_acc_mean'] >= 0.95,
        'has_shared': any(s > 0 for s in all_shared),
        'has_branched': any(r['modules_added'] > 0 for r in results['conflict_driven']),
        'pass': (summary['conflict_driven']['new_acc_mean'] / summary['baseline']['new_acc_mean'] >= 0.8 if summary['baseline']['new_acc_mean'] > 0 else False)
                and summary['conflict_driven']['old_acc_mean'] >= 0.95
                and any(s > 0 for s in all_shared)
    }
}

with open(os.path.join(OUTPUT_DIR, 'results.json'), 'w', encoding='utf-8') as f:
    json.dump(output, f, indent=2, ensure_ascii=False)
print(json.dumps(output, indent=2, ensure_ascii=False))
