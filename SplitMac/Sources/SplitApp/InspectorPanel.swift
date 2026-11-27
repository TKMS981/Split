import AppKit
import SplitCore
import SplitMedia
import SwiftUI

// MARK: - 右側のパネル（タブ）

/// プレビューの右に置くパネル。操作の対象（クリップ・書き出し・クロップ・プロジェクト）をここへ集める。
/// プレビューの左には何も置かない。
struct InspectorPanel: View {
    @Bindable var model: EditorModel

    var body: some View {
        VStack(spacing: 0) {
            InspectorTabBar(selection: $model.inspectorTab)
                .padding(.horizontal, Spacing.m)
                .padding(.vertical, Spacing.s)
            Divider()
            Group {
                switch model.inspectorTab {
                case .clips: ClipListView(model: model)
                case .export: ExportInspector(model: model)
                case .crop: CropPanel(model: model)
                case .project: ProjectPanel(model: model)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .background(Color(nsColor: .windowBackgroundColor))
    }
}

/// パネルのタブ。システム標準の分段コントロール（macOS 26 以降はシステムが Liquid Glass で描く）。
/// 選択は標準の表示に任せ、独自の強い色や Glass を重ねない。
struct InspectorTabBar: View {
    @Binding var selection: InspectorTab

    var body: some View {
        Picker("インスペクタのタブ", selection: $selection) {
            ForEach(InspectorTab.allCases) { tab in
                Text(tab.title).tag(tab)
            }
        }
        .pickerStyle(.segmented)
        .labelsHidden()
        .controlSize(.large)
        .frame(maxWidth: .infinity)
        .accessibilityLabel("インスペクタのタブ")
    }
}

// MARK: - クロップ

struct CropPanel: View {
    @Bindable var model: EditorModel

    var body: some View {
        _ = model.documentRevision
        return Group {
            if !model.hasMedia || model.mediaInfo?.hasVideo != true {
                EmptyStateView(systemImage: "crop", title: "切り抜く動画がありません",
                               message: "動画を開くと、書き出す範囲を切り抜けます。")
            } else {
                Form {
                    // タブの名前（クロップ）が見出しを兼ねるので、区分の見出しは付けない。
                    // 主な操作（範囲の指定）を先頭に、説明は下の注記へ回す
                    Section {
                        HStack(spacing: Spacing.s) {
                            Toggle(isOn: $model.cropEditing) {
                                Label("範囲を指定", systemImage: "crop")
                            }
                            .toggleStyle(.button)
                            .help("プレビュー上をドラッグして範囲を指定します（Esc で終了）")
                            Button("解除") { model.setCrop(nil) }.disabled(model.exportSettings.crop == nil)
                        }
                        LabeledContent("現在の範囲") {
                            Text(currentArea).font(Typography.numeric)
                                .foregroundStyle(model.exportSettings.hasCrop ? Color.primary : Color.secondary)
                                .multilineTextAlignment(.trailing)
                        }
                        if model.exportSettings.hasCrop, let reason = model.exportSettings.reencodeReason {
                            Label(L10n.tr("%@のため再エンコードになります", reason), systemImage: "info.circle")
                                .font(Typography.secondary).foregroundStyle(.secondary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    } footer: {
                        Text("プレビュー上をドラッグして、書き出す範囲を指定します。クロップすると再エンコードになります。")
                            .font(Typography.secondary).foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                .formStyle(.grouped)
            }
        }
    }

    private var currentArea: String {
        guard let crop = model.exportSettings.crop, let info = model.mediaInfo,
              let rect = crop.pixelRect(frameWidth: info.width, frameHeight: info.height) else { return L10n.tr("指定なし（全体）") }
        return rect.describe
    }
}

// MARK: - プロジェクト

struct ProjectPanel: View {
    @Bindable var model: EditorModel

    var body: some View {
        _ = model.documentRevision
        return Group {
            if !model.hasMedia {
                EmptyStateView(systemImage: "doc.text", title: "プロジェクトがありません",
                               message: "動画を開いて編集すると、プロジェクトとして保存できます。")
            } else {
                Form {
                    Section {
                        LabeledContent("ファイル") {
                            Text(model.projectURL?.lastPathComponent ?? L10n.tr("未保存"))
                                .font(Typography.technical).lineLimit(1).truncationMode(.middle)
                                .foregroundStyle(.secondary)
                                .help(model.projectURL?.path ?? "")
                        }
                        // 未保存は小さな点だけを色で示し、文字は他の値と同じ強さにする（警告ではなく状態なので）
                        LabeledContent("状態") {
                            HStack(spacing: Spacing.xs) {
                                Image(systemName: model.isDirty ? "circle.fill" : "checkmark.circle")
                                    .font(.system(size: model.isDirty ? 7 : 11))
                                    .foregroundStyle(model.isDirty ? Color.warning : Color.secondary)
                                    .accessibilityHidden(true)
                                Text(L10n.tr(model.isDirty ? "未保存の変更あり" : "保存済み"))
                                    .foregroundStyle(.secondary)
                            }
                        }
                        HStack(spacing: Spacing.s) {
                            Button("保存") { model.saveProject() }
                                .help("プロジェクトを保存 (⌘S)")
                                .disabled(!model.isDirty && model.projectURL != nil)
                            Button("別名で保存…") { model.saveProject(as: true) }
                        }
                    }

                    Section {
                        ForEach(model.sourceURLs, id: \.self) { url in
                            Label {
                                Text(url.lastPathComponent).font(Typography.technical).lineLimit(1).truncationMode(.middle)
                            } icon: {
                                Image(systemName: "film")
                            }
                            .help(url.path)
                            .contextMenu {
                                Button("Finder で表示") { NSWorkspace.shared.activateFileViewerSelecting([url]) }
                            }
                        }
                        LabeledContent("長さ") {
                            Text(Timecode.format(model.duration)).font(Typography.numeric).foregroundStyle(.secondary)
                        }
                        if let info = model.mediaInfo, info.hasVideo {
                            LabeledContent("解像度") {
                                Text(verbatim: "\(info.width) × \(info.height)").font(Typography.numeric).foregroundStyle(.secondary)
                            }
                            if let fps = info.frameRate?.fps {
                                LabeledContent("フレームレート") {
                                    Text(verbatim: String(format: "%.3g fps", fps)).font(Typography.numeric).foregroundStyle(.secondary)
                                }
                            }
                            LabeledContent("コーデック") {
                                Text(verbatim: "\(info.videoCodec) \(info.bitDepth)bit").font(Typography.numeric).foregroundStyle(.secondary)
                            }
                        }
                    } header: {
                        SectionHeader("素材")
                    }

                    Section {
                        LabeledContent("書き出しの対象") {
                            Text(clipSummary).font(Typography.numeric).foregroundStyle(.secondary)
                        }
                    } header: {
                        SectionHeader("クリップ")
                    }
                }
                .formStyle(.grouped)
            }
        }
    }

    private var clipSummary: String {
        let state = model.state
        return L10n.tr("%1$lld / %2$lld 件 · %3$@", state.enabledCount, state.count, Timecode.formatDuration(state.enabledDuration))
    }
}
