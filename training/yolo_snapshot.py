"""Freeze explicitly selected reviewed YOLO data, preserving fixed splits, replay and dual-val."""
from pathlib import Path
from collections import Counter
import math
import shutil
import hashlib
from PIL import Image
from engine.paths import DATA, TRAIN, ROOT
from .split_plan import read_plan
from . import box_log as events, split_plan as fixed_dataset
from .records import read_csv, read_json, write_json, write_csv

MAPS = {'m1':{0:0,1:1,4:2},'m2':{2:0,3:1},'m3':{5:0,6:1},'m4':{7:0,9:1}}
NAMES = {'m1':['info','choice','fill'],'m2':['num','option'],'m3':['block','number'],'m4':['sub_no','blank']}

# M3按已审val更新名单，配套元数据锁定本次数量与指纹；m1/m2沿用原基线。
VALIDATION_BASELINES = {'m1': ('m1_20261023_164732_全学科累计140页每科最终候选', 147), 'm2': ('m2_20261023_181744_全学科首轮120裁图微调', 115), 'm3': ('data/m3/validation_baseline.csv', None)}

# 双模训练策略与防遗忘默认超参（纯 Python 常量，不触发 torch/ultralytics 导入）
TRAIN_MODES = ('finetune', 'coco_retrain')
DEFAULT_TRAIN_MODE = 'finetune'
TASK_PRETRAINED = {
    'm1': 'yolo11n.pt',
    'm2': 'yolo11s.pt',
    'm3': 'yolo11s.pt',
    'm4': 'yolo11s.pt',
}
TASK_BASE_DEFAULTS = {
    'm1': {'model': 'yolo11n.pt', 'batch_gpu': 8, 'batch_cpu': 2, 'fliplr': 0.5, 'full_epochs': 50},
    'm2': {'model': 'yolo11s.pt', 'batch_gpu': 4, 'batch_cpu': 2, 'fliplr': 0.0, 'full_epochs': 50},
    'm3': {'model': 'yolo11s.pt', 'batch_gpu': 4, 'batch_cpu': 2, 'fliplr': 0.0, 'full_epochs': 50},
    'm4': {'model': 'yolo11s.pt', 'batch_gpu': 8, 'batch_cpu': 2, 'fliplr': 0.0, 'full_epochs': 60},
}

LARGE_HISTORY_OLD_TRAIN_MIN = 80
LARGE_HISTORY_REVIEWED_MIN = 100
MAX_NEW_SAMPLE_REPEAT = 5
HARD_MAX_NEW_SAMPLE_REPEAT = 8
DEFAULT_REPLAY_RATIO = 3.0
DEFAULT_REPLAY_MIN_OLD = 200

SMALL_DATA_FINETUNE_LR0 = 5e-5
SMALL_DATA_FINETUNE_FREEZE = 10
SMALL_DATA_FINETUNE_EPOCHS = 25
SMALL_DATA_FINETUNE_PATIENCE = 8

REPLAY_FINETUNE_LR0 = 8e-5
REPLAY_FINETUNE_FREEZE = 0
REPLAY_FINETUNE_EPOCHS = 35
REPLAY_FINETUNE_PATIENCE = 10

COCO_RETRAIN_LR0 = 2e-4
COCO_RETRAIN_FREEZE = 0
COCO_RETRAIN_PATIENCE = 15

FINETUNE_AUGMENT = {
    'scale': 0.0,
    'translate': 0.0,
    'degrees': 0.0,
    'flipud': 0.0,
    'mosaic': 0.0,
    'erasing': 0.0,
}
COCO_RETRAIN_AUGMENT = {
    'scale': 0.15,
    'translate': 0.05,
    'degrees': 2.0,
    'flipud': 0.0,
    'mosaic': 0.0,
    'erasing': 0.0,
}


def normalize_train_mode(train_mode):
    mode = str(train_mode or DEFAULT_TRAIN_MODE).strip().lower()
    if mode not in TRAIN_MODES:
        raise ValueError(f"不支持的训练模式：{train_mode}，可选 {' / '.join(TRAIN_MODES)}")
    return mode


def _auto_new_sample_repeat(old_train_count, new_train_count):
    if old_train_count <= 0 or new_train_count <= 0:
        return 1
    if old_train_count <= new_train_count * 2:
        return 1
    raw = int(round(math.sqrt(old_train_count / max(1, new_train_count))))
    return max(2, min(MAX_NEW_SAMPLE_REPEAT, raw))


