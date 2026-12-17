#!/usr/bin/env python3
"""
DeepCommit — AI commit agent with a graphical (browser) interface.
Pure Python standard library; no pip install needed.

Run:  pythonw app.py   (or double-click DeepCommit.bat)
"""

import base64
import fnmatch
import filecmp
import json
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_NAME = "DeepCommit"
VERSION = "2.4"
FROZEN = getattr(sys, "frozen", False)  # True inside the PyInstaller-built DeepCommit.exe
HERE = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))  # bundled, read-only files
# Writable data (config, log, browser profile): %APPDATA%\DeepCommit when installed, next to app.py otherwise.
DATA_DIR = os.environ.get("DEEPCOMMIT_DATA") or (
    os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "DeepCommit") if FROZEN else HERE)
os.makedirs(DATA_DIR, exist_ok=True)
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
UI_PATH = os.path.join(HERE, "ui.html")
UPLOAD_DIR = os.path.join(tempfile.gettempdir(), "deepcommit_uploads")
PORT = int(os.environ.get("DEEPCOMMIT_PORT", "8765"))
TOKEN = secrets.token_hex(16)
IS_WIN = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WIN else 0
MAX_DIFF_CHARS = 60_000
HOME = os.path.expanduser("~")

DEFAULT_CONFIG = {
    "repo": "",
    "inbox": os.path.join(HOME, "Desktop", "commit-inbox").replace("\\", "/"),
    "repos_folder": os.path.join(HOME, "DeepCommit-repos").replace("\\", "/"),
    "watch_inbox": True,
    "folder_mode": "mirror",
    "max_delete_ratio": 0.5,
    "ignore": [".git", "node_modules", "__pycache__", ".venv", "venv", ".idea",
               ".vs", ".DS_Store", "Thumbs.db", "*.pyc", ".env", ".env.*",
               ".pytest_cache", "*.egg-info"],
    "never_delete": [".github", ".gitignore", ".gitattributes", "LICENSE", "README.md"],
    "new_files_folder": "",
    "keep_processed": True,
    "push": True,
    "ask_before_commit": False,
    "lang": "en",                  # language of COMMIT MESSAGES (always English)
    "ui_lang": "fa",               # language of this app: "fa" | "en"
    "ai_provider": "openai",
    "ai_base_url": "http://localhost:11434/v1",
    "ai_api_key": "",
    "ai_profile": "auto",          # auto = pick model/context from this PC's RAM
    "ai_model": "qwen2.5-coder:1.5b",
    "ai_context": 4096,
    "max_diff_chars": 6000,
    "github_ok": False,
    "accounts": [],
    "active_account": "",
    "schedules": [],
    "notify": True,                 # Windows notifications for finished/failed jobs
    "notify_only_background": False,  # True = skip them while the DeepCommit window is open and visible
}

SYSTEM_PROMPT = """You are a senior software engineer who writes excellent git commit messages.
You will receive the staged changes of a repository: a list of changed files with their status
(A=added, M=modified, D=deleted, R=renamed) and the diff. Write ONE commit message following
Conventional Commits.

Rules:
- title: "<type>(<optional scope>): <summary>", imperative mood, max 72 chars, no trailing period.
  type is one of: feat, fix, refactor, perf, docs, style, test, build, ci, chore.
  If the changes are mixed, pick the type of the most important change.
- body: one short intro sentence summarising the update, then bullet points ("- ").
  Group bullets by file; if many files changed, group by folder/feature instead.
  For every meaningful addition, modification or deletion explain WHAT changed and WHY
  (intent, bug fixed, behavior impact). Explicitly mention removed files/code and why they
  were likely removed. Don't just restate code. Don't invent facts the diff doesn't support;
  if the reason is unclear, describe the effect instead.
- Add a "BREAKING CHANGE:" line if behavior breaks compatibility.
- Wrap body lines at ~72 chars.
- Write the title AND body ONLY in {lang}. Never use Persian/Arabic script, even if the code or
  comments contain it; describe such changes in English.
  Keep code identifiers and file paths unchanged.

Respond with ONLY a JSON object: {{"title": "...", "body": "..."}}"""


# Short prompt for tiny models (<= 2B): fewer rules + one example works far better.
SMALL_PROMPT = r"""You write git commit messages in Conventional Commits format.
Input: changed files (A=added, M=modified, D=deleted, R=renamed) and a diff.
Reply with ONLY one JSON object: {"title": "...", "body": "..."}

- title: type(scope): summary. Imperative, max 72 chars, no trailing period.
  type is one of: feat, fix, refactor, perf, docs, style, test, build, ci, chore.
- body: one sentence about the intent, a blank line, then 2-6 bullets starting with "- ".
  Each bullet says WHAT changed and WHY, and names the file or module.
  Mention deleted files. Never invent details that are not in the diff.
- Write the title AND body ONLY in {lang}. Never use Persian/Arabic script, even if the code or
  comments contain it; describe such changes in English.
- Use clear, specific, professional wording. No filler like "update code" or "various changes".

Example:
{"title": "fix(auth): handle expired tokens on refresh", "body": "Stop silent logouts when the refresh token expires.\n\n- auth/session.py: retry once with a new token instead of raising\n- auth/errors.py: add TokenExpiredError so logs are clearer"}"""


# ====================================================================== state
class State:
    def __init__(self):
        self.lock = threading.RLock()
        self.logs = []
        self.next_id = 1
        self.status = "idle"          # idle | working | review
        self.current = ""
        self.progress = None          # {"label", "pct", "text"}
        self.history = []
        self.review = None
        self.review_event = None
        self.review_result = None
        self.push_ok = None           # None = not tested
        self.push_msg = ""
        self.inbox_busy = set()
        self.tasks = {}               # background setup tasks: name -> text


S = State()
CFG = {}
JOBS = queue.Queue()


