# DeepCommit

A Windows desktop agent that turns your project folder into clean Git commits. Drop a folder, a zip or a few
files; DeepCommit finds what changed, writes a professional commit message with a local AI model (Ollama) or an
online model, and pushes it to GitHub.

## Features
- Drag & drop folder / zip / files, or auto-watch an inbox folder
- Commit messages written by AI (Conventional Commits), always in English
- Multiple GitHub accounts, per-account scheduled auto-commits
- Clone any repo of the active account from a searchable list
- One-click AI-generated `README.md` (English or Persian)
- Windows notifications, update notice, Persian / English interface

## Install
Download `DeepCommit-Setup-<version>.exe` from the [latest release](../../releases/latest) and run it.

## Build from source
`python app.py` (Python 3.10+, standard library only). The installer is built by `.github/workflows/build-windows.yml`
(PyInstaller + Inno Setup).