def resolve_yolo_strategy(
    task,
    *,
    train_mode=None,
    current_weight=None,
    pretrained_weight=None,
    total_reviewed=0,
    old_train_count=0,
    new_train_count=0,
    epochs=None,
    lr0=None,
    freeze=None,
    patience=None,
    scale=None,
    translate=None,
    degrees=None,
    fliplr=None,
    warmup=None,
    warmup_bias_lr=None,
    replay_enabled=None,
    replay_ratio=None,
    replay_min_old=None,
    replay_max_old=None,
    new_sample_repeat=None,
):
    """解析 YOLO 双模训练策略、防遗忘超参、回放采样与冷启动回退元数据。"""
    if task not in TASK_BASE_DEFAULTS:
        raise ValueError(f'不支持的 YOLO 模块：{task}')
    requested_mode = normalize_train_mode(train_mode)
    base_cfg = TASK_BASE_DEFAULTS[task]

    cur_path = Path(current_weight) if current_weight else None
    pre_path = Path(pretrained_weight) if pretrained_weight else None
    has_current = bool(cur_path and cur_path.is_file())
    has_pretrained = bool(pre_path and pre_path.is_file())

    old_n = max(0, int(old_train_count or 0))
    new_n = max(0, int(new_train_count or 0))
    tot_n = max(old_n + new_n, int(total_reviewed or 0))

    cold_start_fallback = False
    fallback_reason = ''
    fallback_message = ''

    if requested_mode == 'coco_retrain':
        effective_mode = 'coco_retrain'
        regime = 'coco_retrain'
        initial_model = str(pre_path) if pre_path else ''
    elif has_current:
        effective_mode = 'finetune'
        initial_model = str(cur_path)
        if old_n >= LARGE_HISTORY_OLD_TRAIN_MIN and new_n > 0:
            regime = 'replay_finetune'
        elif old_n >= LARGE_HISTORY_OLD_TRAIN_MIN and new_n == 0:
            regime = 'history_finetune'
        else:
            regime = 'small_data_finetune'
    else:
        effective_mode = 'coco_retrain'
        regime = 'cold_start_coco'
        cold_start_fallback = True
        fallback_reason = 'missing_current_weight'
        fallback_message = f'未找到 {task.upper()} 当前线上权重，已自动回退为从 COCO 预训练底座（{base_cfg["model"]}）全量首训'
        initial_model = str(pre_path) if pre_path else ''

    if regime == 'small_data_finetune':
        def_epochs = SMALL_DATA_FINETUNE_EPOCHS
        def_patience = SMALL_DATA_FINETUNE_PATIENCE
        def_lr0 = SMALL_DATA_FINETUNE_LR0
        def_freeze = SMALL_DATA_FINETUNE_FREEZE
        def_warmup = 2.0
        def_warmup_bias_lr = SMALL_DATA_FINETUNE_LR0
        aug = dict(FINETUNE_AUGMENT)
        def_replay_enabled = False
        def_new_repeat = 1
    elif regime == 'replay_finetune':
        def_epochs = REPLAY_FINETUNE_EPOCHS
        def_patience = REPLAY_FINETUNE_PATIENCE
        def_lr0 = REPLAY_FINETUNE_LR0
        def_freeze = REPLAY_FINETUNE_FREEZE
        def_warmup = 2.0
        def_warmup_bias_lr = REPLAY_FINETUNE_LR0
        aug = dict(FINETUNE_AUGMENT)
        def_replay_enabled = True
        def_new_repeat = _auto_new_sample_repeat(old_n, new_n)
    elif regime == 'history_finetune':
        def_epochs = REPLAY_FINETUNE_EPOCHS
        def_patience = REPLAY_FINETUNE_PATIENCE
        def_lr0 = REPLAY_FINETUNE_LR0
        def_freeze = REPLAY_FINETUNE_FREEZE
        def_warmup = 2.0
        def_warmup_bias_lr = REPLAY_FINETUNE_LR0
        aug = dict(FINETUNE_AUGMENT)
        def_replay_enabled = False
        def_new_repeat = 1
    else:
        # coco_retrain or cold_start_coco
        def_epochs = base_cfg['full_epochs']
        def_patience = COCO_RETRAIN_PATIENCE
        def_lr0 = COCO_RETRAIN_LR0
        def_freeze = COCO_RETRAIN_FREEZE
        def_warmup = 3.0
        def_warmup_bias_lr = COCO_RETRAIN_LR0
        aug = dict(COCO_RETRAIN_AUGMENT)
        def_replay_enabled = False
        def_new_repeat = 1

    eff_epochs = max(1, int(def_epochs if epochs is None else epochs))
    if patience is None:
        eff_patience = min(def_patience, max(3, eff_epochs)) if eff_epochs < def_patience else def_patience
    else:
        eff_patience = max(0, int(patience))
    eff_lr0 = float(def_lr0 if lr0 is None else lr0)
    eff_freeze = max(0, int(def_freeze if freeze is None else freeze))
    eff_warmup = max(0.0, float(def_warmup if warmup is None else warmup))
    eff_warmup_bias_lr = float(def_warmup_bias_lr if warmup_bias_lr is None else warmup_bias_lr)
    eff_scale = max(0.0, float(aug['scale'] if scale is None else scale))
    eff_translate = max(0.0, float(aug['translate'] if translate is None else translate))
    eff_degrees = max(0.0, float(aug['degrees'] if degrees is None else degrees))
    eff_fliplr = float(base_cfg['fliplr'] if fliplr is None else fliplr)

    eff_replay_enabled = def_replay_enabled if replay_enabled is None else bool(replay_enabled)
    eff_replay_ratio = DEFAULT_REPLAY_RATIO if replay_ratio is None else max(0.0, float(replay_ratio))
    eff_replay_min_old = DEFAULT_REPLAY_MIN_OLD if replay_min_old is None else max(0, int(replay_min_old))
    eff_replay_max_old = None if replay_max_old is None else max(0, int(replay_max_old))
    if new_sample_repeat is None:
        eff_new_repeat = def_new_repeat if (eff_replay_enabled or regime != 'replay_finetune') else 1
    else:
        eff_new_repeat = max(1, min(HARD_MAX_NEW_SAMPLE_REPEAT, int(new_sample_repeat)))

    if regime == 'small_data_finetune':
        summary = f'小样本防遗忘微调（current.pt · lr0={eff_lr0:g} · freeze={eff_freeze} · {eff_epochs} 轮）'
    elif regime == 'replay_finetune':
        summary = (
            f'历史回放防遗忘微调（current.pt · lr0={eff_lr0:g} · freeze={eff_freeze} · '
            f'新样本×{eff_new_repeat} · 回放比 {eff_replay_ratio:g}:1 · {eff_epochs} 轮）'
        )
    elif regime == 'history_finetune':
        summary = f'全历史库温和微调（current.pt · lr0={eff_lr0:g} · freeze={eff_freeze} · {eff_epochs} 轮）'
    elif regime == 'cold_start_coco':
        summary = (
            f'冷启动回退全量首训（{base_cfg["model"]} · lr0={eff_lr0:g} · '
            f'几何增强 scale={eff_scale}/translate={eff_translate}/deg={eff_degrees}° · flipud=0 · {eff_epochs} 轮）'
        )
    else:
        summary = (
            f'COCO 底座全量重训（{base_cfg["model"]} · lr0={eff_lr0:g} · '
            f'几何增强 scale={eff_scale}/translate={eff_translate}/deg={eff_degrees}° · flipud=0 · {eff_epochs} 轮）'
        )

    return {
        'task': task,
        'requested_train_mode': requested_mode,
        'effective_train_mode': effective_mode,
        'regime': regime,
        'cold_start_fallback': cold_start_fallback,
        'fallback_reason': fallback_reason,
        'fallback_message': fallback_message,
        'initial_model': initial_model,
        'pretrained_name': base_cfg['model'],
        'has_current_weight': has_current,
        'has_pretrained_weight': has_pretrained,
        'total_reviewed': tot_n,
        'hyperparams': {
            'optimizer': 'AdamW',
            'epochs': eff_epochs,
            'patience': eff_patience,
            'lr0': eff_lr0,
            'lrf': 0.01,
            'freeze': eff_freeze,
            'warmup': eff_warmup,
            'warmup_bias_lr': eff_warmup_bias_lr,
            'scale': eff_scale,
            'translate': eff_translate,
            'degrees': eff_degrees,
            'fliplr': eff_fliplr,
            'flipud': 0.0,
            'mosaic': 0.0,
            'erasing': 0.0,
        },
        'sampling': {
            'replay_enabled': eff_replay_enabled,
            'replay_ratio': eff_replay_ratio,
            'replay_min_old': eff_replay_min_old,
            'replay_max_old': eff_replay_max_old,
            'new_sample_repeat': eff_new_repeat,
            'old_train_available': old_n,
            'new_train_available': new_n,
        },
        'summary': summary,
    }


