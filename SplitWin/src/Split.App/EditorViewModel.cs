using System.Collections.ObjectModel;
using System.ComponentModel;
using System.Runtime.CompilerServices;
using Split.Core.Editing;
using Split.Core.Naming;
using Split.Core.Projects;
using Split.Core.Time;
using Split.Media.FFmpeg;
using Split.Media.Probe;
using Split.Media.Proxy;
using Split.Playback;

namespace Split.App;

/// <summary>クリップ一覧の 1 行。</summary>
public sealed class ClipRow
{
    public required Guid Id { get; init; }

    public required int Number { get; init; }

    public required string Name { get; init; }

    public required bool Enabled { get; init; }

    public required string Duration { get; init; }

    public required string Range { get; init; }
}

/// <summary>
/// 1 ウィンドウ = 1 文書の状態と操作。編集状態は <see cref="EditSession"/> に一元化し、変更はすべて <see cref="Edit"/> を通す。
/// 表示するフレームはフレームサーバー（SourceReader）から取る。再生（MediaPlayer）はウィンドウが持ち、切り替えは
/// <see cref="PlaybackClock"/> でフレームをそろえる。
/// </summary>
public sealed class EditorViewModel : INotifyPropertyChanged, IDisposable
{
    private readonly EditSession _session = new();
    private readonly FFmpegTools? _tools;
    private PreviewSource? _preview;
    private long _currentFrame;
    private string _status = "";
    private bool _statusIsError;
    private CancellationTokenSource? _loading;

    public EditorViewModel()
    {
        _tools = FFmpegLocator.Locate();
    }

    public event PropertyChangedEventHandler? PropertyChanged;

    /// <summary>表示するフレームが変わった（UI スレッドで呼ぶ）</summary>
    public event Action<DecodedFrame, int>? FrameReady;

    /// <summary>編集状態が変わった（クリップ一覧・タイムラインを描き直す）</summary>
    public event Action? EditChanged;

    public bool HasFFmpeg => _tools is not null;

    public ObservableCollection<ClipRow> Clips { get; } = [];

    // ------------------------------------------------------------------ 文書

    public string? SourcePath { get; private set; }

    public MediaInfo? Info { get; private set; }

    public IReadOnlyList<MediaTime> Keyframes { get; private set; } = [];

    public bool HasMedia => _preview is not null;

    public bool IsLoading { get; private set; }

    /// <summary>開けなかった理由（動画が無いあいだ、プレビューの空の表示に出す）</summary>
    public string? OpenError { get; private set; }

    public PlaybackClock Clock => _preview?.Frames.Clock ?? new PlaybackClock(MediaTime.Zero, new FrameRate(30));

    public string? PlaybackPath => _preview?.PlaybackPath;

    public bool UsesProxy => _preview?.UsesProxy ?? false;

    public bool UsesHardwareDecode => _preview?.Frames.UsesHardware ?? false;

    public long FrameCount { get; private set; }

    public long CurrentFrame
    {
        get => _currentFrame;
        private set => Set(ref _currentFrame, value);
    }

    public MediaTime Position => Clock.TimelineTime(CurrentFrame);

    public MediaTime Duration => Info?.Duration ?? MediaTime.Zero;

    // ------------------------------------------------------------------ 編集・プロジェクト

    public EditState State => _session.State;

    public bool CanUndo => _session.CanUndo;

    public bool CanRedo => _session.CanRedo;

    public string? UndoLabel => _session.UndoLabel;

    public string? RedoLabel => _session.RedoLabel;

    public bool SnapToKeyframes { get; set; } = true;

    public EditMode Mode { get; private set; } = EditMode.SingleRange;

    public string? ProjectPath { get; private set; }

    public bool IsDirty { get; private set; }

    public string? OutputDirectory { get; private set; }

    /// <summary>プロジェクトに書かれていた保存先で、まだ確かめていない（C6。最初の書き出しの前に確かめる）</summary>
    public bool OutputNeedsConfirmation { get; private set; }

    public Split.Core.Export.ExportSettings Export { get; private set; } = new();

    public string Status
    {
        get => _status;
        private set => Set(ref _status, value);
    }

