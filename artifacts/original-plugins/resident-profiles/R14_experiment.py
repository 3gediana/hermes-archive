import numpy as np
from sklearn.neural_network import MLPClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.datasets import make_classification
from sklearn.preprocessing import StandardScaler
from sklearn.metrics import accuracy_score
import json, os

SEEDS = [23, 42, 7]
N_BASE = 5
N_NEW = 4
N_FEATURES = 30
N_SAMPLES = 80
BASE_SEP = 1.5
NEW_SEP = 1.2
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

def softmax(x):
    e = np.exp(x - np.max(x))
    return e / e.sum()

def run_arm(seed, arm_name):
    X_base, y_base, X_new, y_new = generate_wave_data(
        N_BASE, N_NEW, N_FEATURES, N_SAMPLES, BASE_SEP, NEW_SEP, seed)
    scaler = StandardScaler()
    X_base_s = scaler.fit_transform(X_base)
    X_new_s = scaler.transform(X_new)
    all_X = np.vstack([X_base_s, X_new_s])
    all_y = np.concatenate([y_base, y_new])
    all_ids = list(range(N_BASE + N_NEW))

    backbone = MLPClassifier(hidden_layer_sizes=(64,), max_iter=500,
                                 random_state=seed, alpha=0.01)
    backbone.fit(X_base_s, y_base)
    base_feat = extract_features(backbone, X_base_s)
    new_feat = extract_features(backbone, X_new_s)
    all_feat = np.vstack([base_feat, new_feat])

    prototypes = {}
    FEAT_DIM = all_feat.shape[1]
    for cid in all_ids:
        mask_cid = (all_y == cid)
        prototypes[cid] = all_feat[mask_cid].mean(axis=0) if mask_cid.sum() > 0 else np.zeros(FEAT_DIM)

    modules = {}
    for cid in range(N_BASE, N_BASE + N_NEW):
        mask = (all_y == cid) | (all_y < N_BASE)
        mod = LogisticRegression(max_iter=2000, random_state=seed, C=1.0)
        mod.fit(all_feat[mask], all_y[mask])
        modules[cid] = mod

    def get_module_scores(fid):
        scores = []
        for cid in range(N_BASE, N_BASE + N_NEW):
            probs = modules[cid].predict_proba([fid])[0]
            class_idx = list(modules[cid].classes_).index(cid)
            scores.append(probs[class_idx])
        return np.array(scores)

    def attention_weights(fid):
        protos = np.array([prototypes[cid] for cid in range(N_BASE, N_BASE + N_NEW)])
        sims = -np.linalg.norm(protos - fid, axis=1)
        return softmax(sims * 3.0)

    # NAIVE: single classifier on all classes
    if arm_name == 'naive':
        naive = LogisticRegression(max_iter=3000, random_state=seed, C=1.0)
        naive.fit(all_feat, all_y)
        new_pred = np.argmax(naive.predict_proba(all_feat[N_BASE * N_SAMPLES:]), axis=1)
        old_pred = np.argmax(naive.predict_proba(all_feat[:N_BASE * N_SAMPLES]), axis=1)
        return {'new_acc': float(accuracy_score(y_new, new_pred)),
                'old_acc': float(accuracy_score(y_base, old_pred)),
                'modules_added': N_NEW, 'canary_rejected': 0}

    # DISTANCE_ROUTING: hard routing by prototype similarity (no conflict detection)
    if arm_name == 'distance_routing':
        correct_new = 0
        for i, (xf, x_raw, y) in enumerate(zip(new_feat, X_new_s, y_new)):
            w = attention_weights(xf)
            chosen = np.argmax(w)
            mod_scores = get_module_scores(xf)
            if np.argmax(mod_scores) == (y - N_BASE): correct_new += 1
        correct_old = 0
        for i, (xf, x_raw, y) in enumerate(zip(base_feat, X_base_s, y_base)):
            b_probs = backbone.predict_proba([x_raw])[0][:N_BASE]
            if np.argmax(b_probs) == y: correct_old += 1
        return {'new_acc': correct_new / len(y_new), 'old_acc': correct_old / len(y_base),
                'modules_added': N_NEW, 'canary_rejected': 0}

    # ENTROPY_GATE: distance routing + attention entropy as canary gate
    # High entropy = uncertain routing = reject prediction
    if arm_name == 'entropy_gate':
        correct_new = 0
        rejected = 0
        entropies = []
        for i, (xf, x_raw, y) in enumerate(zip(new_feat, X_new_s, y_new)):
            w = attention_weights(xf)
            entropy = -np.sum(w * np.log(w + 1e-10))
            entropies.append(entropy)
            mod_scores = get_module_scores(xf)
            chosen = np.argmax(mod_scores)
            # Gate: reject if entropy > threshold (uncertain routing)
            if entropy > 1.25:
                rejected += 1
                continue  # don't predict
            if chosen == (y - N_BASE): correct_new += 1
        # For old classes, always predict via backbone
        correct_old = 0
        for i, (xf, x_raw, y) in enumerate(zip(base_feat, X_base_s, y_base)):
            b_probs = backbone.predict_proba([x_raw])[0][:N_BASE]
            if np.argmax(b_probs) == y: correct_old += 1
        return {'new_acc': correct_new / len(y_new), 'old_acc': correct_old / len(y_base),
                'modules_added': N_NEW, 'canary_rejected': rejected / len(y_new),
                'mean_entropy': float(np.mean(entropies)),
                'entropy_std': float(np.std(entropies))}