def recommend_training_strategy(
    task,
    reviewed_count,
    current_exists,
    *,
    old_count=None,
    new_count=None,
    pretrained_exists=True,
):
    """为前端训练台（#viewTrain）与 CLI 生成清晰的策略说明、默认推荐与参数预设。"""
    rev = max(0, int(reviewed_count or 0))
    if task not in TASK_BASE_DEFAULTS:
        return {
            'task': task,
            'default_mode': 'finetune',
            'recommended_mode': 'finetune',
            'recommended_regime': 'cnn_finetune',
            'headline': '涂卡 CNN 微调训练',
            'reason': '涂卡模型基于当前 CNN 权重继续微调，保持既有选项识别准确率。',
            'modes': {
                'finetune': {
                    'label': '防遗忘微调（默认）',
                    'badge': '默认推荐',
                    'available': bool(current_exists),
                    'will_fallback_to_coco': False,
                    'summary': '从当前涂卡 CNN 权重起步微调',
                    'presets': {'epochs': 40, 'lr0': 0.0005, 'freeze': 0, 'patience': 15},
                    'when_to_use': '补充新的涂卡已审样本后微调识别准确率。',
                },
            },
        }

    base_cfg = TASK_BASE_DEFAULTS[task]
    old_n = max(0, int(old_count)) if old_count is not None else 0
    new_n = max(0, int(new_count)) if new_count is not None else max(0, rev - old_n)
    est_old_train = int(round(old_n * 0.85))
    est_new_train = max(0, int(round(new_n * 0.85)))

    ft_probe = resolve_yolo_strategy(
        task,
        train_mode='finetune',
        current_weight=Path(__file__) if current_exists else None,
        pretrained_weight=Path(__file__) if pretrained_exists else None,
        total_reviewed=rev,
        old_train_count=est_old_train,
        new_train_count=est_new_train,
    )
    coco_probe = resolve_yolo_strategy(
        task,
        train_mode='coco_retrain',
        current_weight=Path(__file__) if current_exists else None,
        pretrained_weight=Path(__file__) if pretrained_exists else None,
        total_reviewed=rev,
        old_train_count=est_old_train,
        new_train_count=est_new_train,
    )

    if not current_exists:
        rec_mode = 'coco_retrain'
        rec_regime = 'cold_start_coco'
        headline = f'推荐：COCO 底座首训（尚无 {task.upper()} 线上权重）'
        reason = (
            f'当前未部署 {task.upper()} 线上权重；默认微调也会自动安全回退到 {base_cfg["model"]} 首训，'
            f'建议准备至少 100 张已审样本以获得稳定检测效果（当前已审 {rev} 张）。'
        )
    elif est_old_train >= LARGE_HISTORY_OLD_TRAIN_MIN and new_n > 0:
        rec_mode = 'finetune'
        rec_regime = 'replay_finetune'
        headline = '推荐：防遗忘微调（老数据回放 + 新样本加权）'
        reason = (
            f'检测到本机已有大量历史已审样本（约 {old_n} 张）及新增样本（约 {new_n} 张）；'
            '默认微调将自动启用 Experience Replay 与新样本适度过采样，既吸收新卷又防止老版式退化。'
        )
    else:
        rec_mode = 'finetune'
        rec_regime = ft_probe['regime']
        headline = '推荐：防遗忘快速微调（低学习率 + 冻结主干）'
        reason = (
            f'当前已有 {task.upper()} 线上权重且本地历史库较小（已审 {rev} 张）；'
            '默认从 current.pt 起步并启用低学习率、主干冻结与较短早停，避免灾难性遗忘。'
        )

    coco_warning = ''
    if rev < LARGE_HISTORY_REVIEWED_MIN:
        coco_warning = (
            f'当前仅 {rev} 张已审样本（建议 ≥ {LARGE_HISTORY_REVIEWED_MIN} 张）；'
            '小样本下从 COCO 重训容易欠拟合或丢失历史能力，日常加新卷请优先使用默认微调。'
        )

    return {
        'task': task,
        'default_mode': DEFAULT_TRAIN_MODE,
        'recommended_mode': rec_mode,
        'recommended_regime': rec_regime,
        'headline': headline,
        'reason': reason,
        'modes': {
            'finetune': {
                'label': '防遗忘微调（默认）',
                'badge': '默认推荐' if current_exists else '自动回退首训',
                'available': bool(current_exists or pretrained_exists),
                'will_fallback_to_coco': not current_exists,
                'summary': ft_probe['summary'],
                'presets': dict(ft_probe['hyperparams']),
                'sampling': dict(ft_probe['sampling']),
                'when_to_use': '日常增量加新卷、家里或无全量历史库的电脑微调；启动快、省算力且保护既有版式不退化。',
            },
            'coco_retrain': {
                'label': '从 COCO 底座全量重训（高级）',
                'badge': '首次训练推荐' if not current_exists else ('数据偏少慎选' if coco_warning else '可选'),
                'available': bool(pretrained_exists),
                'warning': coco_warning,
                'summary': coco_probe['summary'],
                'presets': dict(coco_probe['hyperparams']),
                'sampling': dict(coco_probe['sampling']),
                'when_to_use': '本机拥有全量历史库、首次从零训练（如 M4）、大幅修改标注口径或微调卡在局部极小值时按需开启。',
            },
        },
    }


