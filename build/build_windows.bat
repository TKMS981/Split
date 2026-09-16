@echo off
rem Windows 用に dist\Split.exe を作る。
rem   build\build_windows.bat
rem
rem このファイルは UTF-8 なので、メッセージを正しく出すためにコードページを
rem 切り替えてから実行する (切り替えはこのウィンドウ内だけの一時的なもの)。
chcp 65001 >nul
setlocal
cd /d "%~dp0\.."

rem 仮想環境があればそれを使う。素の python にすると、有効化を忘れたときに
rem システム側の Python へ pip install してしまう。
set PYTHON=python
if exist "..\.venv\Scripts\python.exe" set PYTHON=..\.venv\Scripts\python.exe
if exist ".venv\Scripts\python.exe" set PYTHON=.venv\Scripts\python.exe

echo ==^> 使用する Python: %PYTHON%
%PYTHON% --version
if errorlevel 1 (
    echo !! Python を実行できませんでした
    exit /b 1
)

echo ==^> 依存関係を確認
%PYTHON% -m pip install --quiet --upgrade pyinstaller
%PYTHON% -m pip install --quiet -r requirements.txt

echo ==^> 以前の成果物を削除
if exist dist\Split.exe del /q dist\Split.exe
if exist build\work rmdir /s /q build\work

echo ==^> PyInstaller を実行
%PYTHON% -m PyInstaller --noconfirm --clean ^
    --distpath dist --workpath build\work ^
    build\Split.spec

if not exist dist\Split.exe (
    echo !! Split.exe が生成されませんでした
    exit /b 1
)

echo.
echo 完了: dist\Split.exe
echo (コンソール非表示のシングルファイル実行形式です)
echo 配布はこのファイル 1 つをコピーするだけで完了します。
endlocal
