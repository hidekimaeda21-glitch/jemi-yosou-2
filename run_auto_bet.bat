@echo off
chcp 65001 > nul
cd /d "%~dp0"

echo ==================================================
echo   ジェミ予想2（SIM1000 V3.3）即PAT 選択式自動購入
echo ==================================================
echo.
echo [1] 購入する買い方を選択してください:
echo   1: box       （3連複 5頭BOX 10点のみ）
echo   2: formation （3連複 フォーメーションB 7頭12点のみ）
echo   3: both      （BOX ＋ フォーメーションB 両方）
echo.
set /p BET_CHOICE=選択 [1/2/3]: 
set BET_TYPE=
if "%BET_CHOICE%"=="1" set BET_TYPE=box
if "%BET_CHOICE%"=="2" set BET_TYPE=formation
if "%BET_CHOICE%"=="3" set BET_TYPE=both
if "%BET_TYPE%"=="" (
  echo 入力が無効です。終了します。
  pause
  exit /b 1
)

echo.
echo [2] 実行モードを選択してください:
echo   1: ドライラン（テスト実行・送信なし・推奨）
echo   2: 本番購入（即PATへ実送信）
echo.
set /p MODE_CHOICE=選択 [1/2]: 
set LIVE_FLAG=
if "%MODE_CHOICE%"=="1" set LIVE_FLAG=
if "%MODE_CHOICE%"=="2" set LIVE_FLAG=--live
if not "%MODE_CHOICE%"=="1" if not "%MODE_CHOICE%"=="2" (
  echo 入力が無効です。終了します。
  pause
  exit /b 1
)

echo.
echo 実行コマンド: python src\auto_bet_ipat.py --bet-type %BET_TYPE% %LIVE_FLAG%
echo.
python src\auto_bet_ipat.py --bet-type %BET_TYPE% %LIVE_FLAG%
echo.
pause