def log(text, level="info"):
    with S.lock:
        S.logs.append({"id": S.next_id, "t": time.strftime("%H:%M:%S"), "level": level,
                       "text": str(text)})
        S.next_id += 1
        S.logs = S.logs[-600:]
    try:
        with open(os.path.join(DATA_DIR, "deepcommit.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + f" [{level}] {text}\n")
        if sys.stdout:
            print(f"[{level}] {text}", flush=True)
    except Exception:
        pass


def set_progress(label=None, pct=None, text=""):
    with S.lock:
        S.progress = None if label is None else {"label": label, "pct": pct, "text": text}


# ====================================================================== UI language (fa -> en)
_I18N = {}


def i18n_map():
    """Persian fragment -> English; the page applies it in the browser, notify() applies it here."""
    if not _I18N:
        try:
            with open(os.path.join(HERE, "i18n_en.json"), encoding="utf-8") as f:
                _I18N.update(json.load(f))
        except (OSError, ValueError):
            _I18N["_"] = ""
    return _I18N


def tr(text):
    if CFG.get("ui_lang") != "en" or not re.search(r"[\u0600-\u06FF]", text or ""):
        return text
    m = i18n_map()
    keys = sorted((k for k in m if len(k) > 1), key=len, reverse=True)
    for k in keys:
        if k in text:
            pat = ("(?<![\u0600-\u06FF])" if re.match(r"[\u0600-\u06FF]", k[0]) else "") + re.escape(k) + \
                  ("(?![\u0600-\u06FF])" if re.match(r"[\u0600-\u06FF]", k[-1]) else "")
            text = re.sub(pat, lambda _m, v=m[k]: v, text)
    return text.translate({ord(a): str(i) for i, a in enumerate("۰۱۲۳۴۵۶۷۸۹")}).replace("،", ",").replace("؟", "?")


# ====================================================================== notifications
LAST_UI_POLL = [0.0]     # the open page polls /api/state every second (browsers slow this down when hidden)
OUTCOME = {"text": ""}   # one-line result of the running job, shown in the "done" notification
_NOTIFIED = {}
AUMID = "DeepCommit.App" if FROZEN else r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
TOAST_PS = r"""
$t = $env:DC_TITLE; $m = $env:DC_MSG; $id = $env:DC_AUMID
try {
  [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
  [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
  $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
  $xml.LoadXml("<toast><visual><binding template='ToastGeneric'><text>" + [System.Security.SecurityElement]::Escape($t) + "</text><text>" + [System.Security.SecurityElement]::Escape($m) + "</text></binding></visual></toast>")
  [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show([Windows.UI.Notifications.ToastNotification]::new($xml))
} catch {
  Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing
  $n = New-Object System.Windows.Forms.NotifyIcon
  $n.Icon = [System.Drawing.SystemIcons]::Information; $n.Visible = $true
  $n.ShowBalloonTip(6000, $t, $m, [System.Windows.Forms.ToolTipIcon]::Info)
  Start-Sleep -Seconds 7; $n.Dispose()
}
"""


def notify(title, text, key=None):
    """Windows toast notification (never raises, never blocks). Honors the 'notify' settings."""
    try:
        if not IS_WIN or not CFG.get("notify", True):
            return
        if CFG.get("notify_only_background") and time.time() - LAST_UI_POLL[0] < 5:
            return                                   # window is open and visible: the page already shows it
        now, k = time.time(), key or (title, text)
        if now - _NOTIFIED.get(k, 0) < 10:
            return
        _NOTIFIED[k] = now
        ps = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        enc = base64.b64encode(TOAST_PS.encode("utf-16-le")).decode()
        env = dict(os.environ, DC_TITLE=tr(str(title)), DC_MSG=tr(str(text))[:240], DC_AUMID=AUMID)
        subprocess.Popen([ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                          "-EncodedCommand", enc], env=env, creationflags=NO_WINDOW,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


# ====================================================================== config
def load_config():
    global CFG
    data = {}
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                data = json.load(f)
        except json.JSONDecodeError:
            os.replace(CONFIG_PATH, CONFIG_PATH + ".broken")
            log("config.json خراب بود؛ یک نسخه سالم ساختم (قبلی: config.json.broken)", "warn")
    CFG = {**DEFAULT_CONFIG, **data}
    CFG["lang"] = "en"
    if CFG["repo"] and "path/to" in CFG["repo"]:
        CFG["repo"] = ""
    migrate_accounts()
    apply_profile()
    save_config()


def save_config():
    a = get_account()
    if a:
        a["repo"], a["github_ok"] = CFG.get("repo", ""), bool(CFG.get("github_ok"))
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(CFG, f, indent=2, ensure_ascii=False)


# ====================================================================== accounts
def get_account(aid=None):
    aid = aid or CFG.get("active_account")
    return next((a for a in CFG.get("accounts", []) if a["id"] == aid), None)


def strip_user(url):
    return re.sub(r"^(https://)[^/@]+@", r"\1", url or "")


def with_user(url, user):
    url = strip_user(url)
    return url.replace("https://", f"https://{urllib.parse.quote(user)}@", 1) \
        if user and url.startswith("https://") else url


def apply_account(aid):
    a = get_account(aid)
    if not a:
        return False
    CFG["active_account"], CFG["repo"] = a["id"], a.get("repo", "")
    CFG["github_ok"] = bool(a.get("github_ok"))
    S.push_ok, S.push_msg = None, ""
    return True


def migrate_accounts():
    if not CFG.get("accounts"):
        g, name, email = git_exe(), "", ""
        if g:
            name = run([g, "config", "--global", "user.name"]).stdout.strip()
            email = run([g, "config", "--global", "user.email"]).stdout.strip()
        CFG["accounts"] = [{"id": secrets.token_hex(4), "label": name or "اکانت اصلی",
                            "github_user": "", "git_name": name, "git_email": email,
                            "repo": CFG.get("repo", ""), "github_ok": bool(CFG.get("github_ok"))}]
        CFG["active_account"] = CFG["accounts"][0]["id"]
    if not apply_account(CFG.get("active_account")):
        apply_account(CFG["accounts"][0]["id"])


def repo_path():
    return os.path.abspath(os.path.expanduser(CFG["repo"])) if CFG.get("repo") else ""


def inbox_path():
    return os.path.abspath(os.path.expanduser(CFG["inbox"]))


# ====================================================================== tools lookup
def find_exe(name, candidates):
    found = shutil.which(name)
    if found:
        return found
    for c in candidates:
        c = os.path.expandvars(c)
        if os.path.isfile(c):
            return c
    return None


def git_exe():
    return find_exe("git", [r"%ProgramFiles%\Git\cmd\git.exe",
                            r"%ProgramFiles(x86)%\Git\cmd\git.exe",
                            r"%LOCALAPPDATA%\Programs\Git\cmd\git.exe"])


def ollama_exe():
    return find_exe("ollama", [r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe",
                               r"%ProgramFiles%\Ollama\ollama.exe"])


def run(cmd, cwd=None, input_text=None, timeout=None):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(cmd, cwd=cwd, input=input_text, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          creationflags=NO_WINDOW, env=env)


def git(args, cwd, input_text=None, check=True, timeout=None):
    exe = git_exe()
    if not exe:
        raise RuntimeError("Git نصب نیست. از تب «راه‌اندازی» نصبش کن.")
    a, ident = get_account(), []
    if a:
        for key, val in (("user.name", a.get("git_name")), ("user.email", a.get("git_email")),
                         ("credential.username", a.get("github_user"))):
            if val:
                ident += ["-c", f"{key}={val}"]
    res = run([exe, "-c", "core.quotepath=off", *ident, *args], cwd=cwd, input_text=input_text,
              timeout=timeout)
    if check and res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}\n{res.stderr.strip()}")
    return res


def tracked_files(root):
    return [p for p in git(["ls-files", "-z"], root).stdout.split("\0") if p]


def web_url(remote):
    m = re.match(r"(?:https://(?:[^/@]+@)?|git@)([^/:]+)[/:](.+?)(?:\.git)?/?$", remote or "")
    return f"https://{m.group(1)}/{m.group(2)}" if m else ""


# ====================================================================== file sync
def is_ignored(rel, patterns):
    return any(fnmatch.fnmatch(part, pat) for part in rel.split("/") for pat in patterns)


def walk_files(root, patterns):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not any(fnmatch.fnmatch(d, p) for p in patterns)]
        for fn in filenames:
            rel = os.path.relpath(os.path.join(dirpath, fn), root).replace("\\", "/")
            if not is_ignored(rel, patterns):
                yield rel


def same_file(a, b):
    try:
        return os.path.getsize(a) == os.path.getsize(b) and filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def find_project_root(folder, repo):
    top_level = {p.split("/")[0] for p in tracked_files(repo)}
    while True:
        entries = [e for e in os.listdir(folder) if not e.startswith(".") or e == ".github"]
        if len(entries) == 1 and os.path.isdir(os.path.join(folder, entries[0])) \
                and entries[0] not in top_level:
            folder = os.path.join(folder, entries[0])
        else:
            return folder


def remove_empty_dirs(path, stop):
    path = os.path.dirname(path)
    while os.path.abspath(path) != os.path.abspath(stop):
        try:
            os.rmdir(path)
        except OSError:
            return
        path = os.path.dirname(path)


def apply_folder(src, merge=False):
    root = repo_path()
    src = find_project_root(src, root)
    patterns = CFG["ignore"]
    new_files = set(walk_files(src, patterns))
    if not new_files:
        raise RuntimeError("پوشه خالی است.")
    tracked = [p for p in tracked_files(root) if not is_ignored(p, patterns)]
    to_delete = []
    if not merge and CFG["folder_mode"] == "mirror":
        to_delete = [p for p in tracked if p not in new_files and not any(
            p == k or p.startswith(k.rstrip("/") + "/") for k in CFG["never_delete"])]
        ratio = len(to_delete) / max(1, len(tracked))
        if len(tracked) >= 10 and ratio > float(CFG["max_delete_ratio"]):
            raise RuntimeError(
                f"این پوشه {len(to_delete)} فایل از {len(tracked)} فایل ریپو را حذف می‌کند "
                f"({ratio:.0%}). احتمالاً پوشه اشتباه یا ناقص است؛ برای امنیت کاری نکردم. "
                "اگر فقط چند فایل داری، گزینه «بدون حذف» را بزن.")
    copied = 0
    for rel in new_files:
        s, d = os.path.join(src, rel), os.path.join(root, rel)
        if not os.path.exists(d) or not same_file(s, d):
            os.makedirs(os.path.dirname(d), exist_ok=True)
            shutil.copy2(s, d)
            copied += 1
    for rel in to_delete:
        d = os.path.join(root, rel)
        if os.path.exists(d):
            os.remove(d)
            remove_empty_dirs(d, root)
    log(f"🔍 {copied} فایل جدید/تغییرکرده، {len(to_delete)} فایل حذف‌شده")
    git(["add", "-A"], root)


def apply_zip(path, merge=False):
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(path) as z:
            z.extractall(tmp)
        apply_folder(tmp, merge)


def apply_single_file(src):
    root = repo_path()
    name = os.path.basename(src)
    matches = [p for p in tracked_files(root) if os.path.basename(p) == name]
    if len(matches) > 1:
        raise RuntimeError(f"چند فایل با اسم «{name}» در ریپو هست ({', '.join(matches)}). "
                           "بهتر است کل پوشه پروژه را بدهی.")
    rel = matches[0] if matches else \
        os.path.join(CFG["new_files_folder"], name).replace("\\", "/").lstrip("/")
    dest = os.path.join(root, rel)
    os.makedirs(os.path.dirname(dest) or root, exist_ok=True)
    shutil.copy2(src, dest)
    git(["add", "--", rel], root)


def apply_inputs(paths, merge=False):
    for p in paths:
        p = os.path.abspath(p)
        if os.path.isdir(p):
            log(f"📁 پوشه: {os.path.basename(p)}")
            apply_folder(p, merge)
        elif p.lower().endswith(".zip"):
            log(f"🗜 zip: {os.path.basename(p)}")
            apply_zip(p, merge)
        elif os.path.isfile(p):
            log(f"📄 فایل: {os.path.basename(p)}")
            apply_single_file(p)
        else:
            raise RuntimeError(f"پیدا نشد: {p}")


# ====================================================================== hardware profile
# (min total RAM in GB, model, context tokens, max diff chars)
AI_TIERS = [
    (0.0, "qwen2.5-coder:0.5b", 2048, 3000),
    (3.0, "qwen2.5-coder:1.5b", 4096, 6000),
    (7.0, "qwen2.5-coder:3b", 8192, 16000),
    (12.0, "qwen2.5-coder:7b", 16384, 32000),
]


def detect_hardware():
    info = {"ram_gb": 0.0, "free_gb": 0.0, "cpus": os.cpu_count() or 2, "avx": None}
    try:
        if IS_WIN:
            import ctypes

            class MEMSTATUS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong),
                            ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = MEMSTATUS()
            m.dwLength = ctypes.sizeof(MEMSTATUS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            info["ram_gb"] = m.ullTotalPhys / 2 ** 30
            info["free_gb"] = m.ullAvailPhys / 2 ** 30
            info["avx"] = bool(ctypes.windll.kernel32.IsProcessorFeaturePresent(39))
        else:
            mem = {}
            with open("/proc/meminfo") as f:
                for line in f:
                    k, _, v = line.partition(":")
                    mem[k] = int(v.split()[0]) / 2 ** 20  # kB -> GB
            info["ram_gb"] = mem.get("MemTotal", 0.0)
            info["free_gb"] = mem.get("MemAvailable", 0.0)
    except Exception:
        pass
    return info


def pick_tier(ram_gb):
    tier = AI_TIERS[0]
    for t in AI_TIERS:
        if ram_gb >= t[0]:
            tier = t
    return tier


def apply_profile():
    """auto profile: choose the model that fits this PC from the start (no trial and error)."""
    if CFG.get("ai_profile", "auto") != "auto" or CFG["ai_provider"] == "anthropic" \
            or not is_ollama():
        return None
    hw = detect_hardware()
    if hw["ram_gb"] <= 0:          # detection failed: assume a weak PC, never the big model
        hw["ram_gb"] = 4.0
    _, model, ctx, diff = pick_tier(hw["ram_gb"])
    CFG.update(ai_model=model, ai_context=ctx, max_diff_chars=diff)
    return hw


def model_size_b(name=None):
    m = re.search(r"(?<![\d.])(\d+(?:\.\d+)?)b\b", (name or CFG["ai_model"]).lower())
    return float(m.group(1)) if m else 7.0


# ====================================================================== AI
class AIDown(RuntimeError):
    """Service unreachable: retrying the same request cannot help."""


class AITimeout(RuntimeError):
    """Model too slow for this PC: retrying would only double the wait."""


def http_json(url, payload=None, headers=None, timeout=600):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def http_post(url, headers, payload, timeout=None):
    timeout = timeout or (600 if model_size_b() <= 2 else 360)
    try:
        return http_json(url, payload, headers, timeout=timeout)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"AI API error {e.code}: {e.read().decode()[:300]}")
    except urllib.error.URLError as e:
        if isinstance(e.reason, (TimeoutError, socket.timeout)):
            raise AITimeout(f"مدل برای این سیستم زیادی کند بود ({e.reason}).")
        raise AIDown(f"به سرویس هوش مصنوعی وصل نشد ({e.reason}).")
    except (TimeoutError, socket.timeout) as e:
        raise AITimeout(f"مدل برای این سیستم زیادی کند بود ({e or 'timed out'}).")
    except OSError as e:  # connection reset etc.
        raise AIDown(f"سرویس هوش مصنوعی جواب نداد ({e}).")


