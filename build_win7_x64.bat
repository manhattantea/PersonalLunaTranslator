@echo off
cd /d "%~dp0"

python src/scripts/build_lunatranslator.py cpp x64 win7 || exit /b 1
python src/scripts/build_lunatranslator.py hook x64 win7 || exit /b 1
python src/scripts/build_lunatranslator.py pyrt x64 3.7.9 win7 || exit /b 1
python src/scripts/build_lunatranslator.py merge x64 win7 || exit /b 1
