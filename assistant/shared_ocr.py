# -*- coding: utf-8 -*-
"""全助手共用一个 RapidOCR 引擎。

原来每个 reader 各自 `RapidOCR(...)`，`shop_live` 一开就会同时加载 5~8 份
检测/识别模型，内存和线程都翻倍。这里收口成一个懒加载单例：
- 默认 1 个 intra-op 线程（可用 PAT_OCR_THREADS 调大）；
- 同一进程里所有 reader 共享，模型只加载一次；
- `sensor_worker.ENGINE` 也改成从这里取，ws_pipeline 不再额外加载一份。
"""

from __future__ import annotations

import os
import threading

_ENGINE = None
_LOCK = threading.Lock()


def get_engine():
    global _ENGINE
    if _ENGINE is not None:
        return _ENGINE
    with _LOCK:
        if _ENGINE is None:
            from rapidocr_onnxruntime import RapidOCR

            # RapidOCR 默认会吃满所有核；游戏在旁边跑时 1 线程更稳。
            threads = max(1, int(os.environ.get("PAT_OCR_THREADS") or 1))
            _ENGINE = RapidOCR(intra_op_num_threads=threads, inter_op_num_threads=1)
    return _ENGINE