def deterministic_group_split(group, val_ratio=0.15):
    h = int(hashlib.sha256(str(group).encode('utf-8')).hexdigest()[:8], 16) / 0xFFFFFFFF
    return 'val' if h < float(val_ratio) else 'train'


def load_baseline_val_names(task, data_root=None, root_dir=None):
    """安全读取固定历史验证基线名单；无登记时返回空集合而不抛错。"""
    base_data = Path(data_root) if data_root is not None else DATA
    base_root = Path(root_dir) if root_dir is not None else ROOT
    task_dir = base_data / task

    json_path = task_dir / 'validation_baseline.json'
    if json_path.is_file():
        try:
            meta = read_json(json_path, {}) or {}
            names = meta.get('names')
            if isinstance(names, list) and names:
                return {str(n).strip() for n in names if str(n).strip()}
        except (ValueError, OSError):
            pass

    csv_path = task_dir / 'validation_baseline.csv'
    if csv_path.is_file():
        try:
            rows = read_csv(csv_path)
            names = {str(r.get('new_name') or r.get('stem') or '').strip() for r in rows}
            names.discard('')
            if names:
                return names
        except (ValueError, OSError):
            pass

    if data_root is None and task in VALIDATION_BASELINES:
        run, _ = VALIDATION_BASELINES[task]
        folder = base_root / run if task == 'm3' else TRAIN / run / 'dataset_snapshot/images/val'
        if task == 'm3' and folder.is_file():
            try:
                return {str(r.get('new_name') or '').strip() for r in read_csv(folder) if str(r.get('new_name') or '').strip()}
            except (ValueError, OSError):
                return set()
        if task != 'm3' and folder.is_dir():
            return {p.stem for p in folder.glob('*.jpg')}

    return set()


def select_replay_old_train(old_train, target_count, task, seed=42):
    """按父页卷组与学科分层确定性抽取历史回放训练样本（绝不触碰 val 卷组）。"""
    if target_count >= len(old_train):
        return list(old_train)
    if target_count <= 0:
        return []

    by_group = {}
    for row in old_train:
        g = row.get('group') or row['new_name']
        by_group.setdefault(g, []).append(row)

    subject_buckets = {}
    for g, items in by_group.items():
        items.sort(key=lambda r: r['new_name'])
        subj = str(items[0].get('subject_original') or '').strip()
        h = hashlib.sha256(f'{task}:{seed}:{g}'.encode('utf-8')).hexdigest()
        subject_buckets.setdefault(subj, []).append((h, g, items))

    ordered_subjects = sorted(subject_buckets.keys())
    for subj in ordered_subjects:
        subject_buckets[subj].sort(key=lambda x: (x[0], x[1]))

    # 学科轮询排布，保证物理/化学/数学等既有学科都留在回放池里
    ordered_groups = []
    cursors = {subj: 0 for subj in ordered_subjects}
    while True:
        progressed = False
        for subj in ordered_subjects:
            idx = cursors[subj]
            bucket = subject_buckets[subj]
            if idx < len(bucket):
                ordered_groups.append(bucket[idx])
                cursors[subj] = idx + 1
                progressed = True
        if not progressed:
            break

    picked = []
    deferred = []
    for _, _, items in ordered_groups:
        if len(picked) >= target_count:
            break
        if len(picked) + len(items) <= target_count:
            picked.extend(items)
        else:
            deferred.append(items)

    if len(picked) < target_count:
        for items in deferred:
            need = target_count - len(picked)
            if need <= 0:
                break
            picked.extend(items[:need])

    return picked


