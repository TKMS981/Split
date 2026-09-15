@echo off
rem Windows 用に Split.exe を作る。
rem   build\build_windows.bat
setlocal
cd /d "%~dp0\.."

set PYTHON=python
echo ==^> 依存関係を確認
%PYTHON% -m pip install --quiet --upgrade pyinstaller
%PYTHON% -m pip install --quiet -r requirements.txt

echo ==^> 以前の成果物を削除
if exist build\dist rmdir /s /q build\dist
if exist build\work rmdir /s /q build\work

echo ==^> PyInstaller を実行
%PYTHON% -m PyInstaller --noconfirm --clean ^
    --distpath build\dist --workpath build\work ^
    build\Split.spec

if not exist build\dist\Split.exe (
    echo !! Split.exe が生成されませんでした
    exit /b 1
)

echo.
echo 完了: build\dist\Split.exe
echo (コンソール非表示のシングルファイル実行形式です)
endlocal
