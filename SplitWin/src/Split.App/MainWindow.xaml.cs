using System.ComponentModel;
using System.Runtime.InteropServices.WindowsRuntime;
using Microsoft.UI;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Input;
using Microsoft.UI.Windowing;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Media.Imaging;
using Microsoft.UI.Xaml.Shapes;
using Split.Core.Editing;
using Split.Core.Time;
using Split.Media.FFmpeg;
using Split.Playback;
using Windows.ApplicationModel.DataTransfer;
using Windows.Media.Core;
using Windows.Media.Playback;
using Windows.Storage;
using Windows.Storage.Pickers;
using Windows.System;
using WinRT.Interop;
using Path = System.IO.Path;

namespace Split.App;

/// <summary>メインウィンドウ（1 ウィンドウ = 1 文書）。状態と操作は <see cref="EditorViewModel"/>、ここは表示と入力だけ。</summary>
public sealed partial class MainWindow : Window, IDisposable
{
    private const int MinimumWidth = 960;
    private const int MinimumHeight = 600;
    private static readonly string[] OpenableTypes =
        [".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".mts", ".m2ts", ".ts", ".wmv", ".splitproj"];

    private readonly EditorViewModel _model = new();
    private readonly MediaPlayer _player = new() { AutoPlay = false };
    private readonly Microsoft.UI.Dispatching.DispatcherQueueTimer _playbackTimer;
    private bool _playing;
    private bool _firstFrameReported;
    private bool _scrubbing;
    private WriteableBitmap? _bitmap;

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

        ClipList.ItemsSource = _model.Clips;
        PlayerElement.SetMediaPlayer(_player);
        _player.MediaEnded += (_, _) => DispatcherQueue.TryEnqueue(() => _ = PauseAsync());
        _playbackTimer = DispatcherQueue.CreateTimer();
        _playbackTimer.Interval = TimeSpan.FromMilliseconds(33);
        _playbackTimer.Tick += (_, _) => OnPlaybackTick();

        _model.PropertyChanged += OnModelChanged;
        _model.FrameReady += ShowFrame;
        _model.EditChanged += () =>
        {
            UpdateEditControls();
            DrawTimeline();
        };

        RootGrid.Loaded += OnRootLoaded;
        Closed += (_, _) => Dispose();
        ShowFFmpegGuidanceIfMissing();
        UpdateAll();
    }

    public void Dispose()
    {
        _playbackTimer.Stop();
        _player.Dispose();
        _model.Dispose();
    }

    /// <summary>最初のフレームを描いた後に 1 回だけ。値は、画面の文字列が翻訳表から引けたか。</summary>
    internal event EventHandler<bool>? FirstFrameRendered;

    // ------------------------------------------------------------------ 起動

    private void OnRootLoaded(object sender, RoutedEventArgs e)
    {
        UpdateCaptionInset();
        RootGrid.XamlRoot.Changed += (_, _) => UpdateCaptionInset();
        // 最初のフォーカスはプレビュー（キーボードの操作の受け手）。プログラムから置くフォーカスは枠を出さない
        // （置かないと、最初のタブやボタンがキーボードのフォーカス枠つきで選ばれた状態になる）
        StageHost.Focus(FocusState.Programmatic);
        UpdateAll();
        CompositionTarget.Rendering += OnRendering;
    }

