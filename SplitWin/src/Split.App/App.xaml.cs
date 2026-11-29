using Microsoft.UI.Xaml;

namespace Split.App;

public partial class App : Application
{
    /// <summary>
    /// 起動の確認用: 最初のフレームを描き、翻訳した文字列が引けることを確かめて、終了コード 0（失敗は 1）で終わる。
    /// </summary>
    internal const string SmokeTestSwitch = "--smoke-test";

    private MainWindow? _window;

    public App()
    {
        InitializeComponent();
    }

    protected override void OnLaunched(LaunchActivatedEventArgs args)
    {
        bool smokeTest = Environment.GetCommandLineArgs().Contains(SmokeTestSwitch, StringComparer.OrdinalIgnoreCase);
        if (smokeTest)
        {
            UnhandledException += (_, e) => FailSmokeTest(e.Exception);
        }

        try
        {
            _window = new MainWindow();
        }
        catch (Exception exception) when (smokeTest)
        {
            FailSmokeTest(exception);
            return;
        }

        if (smokeTest)
        {
            _window.FirstFrameRendered += (_, ok) =>
            {
                Environment.ExitCode = ok ? 0 : 1;
                Exit();
            };
        }

        _window.Activate();
    }

    /// <summary>起動の確認に失敗した理由を %TEMP%\Split\smoke-test.log に書いて、終了コード 1 で終わる。</summary>
    private void FailSmokeTest(Exception exception)
    {
        string directory = Path.Combine(Path.GetTempPath(), "Split");
        Directory.CreateDirectory(directory);
        File.WriteAllText(Path.Combine(directory, "smoke-test.log"), exception.ToString());
        Environment.ExitCode = 1;
        Exit();
    }
}