def plan_replay_and_dual_val(
    candidates,
    task,
    *,
    val_ratio=0.15,
    train_mode=None,
    current_weight=None,
    pretrained_weight=None,
    epochs=None,
    lr0=None,
    freeze=None,
    patience=None,
    scale=None,
    translate=None,
    degrees=None,
    fliplr=None,
    warmup=None,
    warmup_bias_lr=None,
    replay_enabled=None,
    replay_ratio=None,
    replay_min_old=None,
    replay_max_old=None,
    new_sample_repeat=None,
    replay_seed=42,
):
    """统一完成防父页泄露 train/val 划分、old_val/new_val 拆分、回放混合与新样本过采样规划。"""
    items = [dict(c) for c in candidates]
    if len(items) < 2:
        raise ValueError(f'{task} 已审样本不足（当前仅 {len(items)} 张，至少需要 2 张才能划分训练/验证集）')

    for c in items:
        c['group'] = c.get('group') or c['new_name']
        c['cohort'] = 'old' if c.get('cohort') == 'old' else 'new'
        c['baseline_pinned'] = bool(c.get('baseline_pinned', False))
        if c['baseline_pinned']:
            c['cohort'] = 'old'
            c['split'] = 'val'

    # 1. 严格按父页 group 锁定 split：固定基线验证 > splits.csv 既有分组 > 新卷确定性哈希
    pinned_groups = {c['group'] for c in items if c['baseline_pinned']}
    group_split = {g: 'val' for g in pinned_groups}
    for c in items:
        g = c['group']
        if g not in group_split and c.get('split') in ('train', 'val'):
            group_split[g] = c['split']
    for c in items:
        g = c['group']
        if g not in group_split:
            group_split[g] = deterministic_group_split(g, val_ratio=val_ratio)
        c['split'] = group_split[g]

    counts = Counter(c['split'] for c in items)
    # 2. 兜底非空 train/val（优先翻动非基线整组，绝不拆散同一父页）
    if counts['val'] == 0 or counts['train'] == 0:
        unique_groups = sorted(group_split.keys())
        target_split = 'val' if counts['val'] == 0 else 'train'
        if len(unique_groups) < 2:
            items[-1]['split'] = target_split
            items[-1]['group'] = items[-1]['new_name']
        else:
            movable = [g for g in unique_groups if g not in pinned_groups]
            flip_group = movable[-1] if movable else unique_groups[-1]
            for c in items:
                if c['group'] == flip_group:
                    c['split'] = target_split
        counts = Counter(c['split'] for c in items)

    if counts['train'] == 0 or counts['val'] == 0:
        raise ValueError(f'{task} 无法构成非空的 train/val 划分（当前 {dict(counts)}）')

    # 3. 若存在 >=2 个纯新增父页组但哈希全落入 train，则整组拨出 1 组到 new_val，保障双指标可测且零泄露
    by_group_cohorts = {}
    for c in items:
        by_group_cohorts.setdefault(c['group'], set()).add(c['cohort'])
    pure_new_train_groups = sorted(
        {
            c['group']
            for c in items
            if c['split'] == 'train'
            and c['group'] not in pinned_groups
            and by_group_cohorts.get(c['group']) == {'new'}
        }
    )
    has_new_val = any(c['split'] == 'val' and c['cohort'] == 'new' for c in items)
    if not has_new_val and len(pure_new_train_groups) >= 2:
        # 选样本最少且哈希靠后的纯新组，把更多新样本留给训练
        group_sizes = Counter(c['group'] for c in items if c['group'] in pure_new_train_groups)
        flip_new_group = min(
            pure_new_train_groups,
            key=lambda g: (group_sizes[g], hashlib.sha256(f'newval:{task}:{g}'.encode('utf-8')).hexdigest()),
        )
        for c in items:
            if c['group'] == flip_new_group:
                c['split'] = 'val'

    # 4. 划分训练与双验证桶
    old_train = [c for c in items if c['split'] == 'train' and c['cohort'] == 'old']
    new_train = [c for c in items if c['split'] == 'train' and c['cohort'] == 'new']
    old_val = [c for c in items if c['split'] == 'val' and c['cohort'] == 'old']
    new_val = [c for c in items if c['split'] == 'val' and c['cohort'] == 'new']

    for c in old_train + new_train:
        c['val_bucket'] = ''
    for c in old_val:
        c['val_bucket'] = 'old_val'
    for c in new_val:
        c['val_bucket'] = 'new_val'

    strategy = resolve_yolo_strategy(
        task,
        train_mode=train_mode,
        current_weight=current_weight,
        pretrained_weight=pretrained_weight,
        total_reviewed=len(items),
        old_train_count=len(old_train),
        new_train_count=len(new_train),
        epochs=epochs,
        lr0=lr0,
        freeze=freeze,
        patience=patience,
        scale=scale,
        translate=translate,
        degrees=degrees,
        fliplr=fliplr,
        warmup=warmup,
        warmup_bias_lr=warmup_bias_lr,
        replay_enabled=replay_enabled,
        replay_ratio=replay_ratio,
        replay_min_old=replay_min_old,
        replay_max_old=replay_max_old,
        new_sample_repeat=new_sample_repeat,
    )

    samp = strategy['sampling']
    new_repeat = int(samp['new_sample_repeat'])
    if samp['replay_enabled'] and old_train and new_train:
        eff_new_slots = len(new_train) * new_repeat
        if samp['replay_max_old'] is not None:
            target_old = min(len(old_train), max(0, int(samp['replay_max_old'])))
        else:
            floor_old = min(len(old_train), int(samp['replay_min_old']))
            target_old = min(len(old_train), max(floor_old, int(round(eff_new_slots * float(samp['replay_ratio'])))))
        selected_old_train = select_replay_old_train(old_train, target_old, task, seed=replay_seed)
    else:
        selected_old_train = list(old_train)

    for c in selected_old_train:
        c['repeat'] = 1
    for c in new_train:
        c['repeat'] = new_repeat
    for c in old_val + new_val:
        c['repeat'] = 1

    selected_train = sorted(selected_old_train + new_train, key=lambda r: r['new_name'])
    selected_val = sorted(old_val + new_val, key=lambda r: r['new_name'])
    selected = selected_train + selected_val

    # 严格复核零跨页泄露
    tr_groups = {r['group'] for r in selected_train}
    va_groups = {r['group'] for r in selected_val}
    if tr_groups & va_groups:
        raise ValueError('父页卷组跨 train/val 泄露：' + ', '.join(sorted(tr_groups & va_groups)[:5]))

    train_entries = []
    for r in selected_train:
        for _ in range(int(r['repeat'])):
            train_entries.append(str(r['image']))
    val_entries = [str(r['image']) for r in selected_val]
    old_val_entries = [str(r['image']) for r in sorted(old_val, key=lambda r: r['new_name'])]
    new_val_entries = [str(r['image']) for r in sorted(new_val, key=lambda r: r['new_name'])]

    cohort_counts = {
        'old_train_total': len(old_train),
        'old_train_selected': len(selected_old_train),
        'old_train_replayed_dropped': len(old_train) - len(selected_old_train),
        'new_train': len(new_train),
        'new_train_repeat': new_repeat,
        'new_train_effective': len(new_train) * new_repeat,
        'effective_train_entries': len(train_entries),
        'old_val': len(old_val),
        'new_val': len(new_val),
    }

    return {
        'selected': selected,
        'counts': {'train': len(selected_train), 'val': len(selected_val)},
        'train_entries': train_entries,
        'val_entries': val_entries,
        'old_val_entries': old_val_entries,
        'new_val_entries': new_val_entries,
        'cohort_counts': cohort_counts,
        'strategy': strategy,
    }


