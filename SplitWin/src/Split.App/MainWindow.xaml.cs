using Microsoft.UI.Windowing;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Media;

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
