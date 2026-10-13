"""Split の単体テスト。

    python -m unittest discover -s tests -v

ffmpeg / Tk が必要なテストは、使えない環境では自動で飛ばす。
設定・キャッシュは SPLIT_CONFIG_DIR で一時フォルダへ隔離する
(利用者の設定やキャッシュを書き換えない)。
"""

import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# どのテストより先に設定の保存先を隔離する
os.environ.setdefault("SPLIT_CONFIG_DIR", tempfile.mkdtemp(prefix="split_test_cfg_"))
