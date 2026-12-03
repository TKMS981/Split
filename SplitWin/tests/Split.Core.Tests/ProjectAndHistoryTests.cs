using System.Text;
using System.Text.Json;
using Split.Core.Editing;
using Split.Core.Export;
using Split.Core.Projects;
using Split.Core.Time;

namespace Split.Core.Tests;

public sealed class EditSessionTests
{
    [Fact]
    public void Only_real_changes_are_recorded_and_undo_redo_restore_them()
    {
        var session = new EditSession();
        Assert.False(session.Perform("nothing", _ => { }));
        Assert.False(session.CanUndo);

        session.Perform("add", s => s.Add(TimeRange.FromSeconds(0, 1)));
        session.Perform("in", s => s.InPoint = MediaTime.FromSeconds(0.5));
        Assert.Equal("in", session.UndoLabel);
        Assert.Equal("in", session.Undo());
        Assert.Null(session.State.InPoint);
        Assert.Equal("in", session.Redo());
        Assert.Equal(MediaTime.FromSeconds(0.5), session.State.InPoint);

        session.Undo();
        session.Perform("cut", s => s.Add(TimeRange.FromSeconds(2, 3)));
        Assert.False(session.CanRedo);   // 新しい操作で Redo は捨てる
        Assert.Equal(2, session.State.Count);
    }

    [Fact]
    public void History_is_limited()
    {
        var session = new EditSession(limit: 3);
        for (int i = 0; i < 5; i++)
        {
            session.Perform($"step {i}", s => s.Add(TimeRange.FromSeconds(i, i + 1)));
        }

        int undone = 0;
        while (session.Undo() is not null)
        {
            undone++;
        }

        Assert.Equal(3, undone);
        Assert.Equal(2, session.State.Count);
    }
}

public sealed class CutRegionTests
{
    [Fact]
    public void In_out_is_the_region_only_when_it_contains_the_cut()
    {
        var inOut = TimeRange.FromSeconds(1, 3);
        MediaTime duration = MediaTime.FromSeconds(10);
        Assert.Equal(inOut, CutPlanner.Region(inOut, MediaTime.FromSeconds(2), duration));
        Assert.Equal(new TimeRange(MediaTime.Zero, duration), CutPlanner.Region(inOut, MediaTime.FromSeconds(5), duration));
        Assert.Equal(new TimeRange(MediaTime.Zero, duration), CutPlanner.Region(inOut, MediaTime.FromSeconds(3), duration));   // 端は外
        Assert.Equal(new TimeRange(MediaTime.Zero, duration), CutPlanner.Region(null, MediaTime.FromSeconds(2), duration));
    }
}