def write_dual_val_files(output, task, root_dir, old_val_entries, new_val_entries):
    """写出 old_val / new_val 拆分名单及配套 data yaml，返回 dual_val 审计描述。"""
    output = Path(output)
    root_posix = Path(root_dir).resolve().as_posix()
    train_list_posix = (output / 'train_list.txt').resolve().as_posix()
    dual = {
        'has_old_val': bool(old_val_entries),
        'has_new_val': bool(new_val_entries),
        'old_val_count': len(old_val_entries),
        'new_val_count': len(new_val_entries),
        'old_val_list': '',
        'old_val_yaml': '',
        'new_val_list': '',
        'new_val_yaml': '',
    }
    for bucket, entries in (('old_val', old_val_entries), ('new_val', new_val_entries)):
        if not entries:
            continue
        list_path = output / f'{bucket}_list.txt'
        yaml_path = output / f'{bucket}.yaml'
        list_path.write_text('\n'.join(entries) + '\n', encoding='utf-8')
        yaml_text = 'path: %s\ntrain: %s\nval: %s\nnames: %s\n' % (
            root_posix,
            train_list_posix,
            list_path.resolve().as_posix(),
            str(NAMES[task]),
        )
        yaml_path.write_text(yaml_text, encoding='utf-8')
        dual[f'{bucket}_list'] = str(list_path.resolve())
        dual[f'{bucket}_yaml'] = str(yaml_path.resolve())
    return dual


def validation_names(task, plan):
    if task not in VALIDATION_BASELINES:
        raise ValueError('该模块尚未建立固定验证基线：' + task)
    run, count = VALIDATION_BASELINES[task]
    folder = ROOT / run if task == 'm3' else TRAIN / run / 'dataset_snapshot/images/val'
    if task == 'm3' and count is None:
        metadata = read_json(folder.with_suffix('.json'), {})
        count = metadata.get('count')
        if not isinstance(count, int) or count <= 0 or not folder.is_file():
            raise ValueError('M3验证名单缺少有效数量登记')
        if hashlib.sha256(folder.read_bytes()).hexdigest() != metadata.get('sha256'):
            raise ValueError('M3验证名单与登记指纹不一致')
    if task != 'm3' and not folder.is_dir():
        # 清理旧训练快照后仍使用完全相同的固定验证身份，绝不重抽。
        baseline = ROOT / 'data' / task / 'validation_baseline.json'
        metadata = read_json(baseline, {})
        names = metadata.get('names', [])
        digest = hashlib.sha256('\n'.join(names).encode()).hexdigest()
        if metadata.get('source_run') != run or metadata.get('task') != task or metadata.get('count') != count or metadata.get('names_sha256') != digest:
            raise ValueError('固定验证基线登记缺失或指纹不一致：' + str(baseline))
    else:
        names = [r['new_name'] for r in read_csv(folder)] if task == 'm3' else sorted(p.stem for p in folder.glob('*.jpg'))
    if len(names) != count or len(set(names)) != count:
        raise ValueError('固定验证基线缺失或名单变化：' + str(folder))
    if any(n not in plan or plan[n]['split'] != 'val' for n in names):
        raise ValueError('固定验证名单与splits身份不一致')
    return set(names)


def read_deferrals(path, plan, stage, task):
    deferred = {}
    for row in read_csv(path) if path else []:
        name = row['new_name']
        identity = plan.get(name)
        if name in deferred or not identity or identity['split'] != 'train' or int(row['stage']) != identity['stage']:
            raise ValueError('暂缓身份未知、重复或不一致：' + name)
        if stage is not None and identity['stage'] > stage:
            raise ValueError('暂缓名单超过本次stage：' + name)
        if not row.get('reason') or not row.get('decision'):
            raise ValueError('暂缓缺少用户决定或原因：' + name)
        st = events.load_state(task, name)
        if st['reviewed'] or st['special']:
            raise ValueError('暂缓项已审核或特殊，请更新名单：' + name)
        deferred[name] = row
    return deferred


