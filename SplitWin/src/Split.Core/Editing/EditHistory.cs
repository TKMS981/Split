namespace Split.Core.Editing;

/// <summary>
/// 編集の履歴（spec/SPEC-CORE.md §5.5）。操作の前の状態と操作名を積む。新しい操作で Redo は捨て、上限を超えたら古いものから捨てる。
/// </summary>
public sealed class EditSession
{
    private readonly List<(string Label, EditState State)> _undo = [];
    private readonly List<(string Label, EditState State)> _redo = [];

    public EditSession(int limit = EditConstants.HistoryLimit)
    {
        Limit = Math.Max(1, limit);
    }

    public int Limit { get; }

    public EditState State { get; private set; } = new();

    public bool CanUndo => _undo.Count > 0;

    public bool CanRedo => _redo.Count > 0;

    public string? UndoLabel => _undo.Count > 0 ? _undo[^1].Label : null;

    public string? RedoLabel => _redo.Count > 0 ? _redo[^1].Label : null;

    /// <summary>body で状態を変える。実際に変わったときだけ履歴に積む。変わったら true。</summary>
    public bool Perform(string label, Action<EditState> body)
    {
        ArgumentNullException.ThrowIfNull(body);
        EditState before = State.Clone();
        body(State);
        if (State.ContentEquals(before))
        {
            return false;
        }

        _undo.Add((label, before));
        if (_undo.Count > Limit)
        {
            _undo.RemoveRange(0, _undo.Count - Limit);
        }

        _redo.Clear();
        return true;
    }

    /// <summary>取り消す。戻した操作の名前（無ければ null）。</summary>
    public string? Undo()
    {
        if (_undo.Count == 0)
        {
            return null;
        }

        (string label, EditState state) = _undo[^1];
        _undo.RemoveAt(_undo.Count - 1);
        _redo.Add((label, State));
        State = state;
        return label;
    }

    public string? Redo()
    {
        if (_redo.Count == 0)
        {
            return null;
        }

        (string label, EditState state) = _redo[^1];
        _redo.RemoveAt(_redo.Count - 1);
        _undo.Add((label, State));
        State = state;
        return label;
    }

    /// <summary>文書を開き直したときなど、履歴ごと置き換える。</summary>
    public void Reset(EditState state)
    {
        ArgumentNullException.ThrowIfNull(state);
        State = state;
        _undo.Clear();
        _redo.Clear();
    }
}