def is_ollama():
    return CFG["ai_provider"] == "ollama" or ":11434" in CFG["ai_base_url"]


def ollama_host():
    return re.sub(r"/v1/?$", "", CFG["ai_base_url"].rstrip("/"))


def ask_ai(system, user, ctx=None, json_mode=True, max_out=None):
    key = CFG["ai_api_key"]
    if CFG["ai_provider"] == "anthropic":
        data = http_post(
            (("" if ":11434" in CFG["ai_base_url"] else CFG["ai_base_url"] or "https://api.anthropic.com").rstrip("/") \
            or "https://api.anthropic.com") + "/v1/messages",
            {"x-api-key": key, "anthropic-version": "2023-06-01"},
            {"model": CFG["ai_model"], "max_tokens": max_out or 2000, "system": system,
             "messages": [{"role": "user", "content": user}]})
        return "".join(b.get("text", "") for b in data.get("content", []))
    if is_ollama():
        size = model_size_b()
        data = http_post(ollama_host() + "/api/chat", {}, {
            "model": CFG["ai_model"], "stream": False, **({"format": "json"} if json_mode else {}),
            # weak PC: free the RAM soon after use, cap the answer length, use every core
            "keep_alive": "2m" if size <= 2 else ("10m" if size <= 4 else "30m"),
            "options": {"num_ctx": int(ctx or CFG["ai_context"]), "temperature": 0.2,
                        "num_predict": max_out or (512 if size <= 2 else (700 if size <= 4 else 1000)),
                        "num_thread": max(1, os.cpu_count() or 2)},
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}]})
        return data["message"]["content"]
    data = http_post(
        CFG["ai_base_url"].rstrip("/") + "/chat/completions",
        {"Authorization": f"Bearer {key}"} if key else {},
        {"model": CFG["ai_model"], "temperature": 0.2, **({"max_tokens": max_out} if max_out else {}),
         "messages": [{"role": "system", "content": system},
                      {"role": "user", "content": user}]})
    return data["choices"][0]["message"]["content"]


def diff_budget():
    if CFG.get("max_diff_chars"):
        return int(CFG["max_diff_chars"])
    return min(MAX_DIFF_CHARS, int(CFG["ai_context"]) * 2) if is_ollama() else MAX_DIFF_CHARS


TITLE_RE = re.compile(r"^(feat|fix|refactor|perf|docs|style|test|build|ci|chore|revert)"
                      r"(\([^)\n]{1,40}\))?!?: \S.{2,}$")
NON_LATIN_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")
REFUSAL_RE = re.compile(r"(i'?m sorry|i can(no|')t|as an ai|unable to assist)", re.I)


