@echo off
setlocal
cd /d "%~dp0"
echo ============================================
echo  Jarvis-Lite (DesktopAgent) - EXE build
echo ============================================
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if errorlevel 1 (
    echo [WARN] requirements.txt install failed ^(PyAudio wheel missing ho sakta hai^).
    echo [WARN] Core packages dobara try kar raha hoon; PyAudio ke bina voice-input text-mode par fallback karega.
    python -m pip install openai SpeechRecognition pyttsx3 edge-tts certifi mss psutil pyautogui Pillow
)
python -m pip install pyinstaller
python -m PyInstaller --onefile --windowed --name "DesktopAgent" --clean --icon=app_icon.ico --add-data "app_icon.ico;." --hidden-import pyttsx3.drivers --hidden-import pyttsx3.drivers.sapi5 --hidden-import speech_recognition --hidden-import pyaudio --hidden-import pyautogui --hidden-import psutil --hidden-import openai --hidden-import edge_tts --hidden-import certifi --hidden-import mss --hidden-import PIL main.py
if errorlevel 1 (
    echo [ERROR] PyInstaller build failed. Upar error dekhein.
    pause
    exit /b 1
)
echo.
echo Build successful: dist\DesktopAgent.exe
pause
