@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 영화 예매 오픈 알리미

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo [!] 파이썬이 설치되어 있지 않아요.
  echo     https://www.python.org/downloads/ 에서 설치한 뒤 다시 실행해 주세요.
  echo     설치할 때 "Add python.exe to PATH" 에 꼭 체크하세요.
  pause
  exit /b 1
)
if not exist ntfy_topic.txt (
  echo [!] ntfy_topic.txt 파일이 없어요.
  echo     이 폴더에 메모장으로 ntfy_topic.txt 를 만들고, ntfy 채널 이름을 한 줄 적어 저장해 주세요.
  pause
  exit /b 1
)
echo 필요한 구성요소를 확인하는 중...
%PY% -m pip install -q --disable-pip-version-check -r requirements.txt
%PY% movie_alarm.py --test-notify
echo.
%PY% movie_alarm.py --dry-run
pause
