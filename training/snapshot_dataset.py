"""检测快照：图片读 data 原图，标签读本 run 的 labels/train 或 labels/val（支持双验证子集与过采样列表）。"""
from pathlib import Path

from ultralytics.data import YOLODataset
from ultralytics.data.build import build_yolo_dataset
from ultralytics.models.yolo.detect import DetectionValidator

SNAPSHOT_VAL_LISTS = ('val_list.txt', 'old_val_list.txt', 'baseline_val_list.txt', 'new_val_list.txt')
SNAPSHOT_LISTS = ('train_list.txt',) + SNAPSHOT_VAL_LISTS


class SnapshotDataset(YOLODataset):
    def __init__(self, *args, label_dir, cache_path=None, **kwargs):
        self.label_dir = Path(label_dir)
        self.cache_path = Path(cache_path) if cache_path is not None else self.label_dir.with_suffix('.cache')
        super().__init__(*args, **kwargs)

    def get_labels(self):
        self.label_files = [str(self.label_dir / (Path(p).stem + '.txt')) for p in self.im_files]
        for path in self.label_files:
            if not Path(path).is_file():
                raise FileNotFoundError('快照标签缺失：' + path)
        labels = self.cache_labels(self.cache_path)['labels']
        if not labels:
            raise ValueError('快照没有可读取的图片和标签')
        self.im_files = [row['im_file'] for row in labels]
        return labels


def build_snapshot_dataset(cfg, img_path, batch, data, mode='train', rect=False, stride=32):
    path = Path(img_path)
    if path.name not in SNAPSHOT_LISTS:
        return build_yolo_dataset(cfg, img_path, batch, data, mode=mode, rect=rect, stride=stride)
    if path.name == 'train_list.txt':
        split = 'train'
        cache_path = path.parent / 'labels' / 'train.cache'
    else:
        split = 'val'
        cache_name = 'val.cache' if path.name == 'val_list.txt' else (path.stem + '.cache')
        cache_path = path.parent / 'labels' / cache_name
    return SnapshotDataset(
        img_path=img_path, label_dir=path.parent / 'labels' / split,
        cache_path=cache_path,
        imgsz=cfg.imgsz, batch_size=batch, augment=mode == 'train', hyp=cfg,
        rect=cfg.rect or rect, cache=cfg.cache or None, single_cls=cfg.single_cls,
        stride=stride, pad=0.0 if mode == 'train' else 0.5, prefix=f'{mode}: ',
        task=cfg.task, classes=cfg.classes, data=data,
        fraction=cfg.fraction if mode == 'train' else 1.0)


class SnapshotValidator(DetectionValidator):
    def build_dataset(self, img_path, mode='val', batch=None):
        return build_snapshot_dataset(self.args, img_path, batch, self.data,
                                      mode=mode, stride=self.stride)
