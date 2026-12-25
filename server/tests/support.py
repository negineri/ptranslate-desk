"""試験で共通の準備。server/ と tools/ のモジュールを読み込めるようにする。"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for directory in ("server", "tools"):
    path = str(ROOT / directory)
    if path not in sys.path:
        sys.path.insert(0, path)