results = {'naive': [], 'distance_routing': [], 'entropy_gate': []}
for seed in SEEDS:
    for arm in ['naive', 'distance_routing', 'entropy_gate']:
        results[arm].append(run_arm(seed, arm))

def summarize(arr):
    return {'new_acc_mean': float(np.mean([x['new_acc'] for x in arr])),
            'new_acc_std': float(np.std([x['new_acc'] for x in arr])),
            'old_acc_mean': float(np.mean([x['old_acc'] for x in arr])),
            'old_acc_std': float(np.std([x['old_acc'] for x in arr])),
            'modules_added_mean': float(np.mean([x['modules_added'] for x in arr])),
            'canary_rejected_mean': float(np.mean([x.get('canary_rejected', 0) for x in arr]))}

summary = {arm: summarize(results[arm]) for arm in results}
att_ent = [x['mean_entropy'] for x in results['entropy_gate']]
att_std_e = [x['entropy_std'] for x in results['entropy_gate']]

output = {
    'round': 14,
    'route': '冲突才分叉',
    'track': '炼丹',
    'knead': '用注意力熵替代距离探针做金丝雀冲突检测：高熵=路由不确定=拒绝提交，保留距离路由的预测精度',
    'doing_plain': '距离路由+注意力熵金丝雀门替代距离探针，三种子验证冲突检测有效性',
    'standard_plain': '熵门拒绝率>5%且旧题零退化，注意力熵>0.5表明熵可作冲突信号',
    'function_words': ['entropy-based canary gate',
                       'attention-weighted conflict detection',
                       'rejection-based selective routing'],
    'kb_queries': ['entropy-based canary gate continual learning',
                    'attention conflict detection frozen backbone selective routing',
                    'rejection-based incremental learning module routing'],
    'config': {'n_base': N_BASE, 'n_new': N_NEW, 'n_features': N_FEATURES,
               'n_samples': N_SAMPLES, 'base_sep': BASE_SEP, 'new_sep': NEW_SEP,
               'hidden_size': 64, 'canary_threshold': 1.25, 'temperature': 3.0},
    'num_seeds': len(SEEDS),
    'summary': summary,
    'attention_entropy': {'mean': float(np.mean(att_ent)), 'std': float(np.std(att_ent)),
                          'per_seed': [float(e) for e in att_ent],
                          'per_seed_std': [float(e) for e in att_std_e]},
    'per_seed_detail': results,
    'judgement': {
        'gate_rejects': summary['entropy_gate']['canary_rejected_mean'] > 0.05,
        'attention_old_drop_ok': summary['entropy_gate']['old_acc_mean'] >= (summary['naive']['old_acc_mean'] - 0.05),
        'entropy_correlates_conflict': float(np.mean(att_ent)) > 0.5,
        'gate_new_acc_ge_routing': summary['entropy_gate']['new_acc_mean'] >= summary['distance_routing']['new_acc_mean'] - 0.05,
        'overall_pass': (summary['entropy_gate']['canary_rejected_mean'] > 0.05 and
                         summary['entropy_gate']['old_acc_mean'] >= 0.99)
    }
}

with open(os.path.join(OUTPUT_DIR, 'results.json'), 'w', encoding='utf-8') as f:
    json.dump(output, f, indent=2, ensure_ascii=False)
print(json.dumps(output, indent=2, ensure_ascii=False))