public sealed class ProjectPathTests
{
    private static PathEnvironment Environment(params string[] existing)
    {
        var files = new HashSet<string>(existing, StringComparer.OrdinalIgnoreCase);
        return new PathEnvironment(files.Contains, path => files.Contains(path.TrimEnd('\\') + @"\"), @"C:\Users\u");
    }

    [Theory]
    [InlineData(@"C:\v\a.mp4", true)]
    [InlineData(@"\\server\share\a.mp4", true)]
    [InlineData(@"media/a.mp4", true)]
    [InlineData(@"\\?\C:\v\a.mp4", false)]
    [InlineData(@"\\.\PhysicalDrive0", false)]
    [InlineData(@"C:\v\a.mp4:hidden", false)]
    [InlineData(@"C:\v\CON\a.mp4", false)]
    [InlineData(@"C:\v\nul.txt", false)]
    [InlineData("C:\\v\\a\0.mp4", false)]
    [InlineData(@"C:\v\CONSOLE.mp4", true)]
    public void Acceptable_paths(string path, bool expected) => Assert.Equal(expected, ProjectPaths.IsAcceptable(path));

    [Fact]
    public void Sources_resolve_from_the_absolute_path_then_the_relative_path()
    {
        PathEnvironment environment = Environment(@"C:\p\media\a.mp4", @"D:\old\b.mp4");
        Assert.Equal(@"D:\old\b.mp4", ProjectPaths.ResolveSource(@"D:\old\b.mp4", "media/b.mp4", @"C:\p", environment));
        // 絶対パスが無ければ相対パス（/ でも \ でも）
        Assert.Equal(@"C:\p\media\a.mp4", ProjectPaths.ResolveSource(@"E:\gone\a.mp4", "media/a.mp4", @"C:\p", environment));
        Assert.Equal(@"C:\p\media\a.mp4", ProjectPaths.ResolveSource(@"E:\gone\a.mp4", @"media\a.mp4", @"C:\p", environment));
        // Mac で保存したプロジェクト（POSIX の絶対パス）
        Assert.Equal(@"C:\p\media\a.mp4", ProjectPaths.ResolveSource("/Users/a/Movies/a.mp4", "media/a.mp4", @"C:\p", environment));
        // どちらも無ければ元のパス（見つからないファイルとして示す）
        Assert.Equal(@"E:\gone\c.mp4", ProjectPaths.ResolveSource(@"E:\gone\c.mp4", "media/c.mp4", @"C:\p", environment));
        Assert.Equal("/Users/a/c.mp4", ProjectPaths.ResolveSource("/Users/a/c.mp4", "c.mp4", @"C:\p", environment));
        // 使えないパスは捨てる
        Assert.Null(ProjectPaths.ResolveSource(@"\\.\PhysicalDrive0", null, @"C:\p", environment));
        // 相対パスはカレントディレクトリでなくプロジェクトのフォルダから。上へ辿るのは可
        Assert.Equal(@"C:\media\x.mp4", ProjectPaths.ResolveSource("../media/x.mp4", null, @"C:\p", environment));
        Assert.Equal(@"C:\Users\u\v\x.mp4", ProjectPaths.ResolveSource("~/v/x.mp4", null, @"C:\p", environment));
    }

    [Fact]
    public void Output_directory_must_be_an_existing_absolute_folder()
    {
        PathEnvironment environment = Environment(@"C:\out\", @"\\nas\share\out\");
        Assert.Equal(@"C:\out", ProjectPaths.ExistingOutputDirectory(@"C:\out", environment));
        Assert.Equal(@"\\nas\share\out", ProjectPaths.ExistingOutputDirectory(@"\\nas\share\out", environment));
        Assert.Null(ProjectPaths.ExistingOutputDirectory(@"..\..\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup", environment));
        Assert.Null(ProjectPaths.ExistingOutputDirectory(@"C:\nowhere", environment));
        Assert.Null(ProjectPaths.ExistingOutputDirectory("/Users/a/out", environment));
        Assert.Null(ProjectPaths.ExistingOutputDirectory(@"\\?\C:\out", environment));
    }

    [Fact]
    public void Relative_paths_are_written_with_forward_slashes()
    {
        Assert.Equal("media/a.mp4", ProjectPaths.RelativePath(@"C:\p\media\a.mp4", @"C:\p"));
        Assert.Equal("../v/a.mp4", ProjectPaths.RelativePath(@"C:\v\a.mp4", @"C:\p"));
        Assert.Null(ProjectPaths.RelativePath(@"D:\v\a.mp4", @"C:\p"));
    }

    [Fact]
    public void Output_folder_from_a_project_needs_confirmation_unless_it_is_a_source_folder()
    {
        Assert.False(ProjectPaths.RequiresOutputDirectoryConfirmation(null, [@"C:\v\a.mp4"]));
        Assert.False(ProjectPaths.RequiresOutputDirectoryConfirmation(@"c:\V\", [@"C:\v\a.mp4"]));
        Assert.True(ProjectPaths.RequiresOutputDirectoryConfirmation(@"C:\Users\u\AppData\Roaming", [@"C:\v\a.mp4"]));
    }
}

public sealed class ProjectFileIOTests : IDisposable
{
    private readonly string _directory = Path.Combine(Path.GetTempPath(), "split-project-tests-" + Guid.NewGuid().ToString("N"));

    public ProjectFileIOTests() => Directory.CreateDirectory(_directory);

    public void Dispose() => Directory.Delete(_directory, recursive: true);

    private string Touch(string relative)
    {
        string path = Path.Combine(_directory, relative);
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        File.WriteAllBytes(path, []);
        return path;
    }

    [Fact]
    public void Round_trip_keeps_everything_and_writes_the_shared_format()
    {
        string source = Touch(@"media\動画 1.mp4");
        var state = new EditState();
        state.Add(new Clip(new TimeRange(MediaTime.FromValue(1001, 30000), MediaTime.FromSeconds(3)), "a", "メモ"));
        state.Add(new Clip(TimeRange.FromSeconds(4, 5), enabled: false));
        state.InPoint = MediaTime.FromSeconds(1);
        var file = new ProjectFile
        {
            Edit = state,
            Position = MediaTime.FromSeconds(1.25),
            Mode = EditMode.Batch,
            Loop = true,
            OutputDirectory = _directory,
            Export = new ExportSettings { AudioMode = AudioMode.AudioWav, CutAccuracy = CutAccuracy.Exact, Crop = new CropRatio(0.1, 0.2, 0.3, 0.4) },
        };
        file.Sources.Add(source);
        string projectPath = Path.Combine(_directory, "p.splitproj");
        ProjectFileWriter.Write(file, projectPath, "0.1.0");

        using (JsonDocument json = JsonDocument.Parse(File.ReadAllBytes(projectPath)))
        {
            JsonElement root = json.RootElement;
            Assert.Equal(2, root.GetProperty("format").GetInt32());
            Assert.Equal("media/動画 1.mp4", root.GetProperty("sources")[0].GetProperty("relative").GetString());
            Assert.Equal("音声のみ（WAV）", root.GetProperty("export").GetProperty("audio_mode").GetString());
            Assert.False(root.GetProperty("export").TryGetProperty("overwrite", out _));   // 上書きの設定は書かない
            string[] keys = [.. root.EnumerateObject().Select(p => p.Name)];
            Assert.Equal(keys.Order(StringComparer.Ordinal), keys);
        }

        ProjectFile loaded = ProjectFile.Read(projectPath);
        Assert.True(loaded.Edit.ContentEquals(file.Edit));
        Assert.Equal(file.Position, loaded.Position);
        Assert.Equal([source], loaded.Sources);
        Assert.Equal(_directory, loaded.OutputDirectory);
        Assert.Equal(EditMode.Batch, loaded.Mode);
        Assert.True(loaded.Loop);
        Assert.Equal(file.Export.Crop, loaded.Export.Crop);
        Assert.Equal(CutAccuracy.Exact, loaded.Export.CutAccuracy);
        Assert.Empty(Directory.GetFiles(_directory, "*.tmp-*"));
    }

    [Fact]
    public void A_moved_project_folder_finds_its_media_through_the_relative_path()
    {
        string source = Touch(@"old\media\a.mp4");
        var file = new ProjectFile();
        file.Sources.Add(source);
        string projectPath = Path.Combine(_directory, "old", "p.splitproj");
        ProjectFileWriter.Write(file, projectPath, "0.1.0");
        Directory.Move(Path.Combine(_directory, "old"), Path.Combine(_directory, "new"));

        ProjectFile loaded = ProjectFile.Read(Path.Combine(_directory, "new", "p.splitproj"));
        Assert.Equal([Path.Combine(_directory, "new", "media", "a.mp4")], loaded.Sources);
    }

    [Fact]
    public void A_project_saved_on_a_mac_opens_with_its_relative_paths()
    {
        string media = Touch(@"mac\media\a.mp4");
        string projectPath = Path.Combine(_directory, "mac", "p.splitproj");
        File.WriteAllText(projectPath, """
            {"format": 2, "sources": [{"path": "/Users/a/Movies/a.mp4", "relative": "media/a.mp4"}, {"path": "/Users/a/Movies/gone.mp4"}],
             "edit": {"clips": [{"start": 0, "end": 1, "start_flicks": 0, "end_flicks": 705600000}]},
             "export": {"output_dir": "/Users/a/Desktop"}}
            """, Encoding.UTF8);
        ProjectFile loaded = ProjectFile.Read(projectPath);
        Assert.Equal([media, "/Users/a/Movies/gone.mp4"], loaded.Sources);
        Assert.Equal(["/Users/a/Movies/gone.mp4"], loaded.MissingSources(PathEnvironment.System));
        Assert.Null(loaded.OutputDirectory);   // Mac のフォルダは使わない（元の動画と同じフォルダ）
        Assert.Single(loaded.Edit.Clips);
    }

    [Fact]
    public void Folders_devices_and_huge_files_are_not_read_as_projects()
    {
        Assert.Equal(ProjectFileFailure.NotAFile, Assert.Throws<ProjectFileException>(() => ProjectFile.Read(_directory)).Failure);
        Assert.Equal(ProjectFileFailure.NotAFile, Assert.Throws<ProjectFileException>(() => ProjectFile.Read(@"\\.\NUL")).Failure);
        Assert.Equal(ProjectFileFailure.NotAFile, Assert.Throws<ProjectFileException>(() => ProjectFile.Read(Path.Combine(_directory, "CON"))).Failure);
        string big = Path.Combine(_directory, "big.splitproj");
        using (FileStream stream = File.Create(big))
        {
            stream.SetLength(ProjectFile.MaxFileSize + 1);
        }

        Assert.Equal(ProjectFileFailure.TooLarge, Assert.Throws<ProjectFileException>(() => ProjectFile.Read(big)).Failure);
        Assert.Throws<FileNotFoundException>(() => ProjectFile.Read(Path.Combine(_directory, "none.splitproj")));
    }
}
