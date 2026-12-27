@echo off
chcp 65001 > nul
cd /d "%~dp0"

echo ==================================================
echo   ジェミ予想2（SIM1000 V3.3）即PAT 選択式自動購入
echo ==================================================
echo.
echo [1] 実行モードを選択してください:
echo   1: ドライラン（テスト実行・送信なし・推奨）
echo   2: 本番購入（即PATへ実送信）
echo   3: ログイン接続テストのみ（購入なし・.env.ipat認証確認用）
echo.
set /p MODE_CHOICE=選択 [1/2/3]: 
if "%MODE_CHOICE%"=="3" goto CHECK_SELENIUM_LOGIN_TEST
if "%MODE_CHOICE%"=="1" goto ASK_BET_TYPE
if "%MODE_CHOICE%"=="2" goto ASK_BET_TYPE
echo 入力が無効です。終了します。
pause
exit /b 1

:ASK_BET_TYPE
echo.
echo [2] 購入する買い方を選択してください:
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

if "%MODE_CHOICE%"=="1" (
  echo.
  echo 実行コマンド: python src\auto_bet_ipat.py --bet-type %BET_TYPE%
  echo.
  python src\auto_bet_ipat.py --bet-type %BET_TYPE%
  goto END
)

:CHECK_SELENIUM_LIVE
call :ENSURE_SELENIUM
if errorlevel 1 goto END
echo.
echo 実行コマンド: python src\auto_bet_ipat.py --bet-type %BET_TYPE% --live
echo.
python src\auto_bet_ipat.py --bet-type %BET_TYPE% --live
goto END

:CHECK_SELENIUM_LOGIN_TEST
call :ENSURE_SELENIUM
if errorlevel 1 goto END
echo.
echo 実行コマンド: python src\auto_bet_ipat.py --login-test
echo.
python src\auto_bet_ipat.py --login-test
goto END

:ENSURE_SELENIUM
python -c "import selenium" >nul 2>&1
if not errorlevel 1 exit /b 0
echo.
echo [INFO] 本番購入・ログイン接続テストには Selenium が必要です。
echo        （Selenium 4 は Chrome / Edge ドライバを自動管理します）
set /p INST_SEL=今すぐ `pip install selenium` を実行しますか？ [Y/N]: 
if /I "%INST_SEL%"=="Y" (
  python -m pip install selenium
  if errorlevel 1 (
    echo [ERROR] Selenium のインストールに失敗しました。手動で `pip install selenium` を実行してください。
    exit /b 1
  )
  exit /b 0
)
echo [CANCEL] `pip install selenium` を実行後に再試行してください。
exit /b 1

:END
echo.
pause
