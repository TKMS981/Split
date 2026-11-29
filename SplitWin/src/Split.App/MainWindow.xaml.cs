using Microsoft.UI.Windowing;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Media;
using Microsoft.Windows.ApplicationModel.Resources;
using Split.Media.FFmpeg;
using Windows.ApplicationModel.DataTransfer;

namespace Split.App;

/// <summary>メインウィンドウ（1 ウィンドウ = 1 文書）。</summary>
public sealed partial class MainWindow : Window
{
    /// <summary>Mac 版と同じ最小の大きさ（プレビューに 420 以上残す）。</summary>
    private const int MinimumWidth = 960;
    private const int MinimumHeight = 600;

    private bool _firstFrameReported;

    public MainWindow()
    {
        InitializeComponent();
        Title = "Split";
        ExtendsContentIntoTitleBar = true;
        SetTitleBar(TitleBand);
        AppWindow.TitleBar.PreferredHeightOption = TitleBarHeightOption.Tall;
        if (AppWindow.Presenter is OverlappedPresenter presenter)
        {
            presenter.PreferredMinimumWidth = MinimumWidth;
            presenter.PreferredMinimumHeight = MinimumHeight;
        }

        RootGrid.Loaded += OnRootLoaded;
        ShowFFmpegGuidanceIfMissing();
    }

    /// <summary>ffmpeg / ffprobe が無ければ、入れ方（winget のコマンド）を案内する。</summary>
    private void ShowFFmpegGuidanceIfMissing()
    {
        if (FFmpegLocator.Locate() is not null)
        {
            return;
        }

        string message = new ResourceLoader().GetString("FFmpegMissingMessage");
        FFmpegMissingBar.Message = message.Replace("{0}", FFmpegLocator.WingetCommand, StringComparison.Ordinal);
        FFmpegMissingBar.Visibility = Visibility.Visible;
        FFmpegMissingBar.IsOpen = true;
    }

    /// <summary>閉じた案内は場所（余白）も取らない。</summary>
    private void OnFFmpegBarClosed(Microsoft.UI.Xaml.Controls.InfoBar sender, Microsoft.UI.Xaml.Controls.InfoBarClosedEventArgs args) =>
        FFmpegMissingBar.Visibility = Visibility.Collapsed;

    private void OnCopyWingetCommand(object sender, RoutedEventArgs e)
    {
        var package = new DataPackage();
        package.SetText(FFmpegLocator.WingetCommand);
        Clipboard.SetContent(package);
    }

    /// <summary>最初のフレームを描いた後に 1 回だけ。値は、画面の文字列が翻訳表から引けたか。</summary>
    internal event EventHandler<bool>? FirstFrameRendered;

    private void OnRootLoaded(object sender, RoutedEventArgs e)
    {
        UpdateCaptionInset();
        RootGrid.XamlRoot.Changed += (_, _) => UpdateCaptionInset();
        CompositionTarget.Rendering += OnRendering;
    }

    /// <summary>タイトル帯の右端をキャプションボタンの幅だけ空ける（物理ピクセル → 論理ピクセル）。</summary>
    private void UpdateCaptionInset()
    {
        double scale = RootGrid.XamlRoot?.RasterizationScale ?? 1;
        CaptionColumn.Width = new GridLength(AppWindow.TitleBar.RightInset / scale);
    }

    private void OnRendering(object? sender, object e)
    {
        if (_firstFrameReported)
        {
            return;
        }

        _firstFrameReported = true;
        CompositionTarget.Rendering -= OnRendering;
        // x:Uid の文字列が resources.pri から引けていれば、見出しは空でない
        bool ok = !string.IsNullOrWhiteSpace(EmptyStateTitle.Text) && !string.IsNullOrWhiteSpace(AppTitleText.Text);
        DispatcherQueue.TryEnqueue(() => FirstFrameRendered?.Invoke(this, ok));
    }
}
