@echo off
rem  --- keep this file in CP932 (Shift-JIS) with CRLF line endings ---
chcp 932 >nul 2>&1
rem  Photo Cleaner  起動
rem      ダブルクリック                       そのまま起動
rem      写真・フォルダをこのファイルに落とす  メニューがその写真を預かって起動
setlocal
cd /d "%~dp0"
if not exist "%~dp0PhotoCleaner.exe" (
    echo [エラー] PhotoCleaner.exe が見つかりません。start.bat と同じフォルダに置いてください。
    pause
    exit /b 1
)
start "" "%~dp0PhotoCleaner.exe" %*
exit /b 0
