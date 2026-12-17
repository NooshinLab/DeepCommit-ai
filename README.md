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

## License
[MIT](LICENSE) © NooshinLab

## Code signing policy
Free code signing provided by [SignPath.io](https://signpath.io/), certificate by [SignPath Foundation](https://signpath.org/).

- **Scope:** only the Windows installer `DeepCommit-Setup-<version>.exe`, built from this public repository by GitHub Actions (`.github/workflows/build-windows.yml`) on GitHub-hosted runners. Locally built binaries are never submitted for signing.
- **Roles:**
  - Authors and committers: [@NooshinLab](https://github.com/NooshinLab)
  - Reviewers: [@NooshinLab](https://github.com/NooshinLab)
  - Release approvers: [@NooshinLab](https://github.com/NooshinLab)
- **Process:** a release is created by pushing a `v*` tag. Every signing request is approved manually by the release approver in SignPath. All accounts with repository or signing access use multi-factor authentication.
- **Privacy:** DeepCommit has no telemetry. It only contacts GitHub (to check for updates and to push commits) and the AI provider you configure yourself.
- **Reporting a problem:** if you suspect a compromised or malicious build, open an issue on this repository. Affected releases will be withdrawn and the signing certificate revocation requested if needed.
