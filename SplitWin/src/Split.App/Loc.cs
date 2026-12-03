using Microsoft.Windows.ApplicationModel.Resources;

namespace Split.App;

/// <summary>コードから使う文字列（Strings/*/Resources.resw）。引数は {0}, {1} … で埋める。</summary>
internal static class Loc
{
    private static readonly ResourceLoader Loader = new();

    public static string Get(string key) => Loader.GetString(key) is { Length: > 0 } text ? text : key;

    public static string Format(string key, params object[] arguments) =>
        string.Format(System.Globalization.CultureInfo.CurrentCulture, Get(key), arguments);
}