    /// <summary>フォーカスのある要素（ウィンドウを表示する前は XamlRoot が無いので null）。</summary>
    private object? FocusedElement() => RootGrid.XamlRoot is XamlRoot root ? FocusManager.GetFocusedElement(root) : null;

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
        bool ok = !string.IsNullOrWhiteSpace(EmptyStateTitle.Text) && !string.IsNullOrWhiteSpace(AppTitleText.Text);
        DispatcherQueue.TryEnqueue(() => FirstFrameRendered?.Invoke(this, ok));
    }

    private void ShowFFmpegGuidanceIfMissing()
    {
        if (_model.HasFFmpeg)
        {
            return;
        }

        FFmpegMissingBar.Message = Loc.Get("FFmpegMissingMessage").Replace("{0}", FFmpegLocator.WingetCommand, StringComparison.Ordinal);
        FFmpegMissingBar.Visibility = Visibility.Visible;
        FFmpegMissingBar.IsOpen = true;
    }

    private void OnFFmpegBarClosed(InfoBar sender, InfoBarClosedEventArgs args) => FFmpegMissingBar.Visibility = Visibility.Collapsed;

    private void OnCopyWingetCommand(object sender, RoutedEventArgs e)
    {
        var package = new DataPackage();
        package.SetText(FFmpegLocator.WingetCommand);
        Clipboard.SetContent(package);
    }

    // ------------------------------------------------------------------ 開く・保存

    private async void OnOpenClick(object sender, RoutedEventArgs e)
    {
        var picker = new FileOpenPicker();
        InitializeWithWindow.Initialize(picker, WindowNative.GetWindowHandle(this));
        foreach (string type in OpenableTypes)
        {
            picker.FileTypeFilter.Add(type);
        }

        if (await picker.PickSingleFileAsync() is StorageFile file)
        {
            await OpenAsync(file.Path);
        }
    }

    private void OnDragOver(object sender, DragEventArgs e)
    {
        e.AcceptedOperation = e.DataView.Contains(StandardDataFormats.StorageItems) ? DataPackageOperation.Link : DataPackageOperation.None;
    }

    private async void OnDrop(object sender, DragEventArgs e)
    {
        if (!e.DataView.Contains(StandardDataFormats.StorageItems))
        {
            return;
        }

        IReadOnlyList<IStorageItem> items = await e.DataView.GetStorageItemsAsync();
        if (items.OfType<StorageFile>().FirstOrDefault() is StorageFile file)
        {
            await OpenAsync(file.Path);
        }
        else if (items.Count > 0)
        {
            // フォルダ（連続タイムライン）はまだ開けない
            _model.SetStatus(Loc.Get("Status_FolderNotYet"), error: true);
        }
    }

    /// <summary>コマンドラインで渡されたファイルを開く（script があれば、開いた後に操作を順に行って結果を書く。確認用）。</summary>
    internal void OpenFromCommandLine(string path, string? script = null) => DispatcherQueue.TryEnqueue(async () =>
    {
        await OpenAsync(path);
        if (script is not null)
        {
            await RunScriptAsync(script);
        }
    });

    private long _lastShownFrame = -1;

    /// <summary>
    /// 確認用の操作の台本（--ui-script）。キーやボタンと同じ処理を呼び、結果を %TEMP%/Split/ui-script.log に書く。
    /// 例: "i,right:45,o,a,right:30,cut,play:1500,tab:project"
    /// </summary>
    private async Task RunScriptAsync(string script)
    {
        var log = new List<string>();
        foreach (string step in script.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
        {
            string[] parts = step.Split(':', 2);
            string argument = parts.Length > 1 ? parts[1] : "";
            switch (parts[0])
            {
                case "i": _model.SetIn(); break;
                case "o": _model.SetOut(); break;
                case "a": _model.AddClip(); break;
                case "cut": _model.CutAtPlayhead(); break;
                case "undo": _model.Undo(); break;
                case "redo": _model.Redo(); break;
                case "right": await StepAsync(long.Parse(argument, System.Globalization.CultureInfo.InvariantCulture)); break;
                case "left": await StepAsync(-long.Parse(argument, System.Globalization.CultureInfo.InvariantCulture)); break;
                case "save": _model.SaveProject(argument); break;
                case "tab":
                    InspectorTabs.SelectedItem = argument switch { "export" => ExportTab, "crop" => CropTab, "project" => ProjectTab, _ => ClipsTab };
                    break;
                case "play":
                    Play();
                    await Task.Delay(int.Parse(argument, System.Globalization.CultureInfo.InvariantCulture));
                    await PauseAsync();
                    TimeSpan position = _player.PlaybackSession.Position;   // 止めた位置（PauseAsync が使った値と同じ）
                    long expected = _model.Clock.FrameAtPlayerPosition(position);
                    log.Add($"pause: player={position.TotalSeconds:F4}s expected-frame={expected} current-frame={_model.CurrentFrame} shown-frame={_lastShownFrame}");
                    break;
                default: log.Add($"unknown step {step}"); break;
            }

            string clips = string.Join(" ", _model.State.Clips.Select(c => $"{c.Start}-{c.End}"));
            log.Add($"{step}: frame={_model.CurrentFrame} shown={_lastShownFrame} pos={Timecode.Format(_model.Position)} in={_model.State.InPoint} out={_model.State.OutPoint} clips=[{clips}] status='{_model.Status}'");
        }

        string directory = Path.Combine(Path.GetTempPath(), "Split");
        Directory.CreateDirectory(directory);
        await File.WriteAllLinesAsync(Path.Combine(directory, "ui-script.log"), log);
    }

    private async Task OpenAsync(string path)
    {
        await PauseAsync();
        await _model.OpenAsync(path, ConfirmMissingAsync);
        if (_model.PlaybackPath is string playback)
        {
            _player.Source = MediaSource.CreateFromUri(new Uri(playback));
        }
        else
        {
            _player.Source = null;
        }

        UpdateAll();
        StageHost.Focus(FocusState.Programmatic);
    }

    private async Task<bool> ConfirmMissingAsync(IReadOnlyList<string> missing)
    {
        var dialog = new ContentDialog
        {
            XamlRoot = RootGrid.XamlRoot,
            Title = Loc.Get("MissingDialog_Title"),
            Content = new TextBlock
            {
                Text = string.Join("\n", missing.Select(Path.GetFileName)) + "\n\n" + Loc.Get("MissingDialog_Message"),
                TextWrapping = TextWrapping.Wrap,
                IsTextSelectionEnabled = true,
            },
            PrimaryButtonText = Loc.Get("MissingDialog_Open"),
            CloseButtonText = Loc.Get("Dialog_Cancel"),
            DefaultButton = ContentDialogButton.Primary,
        };
        return await dialog.ShowAsync() == ContentDialogResult.Primary;
    }

    private async void OnSaveClick(object sender, RoutedEventArgs e) => await SaveAsync(saveAs: false);

    private async void OnSaveAsClick(object sender, RoutedEventArgs e) => await SaveAsync(saveAs: true);

    private async Task SaveAsync(bool saveAs)
    {
        if (!_model.HasMedia)
        {
            return;
        }

        string? path = saveAs ? null : _model.ProjectPath;
        if (path is null)
        {
            var picker = new FileSavePicker { SuggestedFileName = Path.GetFileNameWithoutExtension(_model.DefaultProjectName) };
            InitializeWithWindow.Initialize(picker, WindowNative.GetWindowHandle(this));
            picker.FileTypeChoices.Add(Loc.Get("ProjectFileType"), [".splitproj"]);
            if (await picker.PickSaveFileAsync() is not StorageFile file)
            {
                return;
            }

            path = file.Path;
        }

        _model.SaveProject(path);
        UpdateAll();
    }

    // ------------------------------------------------------------------ 再生と停止

    private async void OnPlayClick(object sender, RoutedEventArgs e) => await TogglePlayAsync();

    private async void OnStageTapped(object sender, TappedRoutedEventArgs e)
    {
        StageHost.Focus(FocusState.Programmatic);
        if (_model.HasMedia)
        {
            await TogglePlayAsync();
        }
    }

    private async Task TogglePlayAsync()
    {
        if (_playing)
        {
            await PauseAsync();
        }
        else
        {
            Play();
        }
    }

    /// <summary>
    /// 再生を始める。止まっていたフレームから始まるよう、MediaPlayer をそのフレームの中（開始の 1/4 フレーム後、原点を足した位置）へ置く。
    /// </summary>
    private void Play()
    {
        if (!_model.HasMedia || _player.Source is null)
        {
            return;
        }

        if (_model.CurrentFrame >= _model.FrameCount - 1)
        {
            _ = _model.ShowFrameAsync(0);
        }

        _player.PlaybackSession.Position = _model.Clock.PlayerPosition(_model.CurrentFrame);
        _playing = true;
        PlayerElement.Visibility = Visibility.Visible;
        FrameImage.Visibility = Visibility.Collapsed;
        PlayIcon.Glyph = "";
        _player.Play();
        _playbackTimer.Start();
    }

    /// <summary>
    /// 再生を止める。MediaPlayer が止まった位置に表示していたフレームを、フレームサーバーで同じ番号のフレームとして出し直す
    /// （どちらも同じ原点の時間軸なので、止めた瞬間に前後のフレームへずれない）。
    /// </summary>
    private async Task PauseAsync()
    {
        if (!_playing)
        {
            return;
        }

        _player.Pause();
        _playbackTimer.Stop();
        _playing = false;
        PlayIcon.Glyph = "";
        await _model.ShowPlayerPositionAsync(_player.PlaybackSession.Position);
        FrameImage.Visibility = Visibility.Visible;
        PlayerElement.Visibility = Visibility.Collapsed;
    }

    private void OnPlaybackTick()
    {
        _model.TrackPlayerPosition(_player.PlaybackSession.Position);
        UpdatePosition();
    }

    // ------------------------------------------------------------------ フレームの表示

    private void ShowFrame(DecodedFrame frame, int rotation)
    {
        _lastShownFrame = frame.Index;
        (byte[] pixels, int width, int height) = Rotate(frame.Pixels, frame.Width, frame.Height, rotation);
        if (_bitmap is null || _bitmap.PixelWidth != width || _bitmap.PixelHeight != height)
        {
            _bitmap = new WriteableBitmap(width, height);
            FrameImage.Source = _bitmap;
        }

        using (Stream stream = _bitmap.PixelBuffer.AsStream())
        {
            stream.Write(pixels, 0, pixels.Length);
        }

        _bitmap.Invalidate();
        UpdatePosition();
    }

    /// <summary>表示の回転（時計回り 90 / 180 / 270）。スマートフォンの縦の動画など。</summary>
    internal static (byte[] Pixels, int Width, int Height) Rotate(byte[] pixels, int width, int height, int rotation)
    {
        if (rotation is not (90 or 180 or 270))
        {
            return (pixels, width, height);
        }

        int outWidth = rotation == 180 ? width : height;
        int outHeight = rotation == 180 ? height : width;
        byte[] output = new byte[pixels.Length];
        for (int y = 0; y < height; y++)
        {
            for (int x = 0; x < width; x++)
            {
                (int tx, int ty) = rotation switch
                {
                    90 => (height - 1 - y, x),
                    180 => (width - 1 - x, height - 1 - y),
                    _ => (y, width - 1 - x),
                };
                Buffer.BlockCopy(pixels, ((y * width) + x) * 4, output, ((ty * outWidth) + tx) * 4, 4);
            }
        }

        return (output, outWidth, outHeight);
    }

    // ------------------------------------------------------------------ 操作

    private async void OnStepBackClick(object sender, RoutedEventArgs e) => await StepAsync(-1);

    private async void OnStepForwardClick(object sender, RoutedEventArgs e) => await StepAsync(1);

    private async Task StepAsync(long delta)
    {
        await PauseAsync();
        await _model.StepAsync(delta);
    }

    private void OnInClick(object sender, RoutedEventArgs e) => _model.SetIn();

    private void OnOutClick(object sender, RoutedEventArgs e) => _model.SetOut();

    private void OnAddClipClick(object sender, RoutedEventArgs e) => _model.AddClip();

    private void OnCutClick(object sender, RoutedEventArgs e) => _model.CutAtPlayhead();

    private void OnUndoClick(object sender, RoutedEventArgs e) => _model.Undo();

    private void OnRedoClick(object sender, RoutedEventArgs e) => _model.Redo();

    private void OnSnapClick(object sender, RoutedEventArgs e) => _model.SnapToKeyframes = SnapToggle.IsChecked == true;

    /// <summary>
    /// 時刻の入力欄。Return で確定。読めない値は打った文字を残したまま枠を赤くし、理由をツールチップに出す
    /// （黙って元に戻すと何が悪かったのか分からない）。確定せずに離れたら元の値に戻す。
    /// </summary>
    private void OnTimecodeKeyDown(object sender, KeyRoutedEventArgs e)
    {
        var box = (TextBox)sender;
        if (e.Key == VirtualKey.Enter)
        {
            e.Handled = true;
            CommitTimecode(box);
        }
        else if (e.Key == VirtualKey.Escape)
        {
            e.Handled = true;
            ClearTimecodeError(box);
            UpdateEditControls();
            StageHost.Focus(FocusState.Programmatic);
        }
        else
        {
            ClearTimecodeError(box);
        }
    }

    private void OnTimecodeLostFocus(object sender, RoutedEventArgs e)
    {
        ClearTimecodeError((TextBox)sender);
        UpdateEditControls();
    }

    private void CommitTimecode(TextBox box)
    {
        if (Timecode.Parse(box.Text) is MediaTime time)
        {
            ClearTimecodeError(box);
            if (box == InBox)
            {
                _model.SetIn(time);
            }
            else
            {
                _model.SetOut(time);
            }

            UpdateEditControls();
            return;
        }

        if (string.IsNullOrWhiteSpace(box.Text))
        {
            UpdateEditControls();
            return;
        }

        string message = Timecode.ParseError(box.Text) == TimecodeError.TooLong ? Loc.Get("Timecode_TooLong") : Loc.Get("Timecode_Invalid");
        box.BorderBrush = (Brush)Application.Current.Resources["SystemFillColorCriticalBrush"];
        ToolTipService.SetToolTip(box, message);
        Microsoft.UI.Xaml.Automation.Peers.FrameworkElementAutomationPeer.FromElement(box)?.RaiseNotificationEvent(
            Microsoft.UI.Xaml.Automation.Peers.AutomationNotificationKind.Other,
            Microsoft.UI.Xaml.Automation.Peers.AutomationNotificationProcessing.ImportantMostRecent, message, "timecode-error");
        _model.SetStatus(message, error: true);
    }

    private static void ClearTimecodeError(TextBox box)
    {
        box.ClearValue(Control.BorderBrushProperty);
        ToolTipService.SetToolTip(box, Loc.Get("Timecode_Help"));
    }

    // クリップ一覧

    private void OnClipClick(object sender, ItemClickEventArgs e)
    {
        if (e.ClickedItem is ClipRow row)
        {
            _ = PauseAsync().ContinueWith(_ => DispatcherQueue.TryEnqueue(() => _model.SelectClip(row.Id)), TaskScheduler.Default);
        }
    }

    private void OnClipCheckClick(object sender, RoutedEventArgs e)
    {
        if (sender is CheckBox { Tag: Guid id } box)
        {
            _model.SetEnabled(id, box.IsChecked == true);
        }
    }

    private void OnClipNameLostFocus(object sender, RoutedEventArgs e)
    {
        if (sender is TextBox { Tag: Guid id } box)
        {
            _model.Rename(id, box.Text);
        }
    }

    private void OnClipNameKeyDown(object sender, KeyRoutedEventArgs e)
    {
        if (e.Key == VirtualKey.Enter && sender is TextBox { Tag: Guid id } box)
        {
            e.Handled = true;
            _model.Rename(id, box.Text);
            StageHost.Focus(FocusState.Programmatic);
        }
    }

    private void OnClipRemoveClick(object sender, RoutedEventArgs e)
    {
        if (sender is Button { Tag: Guid id })
        {
            _model.RemoveClip(id);
        }
    }

    private void OnInspectorTabChanged(SelectorBar sender, SelectorBarSelectionChangedEventArgs args) => UpdatePanels();

    // キーボード（文字の入力欄にフォーカスがあるときは使わない）

    private async void OnRootKeyDown(object sender, KeyRoutedEventArgs e)
    {
        if (FocusedElement() is TextBox)
        {
            return;
        }

        bool control = InputKeyboardSource.GetKeyStateForCurrentThread(VirtualKey.Control).HasFlag(Windows.UI.Core.CoreVirtualKeyStates.Down);
        bool shift = InputKeyboardSource.GetKeyStateForCurrentThread(VirtualKey.Shift).HasFlag(Windows.UI.Core.CoreVirtualKeyStates.Down);
        long second = (long)Math.Round(_model.Clock.Rate.Fps);
        e.Handled = true;
        switch (e.Key)
        {
            case VirtualKey.O when control:
                OnOpenClick(sender, e);
                break;
            case VirtualKey.S when control:
                await SaveAsync(saveAs: shift);
                break;
            case VirtualKey.Z when control && shift:
            case VirtualKey.Y when control:
                _model.Redo();
                break;
            case VirtualKey.Z when control:
                _model.Undo();
                break;
            case VirtualKey.B when control:
                _model.CutAtPlayhead();
                break;
            case VirtualKey.Space when _model.HasMedia:
                await TogglePlayAsync();
                break;
            case VirtualKey.Left when _model.HasMedia:
                await StepAsync(shift ? -second : -1);
                break;
            case VirtualKey.Right when _model.HasMedia:
                await StepAsync(shift ? second : 1);
                break;
            case VirtualKey.Home when _model.HasMedia:
                await PauseAsync();
                await _model.ShowFrameAsync(0);
                break;
            case VirtualKey.End when _model.HasMedia:
                await PauseAsync();
                await _model.ShowFrameAsync(_model.FrameCount - 1);
                break;
            case VirtualKey.I when !control:
                _model.SetIn();
                break;
            case VirtualKey.O when !control:
                _model.SetOut();
                break;
            case VirtualKey.A when !control:
                _model.AddClip();
                break;
            default:
                e.Handled = false;
                break;
        }
    }

    // ------------------------------------------------------------------ タイムライン（手順 6 で作り込む）

    private void OnTimelineSizeChanged(object sender, SizeChangedEventArgs e) => DrawTimeline();

    private void OnTimelinePointerPressed(object sender, PointerRoutedEventArgs e)
    {
        if (!_model.HasMedia)
        {
            return;
        }

        _scrubbing = true;
        TimelineCanvas.CapturePointer(e.Pointer);
        _ = PauseAsync();
        ScrubTo(e.GetCurrentPoint(TimelineCanvas).Position.X);
    }

    private void OnTimelinePointerMoved(object sender, PointerRoutedEventArgs e)
    {
        if (_scrubbing)
        {
            ScrubTo(e.GetCurrentPoint(TimelineCanvas).Position.X);
        }
    }

    private void OnTimelinePointerReleased(object sender, PointerRoutedEventArgs e)
    {
        _scrubbing = false;
        TimelineCanvas.ReleasePointerCapture(e.Pointer);
        StageHost.Focus(FocusState.Programmatic);
    }

    private void ScrubTo(double x)
    {
        double width = Math.Max(1, TimelineCanvas.ActualWidth);
        long frame = (long)Math.Round(Math.Clamp(x / width, 0, 1) * Math.Max(0, _model.FrameCount - 1));
        _ = _model.ShowFrameAsync(frame);
    }

    private double XOf(MediaTime time)
    {
        double duration = Math.Max(1e-9, _model.Duration.Seconds);
        return Math.Clamp(time.Seconds / duration, 0, 1) * TimelineCanvas.ActualWidth;
    }

    private void DrawTimeline()
    {
        TimelineCanvas.Children.Clear();
        double width = TimelineCanvas.ActualWidth, height = TimelineCanvas.ActualHeight;
        if (width <= 0 || height <= 0)
        {
            return;
        }

        var track = new Rectangle
        {
            Width = width,
            Height = 28,
            RadiusX = 4,
            RadiusY = 4,
            Fill = (Brush)Application.Current.Resources["ControlFillColorSecondaryBrush"],
        };
        Canvas.SetTop(track, 24);
        TimelineCanvas.Children.Add(track);
        if (!_model.HasMedia)
        {
            return;
        }

        if (_model.State.InOutRange is TimeRange range)
        {
            var band = new Rectangle
            {
                Width = Math.Max(2, XOf(range.End) - XOf(range.Start)),
                Height = 64,
                Fill = new SolidColorBrush(Windows.UI.Color.FromArgb(48, 0, 120, 215)),
            };
            Canvas.SetLeft(band, XOf(range.Start));
            Canvas.SetTop(band, 12);
            TimelineCanvas.Children.Add(band);
        }

        foreach (Clip clip in _model.State.Clips)
        {
            var block = new Rectangle
            {
                Width = Math.Max(2, XOf(clip.End) - XOf(clip.Start) - 1),
                Height = 20,
                RadiusX = 3,
                RadiusY = 3,
                Fill = new SolidColorBrush(clip.Enabled ? Windows.UI.Color.FromArgb(255, 234, 179, 8) : Windows.UI.Color.FromArgb(255, 128, 128, 128)),
            };
            Canvas.SetLeft(block, XOf(clip.Start));
            Canvas.SetTop(block, 60);
            TimelineCanvas.Children.Add(block);
        }

        foreach (MediaTime keyframe in _model.Keyframes)
        {
            var tick = new Rectangle { Width = 1, Height = 6, Fill = (Brush)Application.Current.Resources["TextFillColorTertiaryBrush"] };
            Canvas.SetLeft(tick, XOf(keyframe));
            Canvas.SetTop(tick, 86);
            TimelineCanvas.Children.Add(tick);
        }

        foreach ((MediaTime? point, Windows.UI.Color color) in new[]
        {
            (_model.State.InPoint, Windows.UI.Color.FromArgb(255, 16, 124, 16)),
            (_model.State.OutPoint, Windows.UI.Color.FromArgb(255, 202, 80, 16)),
        })
        {
            if (point is MediaTime time)
            {
                var marker = new Rectangle { Width = 2, Height = 64, Fill = new SolidColorBrush(color) };
                Canvas.SetLeft(marker, XOf(time) - 1);
                Canvas.SetTop(marker, 12);
                TimelineCanvas.Children.Add(marker);
            }
        }

        DrawPlayhead();
    }

    private Rectangle? _playhead;

    private void DrawPlayhead()
    {
        if (!_model.HasMedia)
        {
            return;
        }

        if (_playhead is null || !TimelineCanvas.Children.Contains(_playhead))
        {
            _playhead = new Rectangle { Width = 2, Height = 88, Fill = new SolidColorBrush(Windows.UI.Color.FromArgb(255, 232, 17, 35)) };
            TimelineCanvas.Children.Add(_playhead);
        }

        Canvas.SetLeft(_playhead, XOf(_model.Position) - 1);
        Canvas.SetTop(_playhead, 4);
    }

    // ------------------------------------------------------------------ 表示の更新

    private void OnModelChanged(object? sender, PropertyChangedEventArgs e)
    {
        switch (e.PropertyName)
        {
            case nameof(EditorViewModel.Status):
            case nameof(EditorViewModel.StatusIsError):
                StatusText.Text = _model.Status;
                StatusText.Foreground = (Brush)Application.Current.Resources[_model.StatusIsError ? "SystemFillColorCriticalBrush" : "TextFillColorSecondaryBrush"];
                break;
            case nameof(EditorViewModel.Position):
            case nameof(EditorViewModel.CurrentFrame):
                UpdatePosition();
                break;
            case nameof(EditorViewModel.Keyframes):
                DrawTimeline();
                break;
            case nameof(EditorViewModel.IsLoading):
            case nameof(EditorViewModel.OpenError):
            case nameof(EditorViewModel.HasMedia):
                UpdateAll();
                break;
            default:
                break;
        }
    }

    private void UpdatePosition()
    {
        PositionText.Text = Timecode.Format(_model.Position);
        DrawPlayhead();
    }

    private void UpdateAll()
    {
        bool media = _model.HasMedia;
        AppTitleText.Text = media ? $"Split — {Path.GetFileName(_model.ProjectPath ?? _model.SourcePath)}{(_model.IsDirty ? " •" : "")}" : "Split";
        Title = AppTitleText.Text;

        // プレビューの空の状態: 読み込み中・開けなかった・何も開いていない
        EmptyState.Visibility = media ? Visibility.Collapsed : Visibility.Visible;
        FrameImage.Visibility = media && !_playing ? Visibility.Visible : Visibility.Collapsed;
        LoadingRing.IsActive = _model.IsLoading;
        LoadingRing.Visibility = _model.IsLoading ? Visibility.Visible : Visibility.Collapsed;
        EmptyOpenButton.Visibility = _model.IsLoading ? Visibility.Collapsed : Visibility.Visible;
        if (_model.IsLoading)
        {
            EmptyStateTitle.Text = Loc.Get("Empty_LoadingTitle");
            EmptyStateMessage.Text = _model.Status;
        }
        else if (_model.OpenError is string error)
        {
            EmptyStateTitle.Text = Loc.Get("Empty_ErrorTitle");
            EmptyStateMessage.Text = error;
        }
        else
        {
            EmptyStateTitle.Text = Loc.Get("EmptyStateTitle/Text");
            EmptyStateMessage.Text = Loc.Get("EmptyStateMessage/Text");
        }

        foreach (Control control in new Control[] { StepBackButton, PlayButton, StepForwardButton, InButton, OutButton, InBox, OutBox, CutButton })
        {
            control.IsEnabled = media;
        }

        SaveButton.IsEnabled = media;
        SnapToggle.IsChecked = _model.SnapToKeyframes;
        UpdateEditControls();
        UpdatePanels();
        DrawTimeline();
        UpdatePosition();
    }

    private void UpdateEditControls()
    {
        EditState state = _model.State;
        UndoButton.IsEnabled = _model.CanUndo;
        RedoButton.IsEnabled = _model.CanRedo;
        ToolTipService.SetToolTip(UndoButton, _model.UndoLabel is string undo ? Loc.Format("Undo_Named", undo) : Loc.Get("Undo_Plain"));
        ToolTipService.SetToolTip(RedoButton, _model.RedoLabel is string redo ? Loc.Format("Redo_Named", redo) : Loc.Get("Redo_Plain"));
        if (!ReferenceEquals(FocusedElement(), InBox))
        {
            InBox.Text = state.InPoint is MediaTime inPoint ? Timecode.Format(inPoint) : "";
        }

        if (!ReferenceEquals(FocusedElement(), OutBox))
        {
            OutBox.Text = state.OutPoint is MediaTime outPoint ? Timecode.Format(outPoint) : "";
        }

        RangeDurationText.Text = state.InOutRange is TimeRange range ? Timecode.FormatDuration(range.Duration) : "";
        AddClipButton.IsEnabled = _model.HasMedia && state.InOutRange is { } r && r.Duration >= EditConstants.MinClipDuration;
        AppTitleText.Text = _model.HasMedia ? $"Split — {Path.GetFileName(_model.ProjectPath ?? _model.SourcePath)}{(_model.IsDirty ? " •" : "")}" : "Split";
        UpdatePanels();
    }

    private void UpdatePanels()
    {
        SelectorBarItem? selected = InspectorTabs.SelectedItem;
        ClipsPanel.Visibility = selected == ClipsTab || selected is null ? Visibility.Visible : Visibility.Collapsed;
        ExportPanel.Visibility = selected == ExportTab ? Visibility.Visible : Visibility.Collapsed;
        CropPanel.Visibility = selected == CropTab ? Visibility.Visible : Visibility.Collapsed;
        ProjectPanel.Visibility = selected == ProjectTab ? Visibility.Visible : Visibility.Collapsed;
        bool media = _model.HasMedia;

        // クリップ: 動画が無いのか、クリップが無いのかで次にすることが違う
        ClipsEmpty.Visibility = _model.Clips.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        ClipsEmptyTitle.Text = Loc.Get(media ? "Clips_EmptyTitle" : "Clips_NoVideoTitle");
        ClipsEmptyMessage.Text = Loc.Get(media ? "Clips_EmptyMessage" : "Clips_NoVideoMessage");

        // 書き出し（手順 7 で作る）
        ExportTitle.Text = Loc.Get(media ? "Export_NotYetTitle" : "Export_NoVideoTitle");
        ExportMessage.Text = Loc.Get(media ? "Export_NotYetMessage" : "Export_NoVideoMessage");
        ExportFolderText.Text = media ? Loc.Format("Export_Folder", _model.OutputDirectory ?? Loc.Get("Export_SourceFolder")) : "";
        ExportConfirmBar.IsOpen = media && _model.OutputNeedsConfirmation;

        CropTitle.Text = Loc.Get(media ? "Crop_NotYetTitle" : "Crop_NoVideoTitle");
        CropMessage.Text = Loc.Get(media ? "Crop_NotYetMessage" : "Crop_NoVideoMessage");

        ProjectEmpty.Visibility = media ? Visibility.Collapsed : Visibility.Visible;
        ProjectDetails.Visibility = media ? Visibility.Visible : Visibility.Collapsed;
        if (media && _model.Info is { } info)
        {
            ProjectFileText.Text = _model.ProjectPath is string project ? Path.GetFileName(project) : Loc.Get("Project_Unsaved");
            ToolTipService.SetToolTip(ProjectFileText, _model.ProjectPath);
            ProjectStateText.Text = Loc.Get(_model.IsDirty ? "Project_Dirty" : "Project_Clean");
            MediaDetailsText.Text = string.Join("\n",
                _model.SourcePath,
                Loc.Format("Media_Duration", Timecode.Format(info.Duration)),
                info.HasVideo ? Loc.Format("Media_Video", info.Width, info.Height, info.FrameRate?.Fps.ToString("0.###", System.Globalization.CultureInfo.InvariantCulture) ?? "?", info.VideoCodec) : Loc.Get("Media_NoVideo"),
                Loc.Get(_model.UsesProxy ? "Media_PreviewProxy" : "Media_PreviewDirect"),
                Loc.Get(_model.UsesHardwareDecode ? "Media_DecodeHardware" : "Media_DecodeSoftware"),
                _model.Keyframes.Count > 0 ? Loc.Format("Media_Keyframes", _model.Keyframes.Count) : Loc.Get("Media_KeyframesUnknown"));
        }
    }
}