def parse_message(raw):
    text = re.sub(r"^```[a-zA-Z]*\s*|```\s*$", "", raw.strip()).strip()
    s, e = text.find("{"), text.rfind("}")
    if s == -1 or e == -1:
        return None
    try:
        obj = json.loads(text[s:e + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict) or not obj.get("title"):
        return None
    title = str(obj["title"]).strip().splitlines()[0]
    body = obj.get("body", "")
    if isinstance(body, list):
        body = "\n".join(str(b) if str(b).startswith("-") else f"- {b}" for b in body)
    body = str(body).strip()
    if NON_LATIN_RE.search(title + body):   # Persian/Arabic script -> force a retry in English
        return None
    if len(title) > 100:
        title = title[:97].rstrip() + "..."
    if not TITLE_RE.match(title) or REFUSAL_RE.search(title + " " + body[:200]):
        return None
    return title, body


def fallback_message(root, rng):
    lines = git(["diff", *rng, "-M", "--name-status"], root).stdout.strip().splitlines()
    names = {"A": "add", "M": "update", "D": "remove", "R": "rename"}
    counts, body = {}, []
    for ln in lines:
        parts = ln.split("\t")
        k = names.get(parts[0][:1], "update")
        counts[k] = counts.get(k, 0) + 1
        body.append(f"- {k}: " + " -> ".join(parts[1:]))
    summary = ", ".join(f"{k} {v}" for k, v in counts.items())
    title = f"chore: update {len(lines)} file{'s' if len(lines) != 1 else ''} ({summary})"
    if len(body) > 60:
        body = body[:60] + [f"- ... and {len(body) - 60} more files"]
    return title[:100], "\n".join(body)


def build_ai_input(root, rng, max_chars):
    small = model_size_b() <= 2
    status = git(["diff", *rng, "-M", "--name-status"], root).stdout.strip()
    stat = git(["diff", *rng, "-M", "--stat=100"], root).stdout.strip()
    if small:                       # fewer tokens = much faster on a weak CPU
        status = "\n".join(status.splitlines()[:40])
        stat = "\n".join(stat.splitlines()[:20])
    full = git(["diff", *rng, "-M", f"--unified={1 if small else 2}"], root).stdout
    parts = []
    if full.startswith("diff --git"):
        split = full.split("\ndiff --git")
        parts = [split[0]] + ["diff --git" + p for p in split[1:]]
    budget = max(800, max_chars // max(1, len(parts)))
    chunks, total = [], 0
    for p in parts:
        if "\ndeleted file mode" in p[:300]:
            p = p[:min(budget, 600)] + "\n[... file deleted ...]"
        elif len(p) > budget:
            p = p[:budget] + "\n[... truncated ...]"
        if total + len(p) > max_chars:
            chunks.append("[... more files omitted; see the status list above ...]")
            break
        chunks.append(p)
        total += len(p)
    return status, stat, "\n".join(chunks)


def wrap_body(body):
    """Wrap to ~72 columns with hanging indent for bullets, single blank lines."""
    out = []
    for line in body.replace("\r", "").splitlines():
        line = line.rstrip()
        if not line.strip():
            if out and out[-1] != "":
                out.append("")
            continue
        bullet = line.lstrip().startswith(("- ", "* "))
        text = line.strip()
        if text.startswith("* "):
            text = "- " + text[2:]
        out.extend(textwrap.wrap(text, 72, subsequent_indent="  " if bullet else "",
                                 break_long_words=False, break_on_hyphens=False) or [""])
    return "\n".join(out).strip()


def polish_message(title, body, root, rng):
    """Make small-model output reliably professional: short title, wrapped body,
    and every deleted/renamed file explicitly mentioned."""
    if len(title) > 72:
        cut = title[:72].rsplit(" ", 1)[0]
        title = re.sub(r"\s+(and|with|to|for|the|of|in|on|a|an)$", "", cut).rstrip(" ,;:-")
    title = title.rstrip(".")
    lines = git(["diff", *rng, "-M", "--name-status"], root, check=False).stdout.strip().splitlines()
    extra = []
    for ln in lines:
        parts = ln.split("\t")
        if parts[0][:1] in ("D", "R") and len(parts) > 1:
            names = [os.path.basename(x) for x in parts[1:]]
            if not any(n in body for n in names):
                extra.append(("- removed: " + parts[1]) if parts[0][:1] == "D"
                             else f"- renamed: {parts[1]} -> {parts[-1]}")
    if extra:
        body = (body + "\n" + "\n".join(extra[:8])).strip()
    if body and "- " not in body:            # small model gave prose only: add the file list
        files = [("- " + ln.replace("\t", ": ", 1).replace("\t", " -> ")) for ln in lines[:8]]
        body = body + "\n\n" + "\n".join(files)
    return title, wrap_body(body)


def generate_message(root, rng=("--cached",), log_ref="HEAD"):
    rng = list(rng)
    small = model_size_b() <= 2
    recent = git(["log", "-3" if small else "-5", "--pretty=%s", log_ref], root, check=False).stdout
    recent = "\n".join(l for l in recent.splitlines() if TITLE_RE.match(l))
    lang = "English"   # commit messages are always English
    system = (SMALL_PROMPT.replace("{lang}", lang) if small else SYSTEM_PROMPT.format(lang=lang))
    ctx = int(CFG["ai_context"])
    budget = diff_budget()

    def make_user():
        status, stat, diff = build_ai_input(root, rng, budget)
        return (f"Recent commits (style reference):\n{recent or '(none)'}\n\n"
                f"Changed files:\n{status}\n\nDiff stat:\n{stat}\n\nDiff:\n{diff}\n\n"
                'Now respond with ONLY the JSON object {"title": "...", "body": "..."}.')

    user = make_user()
    # At most 2 tries, and only when a retry can actually change the outcome.
    for attempt in (1, 2):
        set_progress("هوش مصنوعی در حال نوشتن پیام کامیت", None,
                     f"مدل {CFG['ai_model']} — تلاش {attempt} از ۲")
        try:
            raw = ask_ai(system, user, ctx)
        except (AIDown, AITimeout) as e:
            log(f"{e} پیام ساده می‌سازم تا کامیت معطل نماند.", "warn")
            break
        except RuntimeError as e:        # e.g. HTTP 500 (out of memory): ONE smaller retry
            log(f"خطای هوش مصنوعی (تلاش {attempt}/2): {e}", "warn")
            if attempt == 1 and ctx > 2048:
                ctx, budget = 2048, min(budget, 3000)
                user = make_user()
                log("یک بار با حافظه‌ی کمینه (2048) دوباره می‌سازم.", "warn")
                continue
            break
        msg = parse_message(raw)
        if msg:
            return polish_message(msg[0], msg[1], root, rng)
        log(f"جواب هوش مصنوعی قابل قبول نبود (تلاش {attempt}/2).", "warn")
        user += ("\n\nYour previous answer was not valid. Reply with ONLY a JSON object with "
                 'keys "title" (Conventional Commits format) and "body", written entirely in '
                 'English. No other text.')
    log("پیام ساده بر اساس لیست فایل‌ها ساخته شد.", "warn")
    return fallback_message(root, rng)


# ====================================================================== commit flow
def sync_with_remote(root):
    if git(["remote"], root).stdout.strip() and \
            git(["rev-parse", "--verify", "HEAD"], root, check=False).returncode == 0:
        r = git(["pull", "--rebase", "--autostash"], root, check=False, timeout=180)
        if r.returncode != 0:
            log("pull نشد، ادامه می‌دهم: " + (r.stderr.strip().splitlines() or [""])[-1], "warn")


def ask_review(title, body):
    ev = threading.Event()
    with S.lock:
        S.review = {"title": title, "body": body}
        S.review_event, S.review_result, S.status = ev, None, "review"
    log("پیام کامیت آماده است؛ منتظر تأیید تو هستم.", "ai")
    notify("✋ منتظر تأیید شماست", title, key="review")
    ev.wait()
    with S.lock:
        res, S.review, S.status = S.review_result or {"decision": "cancel"}, None, "working"
    return res


def push(root, force=False):
    upstream = git(["rev-parse", "--abbrev-ref", "@{u}"], root, check=False).stdout.strip()
    args = ["push", "--force-with-lease"] if force else (
        ["push"] if upstream else ["push", "-u", "origin", "HEAD"])
    set_progress("در حال ارسال به GitHub", None)
    git(args, root, timeout=300)


def record_history(root):
    info = git(["log", "-1", "--pretty=%H%x1f%h%x1f%s%x1f%b"], root).stdout.split("\x1f")
    stat = git(["show", "--stat", "--format=", "HEAD"], root).stdout.strip().splitlines()
    remote = git(["remote", "get-url", "origin"], root, check=False).stdout.strip()
    url = web_url(remote)
    entry = {"hash": info[1], "title": info[2], "body": info[3].strip(),
             "time": time.strftime("%Y-%m-%d %H:%M"), "stat": stat[-1].strip() if stat else "",
             "url": f"{url}/commit/{info[0]}" if url else ""}
    with S.lock:
        S.history.insert(0, entry)
        S.history = S.history[:50]


def process(paths, merge=False, auto=False):
    root = repo_path()
    if not root or not os.path.isdir(os.path.join(root, ".git")):
        raise RuntimeError("ریپو هنوز تنظیم نشده. از تب «راه‌اندازی» لینک ریپو را بده.")
    set_progress("در حال گرفتن آخرین تغییرات از GitHub", None)
    sync_with_remote(root)
    set_progress("در حال مقایسه فایل‌ها", None)
    if paths:
        apply_inputs(paths, merge)
    else:                       # scheduled commit of the repo's own pending changes
        git(["add", "-A"], root)
    if not git(["diff", "--cached", "--name-only"], root).stdout.strip():
        log("هیچ تغییری نسبت به ریپو نبود؛ کامیتی لازم نیست.", "ok")
        OUTCOME["text"] = "تغییری نسبت به ریپو نبود؛ کامیتی لازم نشد."
        return
    stat = git(["diff", "--cached", "-M", "--shortstat"], root).stdout.strip()
    log(f"تغییرات: \u2066{stat}\u2069")

    while True:
        title, body = generate_message(root)
        if not CFG["ask_before_commit"] or auto:
            break
        res = ask_review(title, body)
        if res["decision"] == "commit":
            title, body = res.get("title", title).strip() or title, res.get("body", body).strip()
            break
        if res["decision"] == "cancel":
            git(["reset", "-q", *(["--hard"] if paths else [])], root)
            log("لغو شد؛ ریپو به حالت قبل برگشت.", "warn")
            OUTCOME["text"] = "لغو شد؛ ریپو به حالت قبل برگشت."
            return
        log("دوباره می‌نویسم…")

    git(["commit", "-F", "-"], root, input_text=f"{title}\n\n{body}\n" if body else f"{title}\n")
    last = git(["log", "-1", "--pretty=%h %s"], root).stdout.strip()
    log("کامیت شد: \u2066" + last + "\u2069", "ok")
    OUTCOME["text"] = "کامیت شد: " + last
    if CFG["push"]:
        push(root)
        log("روی GitHub ارسال شد ✔", "ok")
        OUTCOME["text"] += " — روی GitHub ارسال شد"
    record_history(root)


def reword_last():
    root = repo_path()
    parent = git(["rev-parse", "--verify", "HEAD~1"], root, check=False)
    has_parent = parent.returncode == 0
    base = parent.stdout.strip() if has_parent else \
        git(["hash-object", "-t", "tree", os.devnull], root).stdout.strip()
    log("بازنویسی پیام کامیت: \u2066" + git(["log", "-1", "--pretty=%h %s"], root).stdout.strip() + "\u2069")
    while True:
        title, body = generate_message(root, rng=(base, "HEAD"),
                                       log_ref="HEAD~1" if has_parent else "HEAD")
        if not CFG["ask_before_commit"]:
            break
        res = ask_review(title, body)
        if res["decision"] == "commit":
            title, body = res.get("title", title).strip() or title, res.get("body", body).strip()
            break
        if res["decision"] == "cancel":
            log("لغو شد.", "warn")
            return
    git(["commit", "--amend", "-F", "-"], root, input_text=f"{title}\n\n{body}\n")
    last = git(["log", "-1", "--pretty=%h %s"], root).stdout.strip()
    log("پیام عوض شد: \u2066" + last + "\u2069", "ok")
    OUTCOME["text"] = "پیام عوض شد: " + last
    if CFG["push"]:
        push(root, force=True)
        log("روی GitHub هم به‌روز شد ✔", "ok")
        OUTCOME["text"] += " — روی GitHub به‌روز شد"
    record_history(root)


# ====================================================================== README generator
README = {"id": 0, "text": "", "exists": False, "lang": "en"}   # latest draft; the page fetches it when id changes
README_PROMPT = """You are a technical writer who writes excellent README.md files for GitHub repositories.
Write ONLY the README, in Markdown, in {language}. Base everything strictly on the project facts you are given;
never invent features, commands, URLs, badges, screenshots or licenses that are not evident from them.
Structure: "# Title", a one-line description, "## Features" (bullets), "## Tech stack", "## Getting started"
(prerequisites, install, run: only commands that follow from the manifests/files shown), "## Project structure"
(a short tree in a code block), and "## License" only if a license file is listed. {depth}
Keep code, commands and file names in English. No text before or after the Markdown, and do not wrap the whole answer in a code fence."""
README_BIN_EXT = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".svg", ".webp", ".pdf", ".zip", ".gz", ".7z", ".exe", ".dll",
                  ".so", ".class", ".jar", ".woff", ".woff2", ".ttf", ".mp3", ".mp4", ".mov", ".bin", ".lock", ".map"}
README_SKIP = ("node_modules/", "dist/", "build/", "venv/", ".venv/", "__pycache__/", "vendor/", ".idea/", ".vscode/", "target/")


def _head(root, rel, n):
    try:
        with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as f:
            return f.read(n).strip()
    except OSError:
        return ""


def readme_context(root, budget):
    """Compact facts about the repo (tree, stack, manifests, entry points) that fit a small model's context."""
    small = model_size_b() <= 2
    tracked = git(["ls-files"], root, check=False).stdout.splitlines()
    if not tracked:
        for dp, dn, fn in os.walk(root):
            dn[:] = [d for d in dn if d not in (".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build")]
            tracked += [os.path.relpath(os.path.join(dp, f), root).replace(os.sep, "/") for f in fn]
            if len(tracked) > 2000:
                break
    files = [f for f in tracked if not f.startswith(README_SKIP)
             and os.path.splitext(f)[1].lower() not in README_BIN_EXT]
    ext = {}
    for f in files:
        e = os.path.splitext(f)[1].lower()
        if e:
            ext[e] = ext.get(e, 0) + 1
    langs = ", ".join(f"{e} x{n}" for e, n in sorted(ext.items(), key=lambda x: -x[1])[:6])
    tree = sorted(files, key=lambda f: (f.count("/"), f))[:50 if small else 110]
    remote = re.sub(r"//[^@/]+@", "//", git(["remote", "get-url", "origin"], root, check=False).stdout.strip())
    commits = git(["log", "-8", "--pretty=%s"], root, check=False).stdout.strip()
    name = os.path.basename(root.rstrip("/\\"))
    sections = [("Repository", f"name: {name}\nremote: {remote or '(none)'}\nmain file types: {langs or '(unknown)'}"),
                ("File tree (tracked files)", "\n".join(tree))]
    for rel, n in (("package.json", 1500), ("pyproject.toml", 1200), ("requirements.txt", 500), ("setup.py", 800),
                   ("go.mod", 400), ("Cargo.toml", 800), ("composer.json", 900), ("pom.xml", 900),
                   ("build.gradle", 700), ("build.gradle.kts", 700), ("pubspec.yaml", 700), ("Gemfile", 400),
                   ("Dockerfile", 500), ("docker-compose.yml", 600), ("Makefile", 500)):
        if rel in files:
            sections.append((rel, _head(root, rel, n)))
    entries = 0
    for rel in ("main.py", "app.py", "manage.py", "index.js", "server.js", "app.js", "main.go", "src/main.rs",
                "src/index.ts", "src/main.ts", "src/index.js", "main.ts", "index.php", "index.html"):
        if rel in files and entries < 2:
            sections.append((f"Entry file {rel} (start)", _head(root, rel, 1200)))
            entries += 1
    lic = next((f for f in files if f.lower() in ("license", "license.md", "license.txt", "copying")), None)
    if lic:
        sections.append(("License file", f"{lic}: " + (_head(root, lic, 120).splitlines() or [""])[0]))
    if commits:
        sections.append(("Recent commit subjects", commits))
    old = next((f for f in files if f.lower() == "readme.md"), None)
    if old:
        sections.append(("Existing README (may be outdated; reuse what is still true)", _head(root, old, 1500)))
    out, used = [], 0
    for title, body in sections:
        if not body:
            continue
        block = f"## {title}\n{body}"
        if used + len(block) > budget:
            block = block[:max(0, budget - used)]
        if block.strip():
            out.append(block)
            used += len(block) + 1
        if used >= budget:
            break
    return "\n\n".join(out), bool(old), name, tree


def clean_markdown(raw):
    t = (raw or "").strip()
    m = re.match(r"^```(?:markdown|md)?\s*\n(.*)\n```\s*$", t, re.S)
    if m:
        t = m.group(1).strip()
    if not t.startswith("#"):                       # drop chatter before the first heading
        i = t.find("\n#")
        if 0 <= i < 400:
            t = t[i + 1:]
    return t.strip() + "\n"


def generate_readme(root, lang):
    size = model_size_b()
    budget = 3500 if size <= 2 else (6500 if size <= 4 else 10000)
    facts, exists, name, tree = readme_context(root, budget)
    depth = "Keep it short (about 40 lines)." if size <= 2 else "Be concise and professional."
    system = README_PROMPT.format(language="Persian (Farsi)" if lang == "fa" else "English", depth=depth)
    user = "Project facts:\n\n" + facts + "\n\nWrite the README.md now."
    set_progress("هوش مصنوعی در حال نوشتن README", None, f"مدل {CFG['ai_model']}")
    try:
        text = clean_markdown(ask_ai(system, user, int(CFG["ai_context"]), json_mode=False,
                                     max_out=900 if size <= 2 else (1400 if size <= 4 else 2200)))
        if len(text) < 80:
            raise RuntimeError("answer too short")
    except (AIDown, AITimeout, RuntimeError, KeyError) as e:
        log(f"README با هوش مصنوعی نشد ({e}). یک README ساده از ساختار پروژه می‌سازم.", "warn")
        text = f"# {name}\n\n## Project structure\n\n```\n" + "\n".join(tree[:40]) + "\n```\n"
    return text, exists


def readme_gen_job(lang):
    root = repo_path()
    if not root or not os.path.isdir(os.path.join(root, ".git")):
        raise RuntimeError("ریپو هنوز تنظیم نشده. از تب «راه‌اندازی» لینک ریپو را بده.")
    text, exists = generate_readme(root, lang)
    with S.lock:
        README.update(id=README["id"] + 1, text=text, exists=exists, lang=lang)
    OUTCOME["text"] = "README آماده است؛ پیش‌نمایش را ببین و ذخیره کن."
    log("README ساخته شد؛ پیش‌نمایش را ببین و ذخیره کن.", "ok")


def readme_save_job(text, commit):
    root = repo_path()
    if not root or not os.path.isdir(os.path.join(root, ".git")):
        raise RuntimeError("ریپو هنوز تنظیم نشده. از تب «راه‌اندازی» لینک ریپو را بده.")
    if commit:
        sync_with_remote(root)                       # pull first so the new commit sits on top of the latest
    path = os.path.join(root, "README.md")
    existed = os.path.isfile(path)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text.rstrip() + "\n")
    log("README.md در پوشه ریپو ذخیره شد ✔", "ok")
    if not commit:
        OUTCOME["text"] = "README.md در پوشه ریپو ذخیره شد."
        return
    git(["add", "README.md"], root)
    if git(["diff", "--cached", "--quiet"], root, check=False).returncode == 0:
        log("README نسبت به قبلی تغییری نکرده؛ کامیتی لازم نیست.", "ok")
        OUTCOME["text"] = "README تغییری نکرده بود."
        return
    title = "docs: update README" if existed else "docs: add README"
    git(["commit", "-F", "-"], root, input_text=f"{title}\n\n- Generated with DeepCommit\n")
    last = git(["log", "-1", "--pretty=%h %s"], root).stdout.strip()
    log("کامیت شد: \u2066" + last + "\u2069", "ok")
    OUTCOME["text"] = "کامیت شد: " + last
    if CFG["push"]:
        push(root)
        log("روی GitHub ارسال شد ✔", "ok")
        OUTCOME["text"] += " — روی GitHub ارسال شد"
    record_history(root)


