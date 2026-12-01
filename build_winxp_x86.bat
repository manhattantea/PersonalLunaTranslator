@echo off
cd /d "%~dp0"

python src/scripts/build_lunatranslator.py cpp x86 winxp || exit /b 1
python src/scripts/build_lunatranslator.py hook x86 winxp || exit /b 1
python src/scripts/build_lunatranslator.py pyrt x86 3.7.9 winxp || exit /b 1
python src/scripts/build_lunatranslator.py merge x86 winxp || exit /b 1