def freeze(task, subset, output, decisions=None, check_only=False, stage=None, skip_invalid=False, defer_list=None):
    output = Path(output)
    if output.exists():
        raise FileExistsError('快照已存在：'+str(output))
    if not check_only and (output.parent/'snapshot_audit.json').exists():
        raise FileExistsError('快照审计已存在，拒绝覆盖；请另建run')
    fixed_dataset._PLAN_CACHE.pop(task, None)
    plan = read_plan(task)
    if not plan:
        raise ValueError('缺少固定splits.csv')
    if stage is None:
        raise ValueError('必须显式给 --stage；subset只约束本批审核，不能代替累计范围')
    val_names = validation_names(task, plan)
    deferred = read_deferrals(defer_list, plan, stage, task)
    requested = {r['new_name'] for r in read_csv(subset)} if subset else set()
    if task == 'm3' and not requested:
        raise ValueError('M3逐批迭代必须用--subset显式指定本轮已审名单')
    if requested-set(plan):
        raise ValueError('名单里有身份未知的图：' + ', '.join(sorted(requested-set(plan))[:5]))
    decisions = read_json(decisions,{}) if decisions else {}
    selected, excluded, clips, errors = [], [], [], []
    invalid = []
    skipped = Counter()
    # 累计训练必须已审或明确暂缓；验证名单不可随审核进度变化。
    for name, identity in plan.items():
        if identity['split'] not in ('train','val'):
            if name in requested:
                errors.append('请求包含预留或排除身份：' + name)
            continue
        if identity['split'] == 'val' and name not in val_names:
            skipped['reserved_val'] += 1
            if name in requested:
                errors.append('请求包含预留验证页：' + name)
            continue
        if identity['split'] == 'train' and identity['stage'] > stage:
            if name in requested:
                errors.append('请求包含超出 stage %d 的图：%s' % (stage, name))
            else:
                skipped['stage'] += 1
            continue
        if task == 'm3' and identity['split'] == 'train' and name not in requested:
            skipped['outside_review_batch'] += 1
            continue
        if name in deferred:
            excluded.append({'name': name, **deferred[name]})
            continue
        st = events.load_state(task,name)
        if not st['reviewed'] or st['special']:
            decision = decisions.get(name,{})
            valid = bool(decision.get('reason'))
            if identity['split'] == 'train' and st['special'] and valid and decision.get('action') == 'exclude':
                excluded.append({'name': name, **decision})
                continue
            errors.append('未审或特殊样本未明确排除：' + name)
            continue
        image = DATA/task/'images'/(name+'.jpg')
        if not image.exists():
            errors.append('图片缺失：%s' % name)
            continue
        try:
            with Image.open(image) as im:
                size = im.size
                im.verify()
            labels = []
            row_clips = []
            for i,box in enumerate(st['boxes']):
                if len(box)!=5 or not all(math.isfinite(float(v)) for v in box):
                    raise ValueError('非有限或损坏标签（第%d框）：%s' % (i, name))
                c,x,y,w,h = map(float,box)
                if c not in MAPS[task] or w<=0 or h<=0:
                    raise ValueError('非法类别或面积（类别 %g）：%s' % (c, name))
                x1,y1,x2,y2=x-w/2,y-h/2,x+w/2,y+h/2
                tx,ty=max(.01,2/size[0]),max(.01,2/size[1])
                if x1 < -tx or y1 < -ty or x2 > 1+tx or y2 > 1+ty:
                    raise ValueError('标签超出裁剪界限（第%d框）：%s' % (i, name))
                bounds = [max(0,x1),max(0,y1),min(1,x2),min(1,y2)]
                if bounds[2]<=bounds[0] or bounds[3]<=bounds[1]:
                    raise ValueError('裁剪后无面积（第%d框）：%s' % (i, name))
                if bounds != [x1,y1,x2,y2]: row_clips.append({'name':name,'index':i,'source':box,'export_bounds':bounds})
                a,b,c2,d=bounds
                labels.append([MAPS[task][int(c)],(a+c2)/2,(b+d)/2,c2-a,d-b])
        except (OSError, ValueError) as exc:
            if skip_invalid and identity['split'] == 'train':
                invalid.append({'name': name, 'error': str(exc)})
            else:
                errors.append(str(exc))
            continue
        clips.extend(row_clips)
        selected.append({'new_name':name,**identity,'labels':labels})
    if errors:
        raise ValueError('快照未执行，共 %d 项问题（按 00 规范修日志后重跑）：\n%s'
                         % (len(errors), '\n'.join(errors[:30])))
    counts=Counter(r['split'] for r in selected)
    if not counts['train'] or not counts['val']:
        raise ValueError('已审训练和固定验证均需非空')
    audit={'task':task,'counts':dict(counts),'requested':sorted(requested),
           'excluded':excluded,'clips':clips,'stage':stage,
           'validation_baseline':VALIDATION_BASELINES[task][0],
           'reserved_val':skipped['reserved_val'],
           'train_subject_counts':dict(Counter(r['subject_original'] for r in selected if r['split']=='train')),
           'skipped_unreviewed':skipped['unreviewed'],'skipped_stage':skipped['stage'],
           'skipped_invalid':invalid}
    if task == 'm3':
        audit['outside_review_batch'] = skipped['outside_review_batch']
    if check_only: return audit
    output.mkdir(parents=True, exist_ok=False)
    try:
        for split in ('train','val'):
            (output/'labels'/split).mkdir(parents=True)
        for r in selected:
            name,split=r['new_name'],r['split']
            text = ''.join('%d %.8f %.8f %.8f %.8f\n'%tuple(b) for b in r['labels'])
            (output/'labels'/split/(name+'.txt')).write_text(text,encoding='utf-8')
        val_lines = []
        for split in ('train','val'):
            names = [r['new_name'] for r in selected if r['split']==split]
            lines = [str((DATA/task/'images'/(n+'.jpg')).resolve()) for n in names]
            if split == 'val':
                val_lines = lines
            (output/(split+'_list.txt')).write_text('\n'.join(lines)+'\n',encoding='utf-8')
        fields=['new_name','split','stage','group','subject_original','cohort','val_bucket','repeat']
        csv_rows = [
            {
                'new_name': r['new_name'],
                'split': r['split'],
                'stage': r['stage'],
                'group': r['group'],
                'subject_original': r['subject_original'],
                'cohort': 'old',
                'val_bucket': 'old_val' if r['split'] == 'val' else '',
                'repeat': 1,
            }
            for r in selected
        ]
        write_csv(output/'selection.csv', csv_rows, fields)
        yaml = 'path: %s\ntrain: %s\nval: %s\nnames: %s\n' % (
            ROOT.resolve().as_posix(), (output/'train_list.txt').resolve().as_posix(),
            (output/'val_list.txt').resolve().as_posix(), str(NAMES[task]))
        (output/'data.yaml').write_text(yaml,encoding='utf-8')
        audit['dual_val'] = write_dual_val_files(output, task, ROOT, val_lines, [])
        write_json(output.parent/'snapshot_audit.json',audit)
    except Exception:
        shutil.rmtree(output, ignore_errors=True)
        raise
    return audit


