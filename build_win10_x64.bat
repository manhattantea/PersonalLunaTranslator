@echo off
cd /d "%~dp0"

python src/scripts/build_lunatranslator.py cpp x64 win10 || exit /b 1
python src/scripts/build_lunatranslator.py hook x64 win10 || exit /b 1
python src/scripts/build_lunatranslator.py pyrt x64 3.13.13 win10 || exit /b 1
python src/scripts/build_lunatranslator.py merge x64 win10 || exit /b 1