# ====================================================================== job worker
def finish_inbox(path, bucket):
    try:
        if bucket == "_done" and not CFG["keep_processed"]:
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
            return
        dest = os.path.join(inbox_path(), bucket,
                            time.strftime("%Y%m%d-%H%M%S_") + os.path.basename(path))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(path, dest)
    except OSError as e:
        log(f"جابه‌جا کردن {os.path.basename(path)} نشد: {e}", "warn")


def worker():
    while True:
        job = JOBS.get()
        prev = CFG.get("active_account")
        aid = job.get("account") or prev
        switched = aid != prev and apply_account(aid)
        with S.lock:
            S.status, S.current = "working", job.get("label", "")
        OUTCOME["text"] = ""
        ok = False
        try:
            if job["type"] == "reword":
                reword_last()
            elif job["type"] == "func":
                job["func"]()
            else:
                process(job["paths"], job.get("merge", False), job.get("auto", False))
            ok = True
            notify("✅ کار تمام شد", OUTCOME["text"] or job.get("label", "") or "انجام شد", key="job-done")
        except Exception as e:
            log(f"خطا: {e}", "error")
            traceback.print_exc()
            notify("❌ خطا در کار", f"{job.get('label', '')}: {e}".strip(": "), key="job-fail")
            root = repo_path()
            if job["type"] == "paths" and root and os.path.isdir(os.path.join(root, ".git")):
                if job["paths"]:
                    git(["reset", "-q", "--hard"], root, check=False)
                    git(["clean", "-fdq"], root, check=False)
                else:                       # never discard the user's own pending work
                    git(["reset", "-q"], root, check=False)
        finally:
            for p in job.get("inbox", []):
                finish_inbox(p, "_done" if ok else "_failed")
                with S.lock:
                    S.inbox_busy.discard(p)
            if job.get("cleanup"):
                shutil.rmtree(job["cleanup"], ignore_errors=True)
            set_progress(None)
            if switched:
                apply_account(prev)
            with S.lock:
                S.status, S.current = "idle", ""
            JOBS.task_done()


def enqueue(job):
    job.setdefault("account", CFG.get("active_account"))
    JOBS.put(job)
    log(f"در صف: {job.get('label', '')}")


# ====================================================================== inbox watcher
def signature(path):
    try:
        if os.path.isfile(path):
            st = os.stat(path)
            return (1, st.st_size, st.st_mtime)
        n = size = mtime = 0
        for dp, _, fns in os.walk(path):
            for fn in fns:
                st = os.stat(os.path.join(dp, fn))
                n, size, mtime = n + 1, size + st.st_size, max(mtime, st.st_mtime)
        return (n, size, mtime)
    except OSError:
        return None


def watcher():
    last = {}
    while True:
        time.sleep(3)
        if not CFG.get("watch_inbox") or not repo_path():
            continue
        inbox = inbox_path()
        try:
            os.makedirs(inbox, exist_ok=True)
            entries = [os.path.join(inbox, e) for e in os.listdir(inbox)
                       if e not in ("_done", "_failed") and not e.startswith((".", "~$"))
                       and not e.endswith((".tmp", ".crdownload", ".part"))]
        except OSError:
            continue
        with S.lock:
            entries = [e for e in entries if e not in S.inbox_busy]
        sigs = {e: signature(e) for e in entries}
        ready = [e for e in entries if sigs[e] and sigs[e] == last.get(e)]
        last = sigs
        folders = [e for e in ready if os.path.isdir(e) or e.lower().endswith(".zip")]
        loose = [e for e in ready if e not in folders]
        for job_paths in [[f] for f in folders] + ([loose] if loose else []):
            with S.lock:
                S.inbox_busy.update(job_paths)
            enqueue({"type": "paths", "paths": job_paths, "inbox": job_paths,
                     "label": "از پوشه inbox: " + ", ".join(os.path.basename(p) for p in job_paths)})


# ====================================================================== scheduler
def run_schedule(sc):
    a = get_account(sc.get("account"))
    if not a:
        log("اکانتِ این زمان‌بندی دیگر وجود ندارد.", "warn")
        return
    src = (sc.get("source") or "").strip()
    paths = [src] if src and os.path.exists(src) else []
    if src and not paths:
        log(f"پوشه منبع پیدا نشد: {src}", "warn")
        return
    enqueue({"type": "paths", "paths": paths, "auto": True, "account": a["id"],
             "label": f"کامیت خودکار — {a['label']}"})


def scheduler():
    while True:
        time.sleep(20)
        try:
            now = time.localtime()
            today, cur = time.strftime("%Y-%m-%d", now), now.tm_hour * 60 + now.tm_min
            fired = False
            for sc in CFG.get("schedules", []):
                if not sc.get("enabled") or sc.get("last_run") == today \
                        or now.tm_wday not in sc.get("days", range(7)):
                    continue
                h, m = map(int, sc["time"].split(":"))
                if 0 <= cur - (h * 60 + m) <= 30:       # tolerates a PC that started a bit late
                    sc["last_run"], fired = today, True
                    run_schedule(sc)
            if fired:
                save_config()
        except Exception as e:
            log(f"خطای زمان‌بندی: {e}", "error")


# ====================================================================== setup checks
def ollama_status():
    """Returns (running, models list)."""
    try:
        data = http_json(ollama_host() + "/api/tags", timeout=3)
        return True, [m["name"] for m in data.get("models", [])]
    except Exception:
        return False, []


def model_installed(models):
    want = CFG["ai_model"]
    return any(m == want or m == want + ":latest" or m.split(":")[0] == want for m in models)


