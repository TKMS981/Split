import SwiftUI

/// `@State` と同じ働きをするプロパティラッパー。
///
/// macOS 27 SDK の `@State` はマクロとして宣言されており、展開に必要な SwiftUIMacros プラグインは
/// Xcode にしか含まれない（Command Line Tools だけの環境ではビルドできない）。中身は `State` そのもので、
/// SwiftUI は入れ子の DynamicProperty も同じように管理するので、挙動は `@State` と変わらない。
@propertyWrapper
struct ViewState<Value>: DynamicProperty {
    private let storage: State<Value>

    init(wrappedValue: Value) {
        storage = State(initialValue: wrappedValue)
    }

    var wrappedValue: Value {
        get { storage.wrappedValue }
        nonmutating set { storage.wrappedValue = newValue }
    }

    var projectedValue: Binding<Value> { storage.projectedValue }
}
