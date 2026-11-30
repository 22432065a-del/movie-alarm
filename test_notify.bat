@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 영화 예매 오픈 알리미

rem ── 파이썬 찾기 ─────────────────────────────
set "PY="
py -3 -c "1" >nul 2>nul && set "PY=py -3"
if not defined PY (
  python -c "1" >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo [!] 파이썬이 설치되어 있지 않아요.
  echo.
  choice /c YN /m "지금 자동으로 설치할까요? (Y=예, N=아니오)"
  if errorlevel 2 (
    echo https://www.python.org/downloads/ 에서 설치한 뒤 다시 실행해 주세요.
    pause
    exit /b 1
  )
  winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
  echo.
  echo 설치가 끝났으면 이 창을 닫고 이 파일을 다시 더블클릭해 주세요.
  pause
  exit /b 0
)

rem ── ntfy 채널 이름 ───────────────────────────
if not exist ntfy_topic.txt (
  echo 휴대폰 ntfy 앱에서 구독한 채널 이름을 입력하고 Enter 를 누르세요.
  set /p "TOPIC=채널 이름: "
  call :save_topic
)

echo 필요한 구성요소를 확인하는 중...
%PY% -m pip install -q --disable-pip-version-check -r requirements.txt
%PY% movie_alarm.py --test-notify
echo.
echo ── 지금 이 PC에서 조회가 되는지 확인 ──
%PY% movie_alarm.py --dry-run
echo.
echo 위에 "조회 실패" 가 없으면 정상이에요.
pause

goto :eof
:save_topic
if "%TOPIC%"=="" (
  echo 채널 이름이 비어 있어요. 다시 실행해 주세요.
  pause
  exit
)
> ntfy_topic.txt echo %TOPIC%
echo 저장했어요: ntfy_topic.txt
goto :eof