def setup_status():
    items = {}
    g = git_exe()
    items["git"] = {"ok": bool(g), "detail": run([g, "--version"]).stdout.strip() if g else ""}

    acc = get_account() or {}
    name, email = acc.get("git_name", ""), acc.get("git_email", "")
    if g and not (name and email):
        name = name or run([g, "config", "--global", "user.name"]).stdout.strip()
        email = email or run([g, "config", "--global", "user.email"]).stdout.strip()
    items["identity"] = {"ok": bool(name and email), "name": name, "email": email}

    if is_ollama():
        exe = ollama_exe()
        running, models = ollama_status()
        items["ollama"] = {"ok": running, "installed": bool(exe) or running, "running": running}
        items["model"] = {"ok": running and model_installed(models), "model": CFG["ai_model"],
                          "models": models}
    else:
        items["ollama"] = {"ok": True, "skipped": True}
        items["model"] = {"ok": bool(CFG["ai_model"]), "model": CFG["ai_model"], "skipped": True}

    root = repo_path()
    repo_ok = bool(root) and os.path.isdir(os.path.join(root, ".git"))
    remote = git(["remote", "get-url", "origin"], root, check=False).stdout.strip() \
        if repo_ok and g else ""
    has_commit = repo_ok and g and git(["rev-parse", "--verify", "HEAD"], root,
                                       check=False).returncode == 0
    items["repo"] = {"ok": repo_ok and bool(remote), "path": root, "remote": remote,
                     "url": web_url(remote), "empty": repo_ok and not has_commit}
    gh_ok = bool(S.push_ok) or (S.push_ok is None and bool(CFG.get("github_ok")))
    items["github"] = {"ok": gh_ok, "tested": S.push_ok is not None, "msg": S.push_msg}
    items["inbox"] = {"ok": True, "path": inbox_path()}
    all_ok = all(v["ok"] for k, v in items.items() if k != "inbox")
    return {"items": items, "ready": all_ok}


# ====================================================================== setup actions
def bg_task(name, label, func):
    def wrapper():
        with S.lock:
            S.tasks[name] = label
        try:
            func()
            notify("✅ آماده شد", label, key="task-done")
        except Exception as e:
            log(f"خطا: {e}", "error")
            traceback.print_exc()
            notify("❌ خطا", f"{label}: {e}", key="task-fail")
        finally:
            with S.lock:
                S.tasks.pop(name, None)
            set_progress(None)
    threading.Thread(target=wrapper, daemon=True).start()


def winget_install(pkg_id, label):
    wg = shutil.which("winget")
    if not wg:
        return False
    log(f"در حال نصب {label} با winget… (ممکن است ویندوز اجازه بخواهد، Yes بزن)")
    set_progress(f"در حال نصب {label}", None, "چند دقیقه طول می‌کشد")
    r = run([wg, "install", "-e", "--id", pkg_id, "--silent",
             "--accept-package-agreements", "--accept-source-agreements"], timeout=1800)
    out = (r.stdout + r.stderr).strip()
    if r.returncode == 0 or "already installed" in out.lower():
        log(f"{label} نصب شد ✔", "ok")
        return True
    log(f"نصب {label} با winget نشد: {out.splitlines()[-1] if out else r.returncode}", "warn")
    return False


def action_install_git():
    if not winget_install("Git.Git", "Git"):
        log("صفحه دانلود Git را در مرورگر باز کردم؛ نصبش کن (همه گزینه‌ها پیش‌فرض) "
            "و بعد «بررسی دوباره» را بزن.", "warn")
        webbrowser.open("https://git-scm.com/download/win")


def action_install_ollama():
    if not winget_install("Ollama.Ollama", "Ollama"):
        log("دانلود Ollama را در مرورگر شروع کردم؛ فایل را اجرا و نصب کن، "
            "بعد «بررسی دوباره» را بزن.", "warn")
        webbrowser.open("https://ollama.com/download/OllamaSetup.exe")
        return
    time.sleep(3)
    action_start_ollama()


