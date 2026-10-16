#!/bin/bash
# swift test のラッパー。
#
# Command Line Tools だけの環境（Xcode 未導入）では、SwiftPM が Swift Testing の
# マクロプラグイン（libTestingMacros）を解決し損ねることがあり、
# 「plugin for module 'TestingMacros' not found」でビルドが失敗する。
# その場合に限り、プラグインを明示的に読み込ませる。Xcode 環境では何もしない。
set -euo pipefail
cd "$(dirname "$0")/.."

extra=()
developer_dir="$(xcode-select -p 2>/dev/null || true)"
plugin="$developer_dir/usr/lib/swift/host/plugins/testing/libTestingMacros.dylib"
if [[ "$developer_dir" == *CommandLineTools* && -f "$plugin" ]]; then
    extra=(-Xswiftc -load-plugin-library -Xswiftc "$plugin")
fi

exec swift test ${extra[@]+"${extra[@]}"} "$@"
