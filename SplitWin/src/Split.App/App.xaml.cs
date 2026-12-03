using Microsoft.UI.Xaml;

namespace Split.App;

[System.Diagnostics.CodeAnalysis.SuppressMessage("Design", "CA1001", Justification = "ウィンドウは閉じたときに自分で破棄する（Closed → Dispose）")]
public partial class App : Application
{
    /// <summary>
    /// 起動の確認用: 最初のフレームを描き、翻訳した文字列が引けることを確かめて、終了コード 0（失敗は 1）で終わる。
    /// </summary>
    internal const string SmokeTestSwitch = "--smoke-test";

    /// <summary>確認用: 開いたファイルに対して操作の台本を実行する（MainWindow.RunScriptAsync）。</summary>
    internal const string UiScriptSwitch = "--ui-script";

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

        // コマンドラインで渡されたファイル（エクスプローラーの「プログラムから開く」など）
        string? file = Environment.GetCommandLineArgs().Skip(1).FirstOrDefault(arg => !arg.StartsWith("--", StringComparison.Ordinal) && !arg.Contains(',', StringComparison.Ordinal) && File.Exists(arg));
        if (file is not null)
        {
            string[] commandLine = Environment.GetCommandLineArgs();
            int scriptIndex = Array.IndexOf(commandLine, UiScriptSwitch);
            _window.OpenFromCommandLine(Path.GetFullPath(file), scriptIndex >= 0 && scriptIndex + 1 < commandLine.Length ? commandLine[scriptIndex + 1] : null);
        }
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
