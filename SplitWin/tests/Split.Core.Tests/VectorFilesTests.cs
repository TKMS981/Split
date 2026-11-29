namespace Split.Core.Tests;

public sealed class VectorFilesTests
{
    private static readonly string[] Expected =
    [
        "clamp.json", "cut.json", "export.json", "filename.json", "framerate.json", "mediatime.json",
        "nametemplate.json", "project.json", "snapping.json", "timecode.json", "timeline.json",
    ];

    [Fact]
    public void All_vector_files_are_copied_next_to_the_tests()
    {
        string directory = Path.Combine(AppContext.BaseDirectory, "vectors");
        string[] names = [.. Directory.GetFiles(directory, "*.json").Select(Path.GetFileName).Order(StringComparer.Ordinal)!];
        Assert.Equal(Expected, names);
    }
}