def action_start_ollama():
    if ollama_status()[0]:
        log("Ollama در حال اجراست ✔", "ok")
        return
    exe = ollama_exe()
    if not exe:
        raise RuntimeError("Ollama پیدا نشد؛ اول نصبش کن.")
    subprocess.Popen([exe, "serve"], creationflags=NO_WINDOW,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(20):
        time.sleep(1)
        if ollama_status()[0]:
            log("Ollama روشن شد ✔", "ok")
            return
    raise RuntimeError("Ollama روشن نشد. یک بار از منوی استارت Ollama را باز کن.")


def action_pull_model():
    if not ollama_status()[0]:
        action_start_ollama()
    model = CFG["ai_model"]
    log(f"در حال دانلود مدل {model}… (صبور باش؛ مدل سبک حدود ۱ گیگابایت است)")
    req = urllib.request.Request(ollama_host() + "/api/pull", method="POST",
                                 data=json.dumps({"model": model, "stream": True}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=7200) as r:
        for line in r:
            try:
                d = json.loads(line.decode())
            except json.JSONDecodeError:
                continue
            if d.get("error"):
                raise RuntimeError(d["error"])
            total, done = d.get("total"), d.get("completed")
            pct = round(done * 100 / total, 1) if total and done else None
            txt = d.get("status", "")
            if total and done:
                txt += f" — {done / 1e9:.2f} / {total / 1e9:.2f} GB"
            set_progress(f"دانلود مدل {model}", pct, txt)
    log(f"مدل {model} آماده است ✔", "ok")


def action_set_identity(name, email):
    if not (name.strip() and email.strip()):
        raise RuntimeError("اسم و ایمیل را وارد کن.")
    a = get_account()
    a["git_name"], a["git_email"] = name.strip(), email.strip()
    save_config()
    log("هویت git برای این اکانت ذخیره شد ✔", "ok")


def init_empty_repo(root):
    log("ریپو خالی است؛ اولین کامیت (README) را می‌سازم…")
    git(["checkout", "-q", "-B", "main"], root, check=False)
    readme = os.path.join(root, "README.md")
    if not os.path.exists(readme):
        name = os.path.basename(root)
        with open(readme, "w", encoding="utf-8") as f:
            f.write(f"# {name}\n")
    git(["add", "README.md"], root)
    git(["commit", "-m", "chore: initial commit"], root)


def action_test_push():
    root = repo_path()
    if not root:
        raise RuntimeError("اول ریپو را وصل کن.")
    if git(["rev-parse", "--verify", "HEAD"], root, check=False).returncode != 0:
        init_empty_repo(root)
    log("در حال تست اتصال به GitHub… اگر پنجره ورود باز شد، "
        "«Sign in with your browser» را بزن و در مرورگر Authorize کن.")
    set_progress("در حال تست اتصال به GitHub", None, "اگر پنجره ورود باز شد، وارد شو")
    upstream = git(["rev-parse", "--abbrev-ref", "@{u}"], root, check=False).stdout.strip()
    if upstream:
        r = git(["push", "--dry-run"], root, check=False, timeout=300)
    else:
        r = git(["push", "-u", "origin", "HEAD"], root, check=False, timeout=300)
    if r.returncode == 0:
        S.push_ok, S.push_msg = True, ""
        CFG["github_ok"] = True
        save_config()
        log("اتصال به GitHub برقرار است ✔", "ok")
    else:
        err = (r.stderr.strip().splitlines() or ["?"])[-1]
        S.push_ok, S.push_msg = False, err
        CFG["github_ok"] = False
        save_config()
        hint = ""
        if "Authentication" in err or "403" in err or "terminal prompts disabled" in err:
            hint = " (لاگین نشد؛ دوباره امتحان کن و در پنجره ورود، با مرورگر وارد شو)"
        elif "Could not resolve" in err or "timed out" in err or "unable to access" in err:
            hint = " (به GitHub وصل نشد؛ اینترنت/VPN را چک کن)"
        log("اتصال به GitHub نشد: " + err + hint, "error")


def quiet_github_check():
    """At startup: confirm saved GitHub access without popping anything up."""
    root = repo_path()
    if not root or not CFG.get("github_ok") or not os.path.isdir(os.path.join(root, ".git")):
        return
    env_r = git(["ls-remote", "--heads", "origin"], root, check=False, timeout=60)
    if env_r.returncode == 0:
        S.push_ok = True
    else:
        log("اتصال به GitHub الان برقرار نیست (اینترنت/VPN؟). وقتی وصل شدی، "
            "در «راه‌اندازی» دکمه «تست / لاگین» را بزن.", "warn")


def action_clone(url, parent):
    url = url.strip()
    if not re.match(r"^(https://|git@)", url):
        raise RuntimeError("لینک ریپو باید با https:// شروع شود؛ مثل "
                           "https://github.com/USER/REPO")
    if url.startswith("https://") and not url.endswith(".git"):
        url = url.rstrip("/") + ".git"
    acc = get_account() or {}
    url = with_user(url, acc.get("github_user"))
    name = re.sub(r"\.git$", "", url.rstrip("/").split("/")[-1].split(":")[-1])
    parent = os.path.abspath(os.path.expanduser(parent or CFG["repos_folder"]))
    slug = re.sub(r"[^\w.-]", "_", acc.get("github_user") or acc.get("label") or acc.get("id", ""))
    dest = os.path.join(parent, slug, name)
    if os.path.isdir(os.path.join(dest, ".git")):
        remote = git(["remote", "get-url", "origin"], dest, check=False).stdout.strip()
        if strip_user(remote).rstrip("/").removesuffix(".git") != strip_user(url).removesuffix(".git"):
            raise RuntimeError(f"پوشه {dest} از قبل یک ریپوی دیگر است ({remote}).")
        log(f"این ریپو قبلاً اینجا کلون شده؛ از همان استفاده می‌کنم: {dest}", "ok")
    else:
        if os.path.exists(dest) and os.listdir(dest):
            raise RuntimeError(f"پوشه {dest} وجود دارد و خالی نیست.")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        log(f"در حال کلون کردن {url} …")
        set_progress("در حال کلون کردن ریپو", None, "اگر ریپو خصوصی است، پنجره ورود باز می‌شود")
        r = git(["clone", url, dest], os.path.dirname(dest), check=False, timeout=1800)
        if r.returncode != 0:
            raise RuntimeError("کلون نشد: " + (r.stderr.strip().splitlines() or ["?"])[-1])
        log(f"کلون شد: {dest}", "ok")
    CFG["repo"] = dest.replace("\\", "/")
    CFG["repos_folder"] = parent.replace("\\", "/")
    CFG["github_ok"] = False
    save_config()
    S.push_ok = None
    action_test_push()


def action_use_existing(path):
    path = os.path.abspath(os.path.expanduser(path.strip()))
    if not os.path.isdir(os.path.join(path, ".git")):
        raise RuntimeError("این پوشه ریپوی git نیست.")
    CFG["repo"] = path.replace("\\", "/")
    CFG["github_ok"] = False
    save_config()
    S.push_ok = None
    log(f"ریپو تنظیم شد: {path}", "ok")
    action_test_push()


# ---------------------------------------------------------------- GitHub: list the account's repositories
def github_credential(user, reject_token=""):
    """Asks Git's credential helper (Git Credential Manager) for the saved GitHub login of [user].
    The token is used only on this computer, never sent to the page. May open GitHub's login window once."""
    exe = git_exe()
    if not exe:
        raise RuntimeError("Git نصب نیست. از تب «راه‌اندازی» نصبش کن.")
    base = "protocol=https\nhost=github.com\n" + (f"username={user}\n" if user else "")
    if reject_token:                       # drop a stale/invalid token so the next try asks for a fresh login
        run([exe, "credential", "reject"], input_text=base + f"password={reject_token}\n\n", timeout=30)
        return "", ""
    r = run([exe, "credential", "fill"], input_text=base + "\n", timeout=240)
    if r.returncode != 0:
        return "", ""
    kv = {}
    for line in r.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k] = v
    return kv.get("password", ""), kv.get("username", "")


def gh_get(path, token=""):
    headers = {"User-Agent": "DeepCommit", "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request("https://api.github.com" + path, headers=headers)
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode("utf-8"))


def list_account_repos(user_override=""):
    """All repositories the (active) account can access: own, shared with it and its organizations'."""
    acc = get_account() or {}
    user = (user_override or acc.get("github_user") or "").strip()
    token, login, source, raw = "", "", "token", []
    try:
        token, _ = github_credential(user)
        if token:
            try:
                login = gh_get("/user", token).get("login", "")
                for page in range(1, 11):          # up to 1000 repositories
                    chunk = gh_get(f"/user/repos?per_page=100&page={page}&sort=updated"
                                   "&affiliation=owner,collaborator,organization_member", token)
                    raw += chunk
                    if len(chunk) < 100:
                        break
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    github_credential(user, reject_token=token)
                token, raw = "", []
        if not token:                                # no usable login: public repositories only
            if not user:
                raise RuntimeError("لاگین GitHub پیدا نشد. یوزرنیم GitHub این اکانت را در «ویرایش اکانت» بنویس "
                                   "یا یک‌بار در «راه‌اندازی» ← «تست / لاگین» وارد شو.")
            source, login = "public", user
            for page in range(1, 11):
                chunk = gh_get(f"/users/{urllib.parse.quote(user)}/repos?per_page=100&page={page}&sort=updated")
                raw += chunk
                if len(chunk) < 100:
                    break
    except urllib.error.URLError as e:
        raise RuntimeError("به GitHub وصل نشدم (اینترنت/VPN؟): " + str(getattr(e, "reason", e)))
    repos = [{"name": x.get("full_name", ""), "private": bool(x.get("private")), "fork": bool(x.get("fork")),
              "desc": x.get("description") or "", "url": x.get("clone_url", ""),
              "updated": (x.get("pushed_at") or x.get("updated_at") or "")[:10]} for x in raw]
    return {"ok": True, "repos": repos, "source": source, "login": login}


def native_pick(kind):
    """Opens a native file/folder dialog on this computer. Returns path or ''."""
    try:
        import tkinter
        from tkinter import filedialog
    except ImportError:
        raise RuntimeError("پنجره انتخاب فایل در دسترس نیست؛ پوشه را بکش و رها کن.")
    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        if kind == "folder":
            return filedialog.askdirectory(title="پوشه پروژه را انتخاب کن") or ""
        if kind == "zip":
            return filedialog.askopenfilename(title="فایل zip را انتخاب کن",
                                              filetypes=[("Zip", "*.zip")]) or ""
        if kind == "files":
            return list(filedialog.askopenfilenames(title="فایل‌ها را انتخاب کن")) or ""
        return filedialog.askdirectory(title="انتخاب پوشه") or ""
    finally:
        root.destroy()


PICK_LOCK = threading.Lock()


def open_path(p):
    if IS_WIN:
        os.startfile(p)
    else:
        webbrowser.open("file://" + p)


# ====================================================================== HTTP server
def safe_rel(p):
    parts = [x for x in p.replace("\\", "/").split("/") if x not in ("", ".")]
    if not parts or any(x == ".." or ":" in x for x in parts):
        raise ValueError("bad path")
    return os.path.join(*parts)


# ---------------------------------------------------------------- update check
UPDATE_INFO = {}


def update_repo():
    """'owner/repo' whose GitHub Releases carry new installers (env var, or update_repo.txt baked in at build time)."""
    r = os.environ.get("DEEPCOMMIT_UPDATE_REPO", "").strip()
    if not r:
        try:
            with open(os.path.join(HERE, "update_repo.txt"), encoding="utf-8") as f:
                r = f.read().strip()
        except OSError:
            r = ""
    return r if re.fullmatch(r"[\w.-]+/[\w.-]+", r) else ""


def _ver(s):
    return tuple(int(x) for x in re.findall(r"\d+", str(s))[:4])


def check_update():
    """Ask GitHub for the latest release. Fails silently (offline / private repo / no release) -> no banner."""
    repo = update_repo()
    if not repo:
        return {"ok": True, "available": False}
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/releases/latest",
            headers={"User-Agent": "DeepCommit", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read().decode("utf-8"))
    except Exception:
        return {"ok": True, "available": False}
    tag = str(d.get("tag_name") or "")
    if not tag or _ver(tag) <= _ver(VERSION):
        return {"ok": True, "available": False}
    page = d.get("html_url") or f"https://github.com/{repo}/releases/latest"
    exe = next((x.get("browser_download_url") for x in d.get("assets", []) if str(x.get("name", "")).lower().endswith(".exe")), None)
    UPDATE_INFO["url"] = exe or page
    return {"ok": True, "available": True, "current": VERSION, "latest": tag.lstrip("vV")}


def handle_action(name, a):
    """Returns a JSON-able dict."""
    if name == "save_settings":
        allowed = set(DEFAULT_CONFIG) - {"repo", "lang", "accounts", "active_account", "schedules"}
        for k, v in a.get("settings", {}).items():
            if k in allowed:
                CFG[k] = v
        apply_profile()
        save_config()
        log("تنظیمات ذخیره شد ✔", "ok")
        return {"ok": True}
    if name == "process_path":
        paths = a["paths"] if isinstance(a.get("paths"), list) else [a.get("path", "")]
        paths = [p for p in paths if p]
        if not paths:
            return {"ok": False}
        enqueue({"type": "paths", "paths": paths, "merge": bool(a.get("merge")),
                 "label": ", ".join(os.path.basename(p.rstrip("/\\")) for p in paths)})
        return {"ok": True}
    if name == "pick":
        if not PICK_LOCK.acquire(blocking=False):
            return {"ok": False, "error": "پنجره انتخاب از قبل باز است."}
        try:
            picked = native_pick(a.get("kind", "folder"))
        finally:
            PICK_LOCK.release()
        if a.get("just_return"):
            return {"ok": True, "path": picked}
        if picked:
            paths = picked if isinstance(picked, list) else [picked]
            enqueue({"type": "paths", "paths": paths, "merge": bool(a.get("merge")),
                     "label": ", ".join(os.path.basename(p) for p in paths)})
        return {"ok": True, "path": picked}
    if name == "process_upload":
        sess = re.sub(r"[^a-zA-Z0-9]", "", a["session"])
        base = os.path.join(UPLOAD_DIR, sess)
        targets = [os.path.join(base, safe_rel(t)) for t in a["targets"]]
        enqueue({"type": "paths", "paths": targets, "merge": bool(a.get("merge")),
                 "cleanup": base, "label": ", ".join(a["targets"])})
        return {"ok": True}
    if name == "reword":
        enqueue({"type": "reword", "label": "بازنویسی پیام آخرین کامیت"})
        return {"ok": True}
    if name == "review":
        with S.lock:
            if S.review_event:
                S.review_result = a
                S.review_event.set()
                S.review_event = None
        return {"ok": True}
    if name == "toggle_watch":
        CFG["watch_inbox"] = bool(a.get("on"))
        save_config()
        log("پایش پوشه inbox " + ("روشن شد" if CFG["watch_inbox"] else "خاموش شد"))
        return {"ok": True}
    if name == "open_inbox":
        os.makedirs(inbox_path(), exist_ok=True)
        open_path(inbox_path())
        return {"ok": True}
    if name == "open_repo_folder":
        if repo_path():
            open_path(repo_path())
        return {"ok": True}
    if name == "clear_log":
        with S.lock:
            S.logs = []
        return {"ok": True}
    tasks = {
        "install_git": ("نصب Git", action_install_git),
        "install_ollama": ("نصب Ollama", action_install_ollama),
        "start_ollama": ("روشن کردن Ollama", action_start_ollama),
        "pull_model": ("دانلود مدل", action_pull_model),
        "test_push": ("تست اتصال GitHub", action_test_push),
        "set_identity": ("ذخیره هویت", lambda: action_set_identity(a.get("name", ""),
                                                                 a.get("email", ""))),
        "clone": ("کلون ریپو", lambda: action_clone(a.get("url", ""), a.get("parent", ""))),
        "use_existing": ("استفاده از ریپوی موجود", lambda: action_use_existing(a.get("path", ""))),
    }
    if name in tasks:
        label, fn = tasks[name]
        if name in S.tasks:
            return {"ok": False, "error": "این کار در حال انجام است."}
        bg_task(name, label, fn)
        return {"ok": True}
    if name in ("switch_account", "add_account", "delete_account"):
        with S.lock:
            busy = S.status != "idle" or not JOBS.empty() or bool(S.tasks)
        if busy:
            return {"ok": False, "error": "الان برنامه مشغول است؛ بعد از پایان کار دوباره امتحان کن."}
        if name == "add_account":
            label = a.get("label", "").strip()
            if not label:
                return {"ok": False, "error": "یک نام برای اکانت بنویس."}
            acc = {"id": secrets.token_hex(4), "label": label,
                   "github_user": a.get("github_user", "").strip(),
                   "git_name": a.get("git_name", "").strip() or label,
                   "git_email": a.get("git_email", "").strip(), "repo": "", "github_ok": False}
            CFG["accounts"].append(acc)
            apply_account(acc["id"])
            save_config()
            log(f"اکانت «{label}» اضافه شد و فعال است.", "ok")
            if a.get("url", "").strip():
                bg_task("clone", "کلون ریپو", lambda: action_clone(a["url"], ""))
            return {"ok": True}
        if not get_account(a.get("id")):
            return {"ok": False, "error": "اکانت پیدا نشد."}
        if name == "switch_account":
            apply_account(a["id"])
            save_config()
            log(f"اکانت فعال: {get_account()['label']}", "ok")
            threading.Thread(target=quiet_github_check, daemon=True).start()
            return {"ok": True}
        if len(CFG["accounts"]) < 2:
            return {"ok": False, "error": "حداقل یک اکانت باید بماند."}
        CFG["accounts"] = [x for x in CFG["accounts"] if x["id"] != a["id"]]
        CFG["schedules"] = [x for x in CFG["schedules"] if x.get("account") != a["id"]]
        if CFG["active_account"] == a["id"]:
            apply_account(CFG["accounts"][0]["id"])
        save_config()
        log("اکانت حذف شد (فایل‌های روی کامپیوتر دست‌نخورده ماندند).", "ok")
        return {"ok": True}
    if name == "update_account":
        acc = get_account()
        for k in ("label", "github_user", "git_name", "git_email"):
            if k in a:
                acc[k] = a[k].strip()
        root = repo_path()
        if root and os.path.isdir(os.path.join(root, ".git")):
            remote = git(["remote", "get-url", "origin"], root, check=False).stdout.strip()
            if remote.startswith("https://"):
                git(["remote", "set-url", "origin", with_user(remote, acc["github_user"])], root)
        save_config()
        log("مشخصات اکانت ذخیره شد ✔", "ok")
        return {"ok": True}
    if name == "save_schedule":
        if not get_account(a.get("account")) or not re.match(r"^\d{1,2}:\d{2}$", a.get("time", "")):
            return {"ok": False, "error": "اکانت و ساعت را درست انتخاب کن."}
        sc = {"id": secrets.token_hex(4), "account": a["account"], "time": a["time"],
              "days": [int(d) for d in a.get("days", range(7))], "source": a.get("source", "").strip(),
              "enabled": True, "last_run": ""}
        CFG["schedules"].append(sc)
        save_config()
        log(f"کامیت خودکار ثبت شد: {sc['time']}", "ok")
        return {"ok": True}
    if name in ("toggle_schedule", "delete_schedule", "run_schedule"):
        sc = next((x for x in CFG["schedules"] if x["id"] == a.get("id")), None)
        if not sc:
            return {"ok": False, "error": "پیدا نشد."}
        if name == "toggle_schedule":
            sc["enabled"] = bool(a.get("on"))
        elif name == "delete_schedule":
            CFG["schedules"].remove(sc)
        else:
            run_schedule(sc)
        save_config()
        return {"ok": True}
    if name == "readme_generate":
        if not repo_path():
            return {"ok": False, "error": "ریپو هنوز تنظیم نشده. از تب «راه‌اندازی» لینک ریپو را بده."}
        lang = "fa" if a.get("lang") == "fa" else "en"
        enqueue({"type": "func", "label": "ساخت README", "func": lambda: readme_gen_job(lang)})
        return {"ok": True, "message": "در صف قرار گرفت"}
    if name == "readme_draft":
        with S.lock:
            return {"ok": True, **README}
    if name == "readme_save":
        text = str(a.get("text") or "").strip()
        if len(text) < 20:
            return {"ok": False, "error": "متن README خالی است."}
        commit = bool(a.get("commit", True))
        enqueue({"type": "func", "label": "ذخیره README", "func": lambda: readme_save_job(text, commit)})
        return {"ok": True, "message": "در صف قرار گرفت"}
    if name == "list_repos":
        try:
            return list_account_repos(a.get("user", ""))
        except Exception as e:
            return {"ok": False, "error": str(e)}
    if name == "check_update":
        return check_update()
    if name == "open_update":
        url = UPDATE_INFO.get("url", "")
        if url.startswith("https://github.com/"):
            webbrowser.open(url)
            return {"ok": True}
        return {"ok": False, "error": "لینک به‌روزرسانی در دسترس نیست"}
    if name == "quit":
        log("برنامه بسته شد. خداحافظ 👋")
        threading.Timer(0.5, lambda: os._exit(0)).start()
        return {"ok": True}
    return {"ok": False, "error": "unknown action"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self):
        return self.headers.get("X-Token") == TOKEN

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/":
            with open(UI_PATH, encoding="utf-8") as f:
                html = f.read().replace("__TOKEN__", TOKEN).replace("__VERSION__", VERSION)
            return self._send(200, html.encode(), "text/html")
        if u.path.startswith("/assets/"):
            fn = os.path.basename(u.path)
            fp = os.path.join(HERE, "assets", fn)
            if not os.path.isfile(fp):
                return self._send(404, {"error": "not found"})
            ctype = "image/x-icon" if fn.endswith(".ico") else "image/png"
            with open(fp, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "max-age=3600")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if u.path == "/favicon.ico":
            self.path = "/assets/icon.ico"
            return self.do_GET()
        if u.path == "/api/ping":
            return self._send(200, {"app": APP_NAME})
        if not self._authorized():
            return self._send(403, {"error": "forbidden"})
        if u.path == "/api/i18n":
            return self._send(200, i18n_map())
        if u.path == "/api/state":
            LAST_UI_POLL[0] = time.time()
            since = int(urllib.parse.parse_qs(u.query).get("since", ["0"])[0])
            with S.lock:
                return self._send(200, {
                    "status": S.status, "current": S.current, "progress": S.progress,
                    "logs": [l for l in S.logs if l["id"] > since], "history": S.history,
                    "review": S.review, "tasks": S.tasks, "queue": JOBS.qsize(), "readme_id": README["id"],
                    "watch": CFG.get("watch_inbox"), "inbox": inbox_path(),
                    "repo": repo_path(), "ignore": CFG["ignore"],
                    "accounts": [{k: x.get(k, "") for k in ("id", "label", "github_user", "git_name", "git_email")}
                                 for x in CFG["accounts"]],
                    "active": CFG["active_account"], "schedules": CFG["schedules"]})
        if u.path == "/api/setup":
            try:
                return self._send(200, setup_status())
            except Exception as e:
                return self._send(200, {"items": {}, "ready": False, "error": str(e)})
        if u.path == "/api/config":
            return self._send(200, CFG)
        if u.path == "/api/commits":
            root = repo_path()
            if not root or not os.path.isdir(os.path.join(root, ".git")):
                return self._send(200, [])
            out = git(["log", "-15", "--pretty=%H%x1f%h%x1f%s%x1f%ar%x1e"], root,
                      check=False).stdout
            url = web_url(git(["remote", "get-url", "origin"], root, check=False).stdout.strip())
            rows = []
            for rec in out.split("\x1e"):
                f = rec.strip().split("\x1f")
                if len(f) == 4:
                    rows.append({"hash": f[1], "title": f[2], "when": f[3],
                                 "url": f"{url}/commit/{f[0]}" if url else ""})
            return self._send(200, rows)
        self._send(404, {"error": "not found"})

    def do_PUT(self):
        u = urllib.parse.urlparse(self.path)
        if u.path != "/api/upload" or not self._authorized():
            return self._send(403, {"error": "forbidden"})
        q = urllib.parse.parse_qs(u.query)
        try:
            sess = re.sub(r"[^a-zA-Z0-9]", "", q["s"][0])
            dest = os.path.join(UPLOAD_DIR, sess, safe_rel(q["p"][0]))
        except (KeyError, ValueError):
            return self._send(400, {"error": "bad path"})
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        remaining = int(self.headers.get("Content-Length", 0))
        with open(dest, "wb") as f:
            while remaining > 0:
                chunk = self.rfile.read(min(1 << 20, remaining))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)
        self._send(200, {"ok": True})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if not u.path.startswith("/api/action/") or not self._authorized():
            return self._send(403, {"error": "forbidden"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            self._send(200, handle_action(u.path.rsplit("/", 1)[-1], body))
        except Exception as e:
            log(f"خطا: {e}", "error")
            self._send(200, {"ok": False, "error": str(e)})


# ====================================================================== main
def open_ui(url):
    """Open the UI in its own chromeless window (Edge/Chrome --app mode); fall back to the default browser."""
    if IS_WIN:
        bases = [os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData")]
        for base in filter(None, bases):
            for rel in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
                exe = os.path.join(base, rel)
                if os.path.isfile(exe):
                    try:
                        subprocess.Popen(
                            [exe, f"--app={url}", f"--user-data-dir={os.path.join(DATA_DIR, 'window-profile')}",
                             "--window-size=1180,820", "--no-first-run", "--no-default-browser-check"],
                            creationflags=NO_WINDOW)
                        return
                    except Exception:
                        pass
    webbrowser.open(url)


def already_running():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/ping", timeout=1) as r:
            return json.loads(r.read().decode()).get("app") == APP_NAME
    except Exception:
        return False


def main():
    url = f"http://127.0.0.1:{PORT}/"
    if already_running():
        if "--no-browser" not in sys.argv:
            open_ui(url)
        return
    load_config()
    shutil.rmtree(UPLOAD_DIR, ignore_errors=True)
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=watcher, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=quiet_github_check, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    hw = apply_profile() or detect_hardware()
    log(f"سیستم: RAM {hw['ram_gb']:.1f}GB ({hw['free_gb']:.1f} آزاد)، {hw['cpus']} هسته "
        f"← مدل {CFG['ai_model']} (context {CFG['ai_context']})")
    if hw.get("avx") is False:
        log("CPU شما دستورات AVX ندارد؛ Ollama روی آن ممکن است خیلی کند باشد.", "warn")
    log(f"{APP_NAME} {VERSION} آماده است.", "ok")
    if FROZEN:
        def _bg_update_notice():
            time.sleep(30)
            r = check_update()
            if r.get("available"):
                notify("⬆ نسخهٔ جدید DeepCommit", f"نسخهٔ {r['latest']} آمده است؛ برنامه را باز کن و «به‌روزرسانی» را بزن.", key="update")
        threading.Thread(target=_bg_update_notice, daemon=True).start()
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: open_ui(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
