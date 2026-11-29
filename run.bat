@echo off
cd /d "%~dp0"
echo Checking Flask is installed...
python -m pip install --quiet --disable-pip-version-check -r requirements.txt
echo Starting X Tools...
python app.py
pause
