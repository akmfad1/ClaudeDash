@echo off
rem release.bat 1.2.3 : build dist\AICodeDash.zip, push master and publish it as GitHub release v1.2.3.
rem Needs the build.bat tools and a logged-in GitHub CLI (gh). Every check runs before anything is built or pushed.
setlocal
cd /d "%~dp0"
echo %~1| findstr /r "^[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*$" >nul || (echo Usage: release.bat 1.2.3& exit /b 1)
set "branch="
for /f %%b in ('git rev-parse --abbrev-ref HEAD') do set "branch=%%b"
if not "%branch%"=="master" (echo Not on master.& exit /b 1)
findstr /c:"VERSION = \"%~1\"" server.py >nul || (echo Set VERSION in server.py to %~1 and commit it first.& exit /b 1)
git diff --quiet HEAD || (echo Uncommitted changes: commit them first.& exit /b 1)
git fetch -q --tags origin || exit /b 1
git merge-base --is-ancestor origin/master HEAD || (echo master is behind origin: pull first.& exit /b 1)
git rev-parse -q --verify refs/tags/v%~1 >nul && (echo v%~1 already exists.& exit /b 1)
call gh auth status >nul 2>&1 || (echo GitHub CLI is not logged in: gh auth login& exit /b 1)

call "%~dp0build.bat" || exit /b 1

rem release notes: commit subjects since the previous tag
set "range=HEAD"
for /f %%t in ('git describe --tags --abbrev^=0 2^>nul') do set "range=%%t..HEAD"
git log --format="- %%s" %range% > build\notes.txt || exit /b 1
git push -q origin master || exit /b 1
call gh release create v%~1 dist\AICodeDash.zip --target master --title "AI Code Dash %~1" --notes-file build\notes.txt || exit /b 1
