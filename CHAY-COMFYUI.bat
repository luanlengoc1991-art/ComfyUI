@echo off
cd /d "%~dp0"
set "EXTRA_ARGS="
if exist "user\comfyui-extra-args.txt" (
  for /f "usebackq eol=# delims=" %%A in ("user\comfyui-extra-args.txt") do call set "EXTRA_ARGS=%%EXTRA_ARGS%% %%A"
)
start "" http://127.0.0.1:8188
venv\Scripts\python.exe main.py --windows-standalone-build --enable-manager --enable-assets --disable-fast-disk %EXTRA_ARGS%
pause