def validate_training_input(task, run, data, train_root=None):
    """训练前核对本run的独立检测快照；严格校验名单、父页隔离、过采样倍数与双验证集一致性。"""
    run = Path(run).resolve()
    expected_parent = Path(train_root).resolve() if train_root is not None else TRAIN.resolve()
    if run.parent != expected_parent:
        raise ValueError('run必须在train下一级')
    snapshot = run / 'dataset_snapshot'
    if Path(data).resolve() != snapshot / 'data.yaml':
        raise ValueError('训练数据必须是本run的dataset_snapshot/data.yaml')
    audit = read_json(run/'snapshot_audit.json', {})
    if audit.get('task') != task:
        raise ValueError('缺少当前任务快照审计；不能使用旧dataset绕过准入')
    rows = read_csv(snapshot/'selection.csv')
    seen, counts, groups = set(), Counter(), {}
    expected_train_repeats = {}
    val_buckets = {'old_val': set(), 'new_val': set()}
    has_val_bucket_col = False
    for row in rows:
        name, split = row['new_name'], row['split']
        if not name or Path(name).name != name or '/' in name or '\\' in name or split not in ('train','val'):
            raise ValueError('快照身份非法')
        if name in seen:
            raise ValueError('快照图片重复：' + name)
        seen.add(name); counts[split] += 1
        group = row.get('group') or name
        if groups.setdefault(group, split) != split:
            raise ValueError('快照卷组跨分区：' + group)
        raw_rep = row.get('repeat')
        rep = int(raw_rep) if (raw_rep is not None and str(raw_rep).strip() != '') else 1
        if rep < 1 or rep > HARD_MAX_NEW_SAMPLE_REPEAT:
            raise ValueError(f'快照重复倍数越界：{name} repeat={rep}')
        if split == 'val' and rep != 1:
            raise ValueError(f'验证集样本禁止过采样重复：{name}')
        if split == 'train':
            expected_train_repeats[name] = rep
        if 'val_bucket' in row and str(row.get('val_bucket') or '').strip():
            has_val_bucket_col = True
            vb = str(row.get('val_bucket') or '').strip()
            if split != 'val' or vb not in ('old_val', 'new_val'):
                raise ValueError(f'快照 val_bucket 非法：{name} -> {vb}')
            val_buckets[vb].add(name)
    if not counts['train'] or not counts['val'] or dict(counts) != audit.get('counts'):
        raise ValueError('快照数量与审计不符')
    val_names_all = {r['new_name'] for r in rows if r['split'] == 'val'}
    for split in ('train','val'):
        lp = snapshot/(split+'_list.txt')
        if not lp.is_file():
            raise ValueError('缺少图片名单：' + str(lp))
        listed = [Path(x.strip()) for x in lp.read_text(encoding='utf-8').splitlines() if x.strip()]
        names = {r['new_name'] for r in rows if r['split'] == split}
        if split == 'val':
            if len(listed) != len(names) or {p.stem for p in listed} != names:
                raise ValueError('名单与selection.csv不一致：' + str(lp))
        else:
            actual_counts = Counter(p.stem for p in listed)
            if dict(actual_counts) != expected_train_repeats:
                raise ValueError('训练名单与selection.csv（含过采样倍数）不一致：' + str(lp))
        checked_paths = set()
        for p in listed:
            key = str(p)
            if key in checked_paths:
                continue
            checked_paths.add(key)
            if not p.is_file():
                raise ValueError('训练图缺失：' + str(p))
            copy = snapshot/'labels'/split/(p.stem+'.txt')
            if not copy.is_file():
                raise ValueError('run内标签副本缺失：' + str(copy))

    # 若存在拆分双验证集名单，严格校验其互斥性与 val 归属
    bucket_stems = {}
    for bucket in ('old_val', 'new_val'):
        bp = snapshot / f'{bucket}_list.txt'
        if not bp.is_file():
            bucket_stems[bucket] = set()
            continue
        listed = [Path(x.strip()) for x in bp.read_text(encoding='utf-8').splitlines() if x.strip()]
        stems = [p.stem for p in listed]
        if len(stems) != len(set(stems)):
            raise ValueError('双验证集名单存在重复项：' + str(bp))
        stem_set = set(stems)
        if not stem_set.issubset(val_names_all):
            raise ValueError('双验证集名单包含非val样本：' + str(bp))
        for p in listed:
            if not p.is_file():
                raise ValueError('验证图缺失：' + str(p))
            if not (snapshot / 'labels' / 'val' / (p.stem + '.txt')).is_file():
                raise ValueError('验证标签缺失：' + p.stem)
        bucket_stems[bucket] = stem_set

    if bucket_stems['old_val'] & bucket_stems['new_val']:
        raise ValueError('old_val 与 new_val 存在重叠样本')
    if has_val_bucket_col:
        for bucket in ('old_val', 'new_val'):
            if val_buckets[bucket] != bucket_stems[bucket]:
                raise ValueError(f'{bucket}_list.txt 与 selection.csv val_bucket 不一致')
    return snapshot
