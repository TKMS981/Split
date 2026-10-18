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

/// パネルのタブ。macOS 26 以降は Liquid Glass のボタン（選んでいるタブは強調）、それより前は標準の分段コントロール。
struct InspectorTabBar: View {
    @Binding var selection: InspectorTab

    var body: some View {
        Group {
            if #available(macOS 26.0, *) {
                GlassEffectContainer(spacing: Spacing.xs) {
                    HStack(spacing: Spacing.xs) {
                        ForEach(InspectorTab.allCases) { tab in glassTab(tab) }
                    }
                }
            } else {
                Picker("インスペクタのタブ", selection: $selection) {
                    ForEach(InspectorTab.allCases) { tab in Text(tab.title).tag(tab) }
                }
                .pickerStyle(.segmented)
                .labelsHidden()
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel("インスペクタのタブ")
    }

    @available(macOS 26.0, *)
    @ViewBuilder
    private func glassTab(_ tab: InspectorTab) -> some View {
        let button = Button {
            selection = tab
        } label: {
            VStack(spacing: Spacing.xxs) {
                Image(systemName: tab.systemImage).font(.system(size: 13, weight: .medium))
                Text(tab.title).font(Typography.caption).lineLimit(1).minimumScaleFactor(0.75)
            }
            .frame(maxWidth: .infinity)
            .padding(.vertical, Spacing.xxs)
        }
        .help(tab.title)
        .accessibilityLabel(tab.title)
        .accessibilityAddTraits(selection == tab ? .isSelected : [])
        // 選んでいるタブはアクセント色で色付けする（強調スタイルに替えると余白が変わり文字の大きさがずれるため、同じスタイルで色だけ変える）
        button
            .buttonStyle(.glass)
            .tint(selection == tab ? Color.accentColor : nil)
            .foregroundStyle(selection == tab ? Color.white : Color.primary)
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
                    Section {
                        Text("プレビュー上をドラッグして、書き出す範囲を指定します。クロップすると再エンコードになります。")
                            .font(Typography.secondary).foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                        HStack(spacing: Spacing.s) {
                            Toggle("範囲を指定", isOn: $model.cropEditing).toggleStyle(.button)
                            Button("解除") { model.setCrop(nil) }.disabled(model.exportSettings.crop == nil)
                        }
                        LabeledContent("現在の範囲") {
                            Text(currentArea).font(Typography.numeric).foregroundStyle(.secondary)
                                .multilineTextAlignment(.trailing)
                        }
                        if model.exportSettings.hasCrop, let reason = model.exportSettings.reencodeReason {
                            Label(L10n.tr("%@のため再エンコードになります", reason), systemImage: "info.circle")
                                .font(Typography.secondary).foregroundStyle(.secondary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    } header: {
                        SectionHeader("クロップ")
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
                        LabeledContent("状態") {
                            Label(L10n.tr(model.isDirty ? "未保存の変更あり" : "保存済み"),
                                  systemImage: model.isDirty ? "circle.fill" : "checkmark.circle")
                                .foregroundStyle(model.isDirty ? Color.warning : Color.secondary)
                        }
                        HStack(spacing: Spacing.s) {
                            Button("保存") { model.saveProject() }
                            Button("別名で保存…") { model.saveProject(as: true) }
                        }
                    } header: {
                        SectionHeader("プロジェクト")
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