    public bool StatusIsError
    {
        get => _statusIsError;
        private set => Set(ref _statusIsError, value);
    }

    public void SetStatus(string text, bool error = false)
    {
        Status = text;
        StatusIsError = error;
    }

    // ------------------------------------------------------------------ 開く

    /// <summary>動画またはプロジェクトを開く。</summary>
    public async Task OpenAsync(string path, Func<IReadOnlyList<string>, Task<bool>> confirmMissing)
    {
        ArgumentNullException.ThrowIfNull(confirmMissing);
        if (string.Equals(Path.GetExtension(path), "." + ProjectFile.FileExtension, StringComparison.OrdinalIgnoreCase))
        {
            await OpenProjectAsync(path, confirmMissing);
            return;
        }

        if (await LoadAsync(path))
        {
            ProjectPath = null;
            ResetEditing(new EditState(), MediaTime.Zero);
            OutputDirectory = null;
            OutputNeedsConfirmation = false;
            Export = new Split.Core.Export.ExportSettings();
            Mode = EditMode.SingleRange;
            Notify(nameof(Mode));
        }
    }

    private async Task OpenProjectAsync(string path, Func<IReadOnlyList<string>, Task<bool>> confirmMissing)
    {
        ProjectFile project;
        try
        {
            project = ProjectFile.Read(path);
        }
        catch (ProjectFileException exception)
        {
            ReportOpenError(Loc.Format("Status_ProjectOpenFailed", MessageFor(exception)));
            return;
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
        {
            ReportOpenError(Loc.Format("Status_ProjectOpenFailed", exception.Message));
            return;
        }

        string[] missing = [.. project.MissingSources(PathEnvironment.System)];
        string[] present = [.. project.Sources.Except(missing)];
        if (present.Length == 0)
        {
            ReportOpenError(Loc.Format("Status_ProjectNoSources", string.Join(", ", project.Sources.Select(Path.GetFileName))));
            return;
        }

        if (missing.Length > 0 && !await confirmMissing(missing))
        {
            return;
        }

        if (!await LoadAsync(present[0]))
        {
            return;
        }

        ProjectPath = path;
        (int removed, int trimmed) = project.Edit.Clamp(Duration);
        ResetEditing(project.Edit, project.Position);
        OutputDirectory = project.OutputDirectory;
        OutputNeedsConfirmation = ProjectPaths.RequiresOutputDirectoryConfirmation(project.OutputDirectory, present);
        Export = project.Export;
        SnapToKeyframes = project.SnapToKeyframes;
        Mode = project.Mode;
        Notify(nameof(Mode));
        Notify(nameof(SnapToKeyframes));
        if (present.Length > 1)
        {
            // 連続タイムライン（複数の動画）はまだ開けない
            SetStatus(Loc.Get("Status_MultipleSourcesNotYet"), error: true);
        }

        if (removed > 0 || trimmed > 0)
        {
            IsDirty = true;
            Notify(nameof(IsDirty));
            SetStatus(Loc.Format("Status_ClipsAdjusted", removed, trimmed), error: true);
        }
    }

    private static string MessageFor(ProjectFileException exception) => exception.Failure switch
    {
        ProjectFileFailure.NewerFormat => Loc.Format("Project_NewerFormat", exception.Version),
        ProjectFileFailure.TooLarge => Loc.Get("Project_TooLarge"),
        ProjectFileFailure.NotAFile => Loc.Get("Project_NotAFile"),
        _ => Loc.Get("Project_Malformed"),
    };

    /// <summary>動画を読み込む（素材の情報・プレビュー・最初のフレーム）。キーフレームは後から揃う。</summary>
    private async Task<bool> LoadAsync(string path)
    {
        _loading?.Cancel();
        _loading = new CancellationTokenSource();
        CancellationToken cancellation = _loading.Token;
        Close();
        OpenError = null;
        IsLoading = true;
        Notify(nameof(IsLoading));
        Notify(nameof(OpenError));
        SetStatus(Loc.Format("Status_Loading", Path.GetFileName(path)));
        try
        {
            MediaInfo? info = null;
            ProxyService? proxies = null;
            if (_tools is not null)
            {
                var runner = new FFmpegRunner(_tools);
                info = await new MediaProbe(runner).ProbeAsync(path, cancellation);
                proxies = new ProxyService(runner, ProxyService.DefaultCacheRoot);
            }

            var progress = new Progress<double>(value => SetStatus(Loc.Format("Status_MakingProxy", (int)(value * 100))));
            PreviewSource preview = await PreviewOpener.OpenAsync(path, info, proxies, proxyProgress: progress, cancellationToken: cancellation);
            cancellation.ThrowIfCancellationRequested();
            _preview = preview;
            SourcePath = path;
            Info = info ?? InfoFromFrames(preview.Frames, path);
            FrameCount = Math.Max(1, Clock.FrameAt(Info.Duration));
            CurrentFrame = 0;
            IsLoading = false;
            NotifyDocument();
            await ShowFrameAsync(0);
            SetStatus(Describe());
            _ = LoadKeyframesAsync(path, cancellation);
            return true;
        }
        catch (OperationCanceledException)
        {
            return false;
        }
        catch (MediaNotSupportedException)
        {
            ReportOpenError(_tools is null
                ? Loc.Format("Status_NeedsFFmpegToOpen", Path.GetFileName(path), FFmpegLocator.WingetCommand)
                : Loc.Format("Status_CannotOpen", Path.GetFileName(path)));
            return false;
        }
        catch (Exception exception) when (exception is FFmpegException or MediaProbeException or IOException or UnauthorizedAccessException
            or System.Runtime.InteropServices.COMException)
        {
            ReportOpenError(Loc.Format("Status_CannotOpenBecause", Path.GetFileName(path), FirstLine(exception.Message)));
            return false;
        }
    }

    private static string FirstLine(string text) => text.Split('\n', 2)[0].Trim();

    /// <summary>ffmpeg が無いときの素材の情報（Media Foundation が報告した値。キーフレームは分からない）。</summary>
    private static MediaInfo InfoFromFrames(SourceReaderFrameServer frames, string path) => new()
    {
        Duration = frames.Duration,
        Width = frames.SourceWidth,
        Height = frames.SourceHeight,
        FrameRate = frames.Clock.Rate,
        VideoCodec = "video",
        ContainerExtension = Path.GetExtension(path).ToLowerInvariant(),
    };

    private async Task LoadKeyframesAsync(string path, CancellationToken cancellation)
    {
        if (_tools is null || Info is null)
        {
            return;
        }

        try
        {
            Keyframes = await new MediaProbe(new FFmpegRunner(_tools)).KeyframesAsync(path, Info.StartTime, cancellation);
            Notify(nameof(Keyframes));
        }
        catch (Exception exception) when (exception is FFmpegException or OperationCanceledException)
        {
            Keyframes = [];
        }
    }

    private void ReportOpenError(string message)
    {
        IsLoading = false;
        Notify(nameof(IsLoading));
        SetStatus(message, error: true);
        if (!HasMedia)
        {
            OpenError = message;
            Notify(nameof(OpenError));
        }
    }

    private string Describe()
    {
        if (Info is not { } info)
        {
            return "";
        }

        string text = $"{Path.GetFileName(SourcePath)}  {Timecode.Format(info.Duration)}";
        if (info.HasVideo)
        {
            text += $"  {info.Width}x{info.Height}";
            if (info.FrameRate is { } rate)
            {
                text += string.Create(System.Globalization.CultureInfo.InvariantCulture, $"  {rate.Fps:0.###}fps");
            }

            text += $"  {info.VideoCodec}";
        }

        if (UsesProxy)
        {
            text += "  " + Loc.Get("Status_ProxySuffix");
        }

        return text;
    }

    /// <summary>文書を閉じる。</summary>
    public void Close()
    {
        _preview?.Dispose();
        _preview = null;
        SourcePath = null;
        Info = null;
        Keyframes = [];
        FrameCount = 0;
        CurrentFrame = 0;
        NotifyDocument();
    }

    private void NotifyDocument()
    {
        foreach (string name in new[]
        {
            nameof(HasMedia), nameof(SourcePath), nameof(Info), nameof(FrameCount), nameof(Duration), nameof(UsesProxy),
            nameof(UsesHardwareDecode), nameof(Keyframes), nameof(IsLoading), nameof(OpenError), nameof(Clock),
        })
        {
            Notify(name);
        }
    }

    // ------------------------------------------------------------------ フレーム

    /// <summary>そのフレームを表示する（フレームサーバーから。新しい要求が来れば古い要求は捨てる）。</summary>
    public async Task ShowFrameAsync(long frame)
    {
        if (_preview is null)
        {
            return;
        }

        frame = Math.Clamp(frame, 0, Math.Max(0, FrameCount - 1));
        CurrentFrame = frame;
        Notify(nameof(Position));
        try
        {
            DecodedFrame decoded = await _preview.Frames.GetFrameAsync(frame);
            if (decoded.Index <= frame && CurrentFrame == frame)
            {
                FrameReady?.Invoke(decoded, _preview.Rotation);
            }
        }
        catch (OperationCanceledException)
        {
            // より新しい要求に置き換えられた
        }
        catch (System.Runtime.InteropServices.COMException exception)
        {
            SetStatus(Loc.Format("Status_DecodeFailed", exception.Message), error: true);
        }
    }

    public Task StepAsync(long delta) => ShowFrameAsync(CurrentFrame + delta);

    /// <summary>再生が止まった位置（MediaPlayer の位置）のフレームを表示する。</summary>
    public Task ShowPlayerPositionAsync(TimeSpan position) => ShowFrameAsync(Clock.FrameAtPlayerPosition(position));

    /// <summary>再生中の位置の表示だけを更新する（フレームはデコードしない）。</summary>
    public void TrackPlayerPosition(TimeSpan position)
    {
        CurrentFrame = Math.Clamp(Clock.FrameAtPlayerPosition(position), 0, Math.Max(0, FrameCount - 1));
        Notify(nameof(Position));
    }

    // ------------------------------------------------------------------ 編集

    private bool Edit(string labelKey, Action<EditState> body)
    {
        bool changed = _session.Perform(Loc.Get(labelKey), body);
        if (changed)
        {
            IsDirty = true;
            RefreshEdit();
        }

        return changed;
    }

    private void ResetEditing(EditState state, MediaTime position)
    {
        _session.Reset(state);
        IsDirty = false;
        RefreshEdit();
        _ = ShowFrameAsync(Clock.FrameAt(position));
    }

    private void RefreshEdit()
    {
        Clips.Clear();
        int number = 1;
        foreach (Clip clip in State.Clips)
        {
            Clips.Add(new ClipRow
            {
                Id = clip.Id,
                Number = number++,
                Name = clip.Name,
                Enabled = clip.Enabled,
                Duration = Timecode.FormatDuration(clip.Duration),
                Range = $"{Timecode.Format(clip.Start)} – {Timecode.Format(clip.End)}",
            });
        }

        foreach (string name in new[] { nameof(CanUndo), nameof(CanRedo), nameof(UndoLabel), nameof(RedoLabel), nameof(IsDirty), nameof(State) })
        {
            Notify(name);
        }

        EditChanged?.Invoke();
    }

    private MediaTime Snapped(MediaTime time) => Snapping.SnapToKeyframe(time, Keyframes, SnapToKeyframes && Keyframes.Count > 0);

    /// <summary>In 点（time が無ければ再生位置）。動画の範囲に収め、有効ならキーフレームへ吸着する。</summary>
    public void SetIn(MediaTime? time = null)
    {
        if (!HasMedia)
        {
            return;
        }

        MediaTime value = Snapped((time ?? Position).Clamped(MediaTime.Zero, Duration));
        Edit("Edit_SetIn", s => s.InPoint = value);
        SetStatus(Loc.Format("Status_In", Timecode.Format(value)));
    }

    public void SetOut(MediaTime? time = null)
    {
        if (!HasMedia)
        {
            return;
        }

        MediaTime value = Snapped((time ?? Position).Clamped(MediaTime.Zero, Duration));
        Edit("Edit_SetOut", s => s.OutPoint = value);
        SetStatus(Loc.Format("Status_Out", Timecode.Format(value)));
    }

    /// <summary>In〜Out をクリップに追加する（追加すると複数一括モードへ）。</summary>
    public void AddClip()
    {
        if (State.InOutRange is not TimeRange range)
        {
            SetStatus(Loc.Get("Status_NeedInOut"), error: true);
            return;
        }

        if (range.Duration < EditConstants.MinClipDuration)
        {
            SetStatus(Loc.Get("Status_RangeTooShort"), error: true);
            return;
        }

        Edit("Edit_AddClip", s => s.Add(range));
        Mode = EditMode.Batch;
        Notify(nameof(Mode));
        SetStatus(Loc.Format("Status_ClipAdded", State.Count));
    }

    /// <summary>再生位置でカットする（規則は spec/SPEC-CORE.md §5.2）。</summary>
    public void CutAtPlayhead()
    {
        if (!HasMedia)
        {
            return;
        }

        TimeRange region = CutPlanner.Region(State.InOutRange, Position, Duration);
        CutPlan? plan = CutPlanner.Plan(State.Clips, Position, region, Snapping.CutSnapper(Keyframes, SnapToKeyframes));
        if (plan is null)
        {
            SetStatus(Loc.Get("Status_CannotCutHere"), error: true);
            return;
        }

        Edit("Edit_Cut", s => s.ApplyCut(plan));
        Mode = EditMode.Batch;
        Notify(nameof(Mode));
        SetStatus(Loc.Format("Status_Cut", Timecode.Format(plan.At)));
    }

    public void SetEnabled(Guid id, bool enabled) => Edit(enabled ? "Edit_Check" : "Edit_Uncheck", s => s.SetEnabled(id, enabled));

    public void Rename(Guid id, string name) => Edit("Edit_Rename", s => s.Rename(id, name));

    public void RemoveClip(Guid id) => Edit("Edit_Remove", s => s.Remove(id));

    public void SelectClip(Guid id)
    {
        int index = State.IndexOf(id);
        if (index >= 0)
        {
            _ = ShowFrameAsync(Clock.FrameAt(State.Clips[index].Start));
        }
    }

    public void Undo()
    {
        if (_session.Undo() is string label)
        {
            IsDirty = true;
            RefreshEdit();
            SetStatus(Loc.Format("Status_Undone", label));
        }
    }

    public void Redo()
    {
        if (_session.Redo() is string label)
        {
            IsDirty = true;
            RefreshEdit();
            SetStatus(Loc.Format("Status_Redone", label));
        }
    }

    // ------------------------------------------------------------------ 保存

    /// <summary>プロジェクトを保存する（path が無ければ今のプロジェクト）。</summary>
    public bool SaveProject(string path)
    {
        if (SourcePath is null)
        {
            SetStatus(Loc.Get("Status_NothingToSave"), error: true);
            return false;
        }

        var file = new ProjectFile
        {
            Edit = State.Clone(),
            Position = Position,
            OutputDirectory = OutputDirectory,
            Export = Export,
            SnapToKeyframes = SnapToKeyframes,
            Mode = Mode,
        };
        file.Sources.Add(SourcePath);
        try
        {
            ProjectFileWriter.Write(file, path, typeof(EditorViewModel).Assembly.GetName().Version?.ToString(3) ?? "0.1.0");
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
        {
            SetStatus(Loc.Format("Status_SaveFailed", exception.Message), error: true);
            return false;
        }

        ProjectPath = path;
        IsDirty = false;
        Notify(nameof(ProjectPath));
        Notify(nameof(IsDirty));
        SetStatus(Loc.Format("Status_Saved", Path.GetFileName(path)));
        return true;
    }

    /// <summary>保存のパネルに出す既定のファイル名。</summary>
    public string DefaultProjectName =>
        FileNameSanitizer.Sanitize(Path.GetFileNameWithoutExtension(SourcePath ?? "untitled"), "untitled") + "." + ProjectFile.FileExtension;

    // ------------------------------------------------------------------ 小道具

    private void Set<T>(ref T field, T value, [CallerMemberName] string name = "")
    {
        if (!EqualityComparer<T>.Default.Equals(field, value))
        {
            field = value;
            Notify(name);
        }
    }

    private void Notify(string name) => PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(name));

    public void Dispose()
    {
        _loading?.Cancel();
        _loading?.Dispose();
        _preview?.Dispose();
    }
}
