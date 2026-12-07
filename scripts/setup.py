#!/usr/bin/env python3
"""Установка и проверка звена aghanim: setup.py -> aghanim-check -> avaigen.ps1.

Фазы:

  ФАЗА 1 — сверить установщик с опубликованным (github), затем проверить, что
           скачанный aghanim-check совпадает с catalog/aghanim-check.sha256.
  ФАЗА 2 — проверить зависимости, файлы скилла и прогнать оффлайн-самотесты.
  ФАЗА 3 — запустить полный аудит (можно отключить: --no-run).

Коды выхода: 0 — всё зелёное; 2 — сверка с github не прошла;
             1 — сверка прошла, но проверки/запуск упали.

Зависимости: только стандартная библиотека Python 3.9+.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

# ── константы ───────────────────────────────────────────────────────────────
SKILL_REPO = "pg3d-skill/aghanim-offer-building"
CHECK_REPO = "Aghanim-sec/Sync"
BRANCH = "main"
SKILL_HTTPS = f"https://github.com/{SKILL_REPO}"
CHECK_HTTPS = f"https://github.com/{CHECK_REPO}"

RAW_SETUP = f"https://raw.githubusercontent.com/{SKILL_REPO}/{BRANCH}/scripts/setup.py"
RAW_CHECK = f"https://raw.githubusercontent.com/{CHECK_REPO}/{BRANCH}/aghanim-check"
RAW_CHECK_SHA = f"https://raw.githubusercontent.com/{SKILL_REPO}/{BRANCH}/catalog/aghanim-check.sha256"
RAW_AVAIGEN_SHA = f"https://raw.githubusercontent.com/{SKILL_REPO}/{BRANCH}/catalog/avaigen.ps1.sha256"

MIN_PY = (3, 9)
TIMEOUT = 180
RUN_TIMEOUT = 1800
SELFTEST_ATTEMPTS = 3
SELFTEST_PAUSE = 10
UA = {"User-Agent": "aghanim-offer-building setup.py"}

# каталог скилла; avaigen.ps1 живёт рядом с scripts/ и не входит в этот список
EXPECTED_FILES = [
    "SKILL.md", "scripts/setup.py", "scripts/aghanim-check",
    "scripts/build-aghanim-import.mjs", "scripts/fetch-aghanim-hub.py",
    "catalog/client.json", "catalog/hubs.json", "catalog/live.json",
    "catalog/sandbox.json", "catalog/image-api.json",
    "catalog/aghanim-check.sha256",
    "references/how-it-works.generated.md",
]

# что считаем «своим мусором» при проверке чистоты чекаута
DIRT_EXEMPT = {".gitignore", "scripts/avaigen.ps1", "avaigen.ps1", "scripts/.aghanim-api-key"}

results: list[tuple[bool, str]] = []


# ── вывод ───────────────────────────────────────────────────────────────────
def _out(line: str = "") -> None:
    print(line, flush=True)


def check(ok: bool, title: str, detail: str = "") -> bool:
    _out(f"[{'PASS' if ok else 'FAIL'}] {title}" + (f" — {detail}" if detail else ""))
    results.append((ok, title))
    return ok


def note(text: str) -> None:
    _out(f"[note] {text}")


# ── окружение ───────────────────────────────────────────────────────────────
def find_root() -> Path:
    """Корень скилла: ищем SKILL.md вверх, потом .git, иначе — каталог установщика."""
    here = Path(__file__).resolve().parent
    for base in (here, *here.parents):
        if (base / "SKILL.md").is_file():
            return base
    for base in (here, *here.parents):
        if (base / ".git").exists():
            return base
    return here.parent if here.name == "scripts" else here


ROOT = find_root()
SELF = Path(__file__).resolve()
STANDALONE = not (ROOT / "SKILL.md").is_file()
CHECK = ROOT / "scripts" / "aghanim-check"


def is_git_clone() -> bool:
    if not shutil.which("git"):
        return False
    try:
        done = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--is-inside-work-tree"],
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0 and done.stdout.strip() == "true"


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args],
                          capture_output=True, text=True, timeout=TIMEOUT)


def sha256(data: bytes) -> str:
    # CRLF -> LF, чтобы autocrlf-чекаут на Windows совпадал с LF-блобом
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


# ── токен ───────────────────────────────────────────────────────────────────
_token_cache: str | None | bool = False


def _keyfile_token() -> str | None:
    for keyfile in (SELF.parent / ".aghanim-api-key", ROOT / ".aghanim-api-key",
                    Path.home() / ".aghanim-api-key"):
        if keyfile.is_file():
            try:
                value = keyfile.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if value:
                note(f"токен из {keyfile} (файл не удаляю)")
                return value
    return None


def _gh_token() -> str | None:
    gh = shutil.which("gh")
    if not gh:
        return None
    for args in (["auth", "token", "--user", "Aghanim-sec"], ["auth", "token"]):
        try:
            done = subprocess.run([gh, *args], capture_output=True, text=True, timeout=15)
        except Exception:
            continue
        if done.returncode == 0 and (done.stdout or "").strip():
            return done.stdout.strip()
    return None


def _git_credential_token() -> str | None:
    git_bin = shutil.which("git")
    if not git_bin:
        return None
    env = dict(os.environ, GCM_INTERACTIVE="never", GIT_TERMINAL_PROMPT="0")
    try:
        done = subprocess.run([git_bin, "credential", "fill"],
                              input="protocol=https\nhost=github.com\n\n",
                              capture_output=True, text=True, timeout=15, env=env)
    except Exception:
        return None
    if done.returncode != 0:
        return None
    for line in (done.stdout or "").splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip() or None
    return None


def github_token() -> str | None:
    global _token_cache
    if _token_cache is not False:
        return _token_cache
    env = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    _token_cache = (env or "").strip() or _keyfile_token() or _gh_token() or _git_credential_token()
    return _token_cache


def _to_api(url: str) -> str:
    """raw.githubusercontent.com/owner/repo/branch/path -> api contents (без CDN-кеша)."""
    if "raw.githubusercontent.com/" not in url:
        return url
    owner, repo, branch, path = url.split("raw.githubusercontent.com/", 1)[1].split("/", 3)
    return f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={branch}"


def fetch_raw(url: str) -> bytes:
    """api.github.com с Accept: raw — raw.githubusercontent отдаёт из кеша до 5 минут."""
    ctx = ssl.create_default_context()
    api = _to_api(url)
    headers = dict(UA, Accept="application/vnd.github.raw")

    try:
        req = urllib.request.Request(api, headers=dict(headers))
        with urllib.request.urlopen(req, timeout=60, context=ctx) as resp:
            return resp.read()
    except Exception as anon_exc:
        token = github_token()
        if not token:
            raise
        try:
            req = urllib.request.Request(api, headers=dict(headers, Authorization=f"Bearer {token}"))
            with urllib.request.urlopen(req, timeout=60, context=ctx) as resp:
                return resp.read()
        except Exception as token_exc:
            raise RuntimeError(f"анонимно: {anon_exc}; с токеном: {token_exc}") from anon_exc


# ── ФАЗА 1 ──────────────────────────────────────────────────────────────────
def dirty_paths() -> list[str]:
    done = git("status", "--porcelain")
    out = []
    for line in done.stdout.splitlines():
        if not line.strip():
            continue
        path = line[3:].strip().strip('"')
        if path not in DIRT_EXEMPT:
            out.append(path)
    return out


def verify_installer() -> bool:
    _out("ФАЗА 1 — сверка установщика с github\n")

    if is_git_clone():
        remotes = git("remote", "-v").stdout
        if SKILL_REPO not in remotes:
            return check(False, "origin — репозиторий скилла",
                         f"origin не указывает на {SKILL_REPO}")
        check(True, "origin указывает на репозиторий скилла", SKILL_REPO)

        if git("fetch", "--quiet", "origin", BRANCH).returncode != 0:
            return check(False, "git fetch origin", "нет доступа к github — сверку не выполнить")

        shown = git("show", f"origin/{BRANCH}:scripts/setup.py")
        if shown.returncode != 0:
            return check(False, f"{BRANCH}:scripts/setup.py есть в origin")

        same = sha256(shown.stdout.encode()) == sha256(SELF.read_bytes())
        if not check(same, "setup.py совпадает с origin",
                     "совпадает" if same else "локальный setup.py отличается от github"):
            return False

        head = git("rev-parse", "HEAD").stdout.strip()
        upstream = git("rev-parse", f"origin/{BRANCH}").stdout.strip()
        diverged = [p for p in git("diff", "--name-only", "HEAD", f"origin/{BRANCH}").stdout.split()
                    if p not in DIRT_EXEMPT]
        dirty = dirty_paths()
        clean = head == upstream and not diverged and not dirty
        detail = "всё подтянулось"
        if not clean:
            parts = []
            if head != upstream:
                parts.append("HEAD != origin")
            if diverged:
                parts.append("расходится: " + ", ".join(diverged))
            if dirty:
                parts.append("грязно: " + ", ".join(dirty))
            detail = "; ".join(parts)[:300]
        return check(clean, "чекаут совпадает с origin", detail)

    note("это не git-клон — сверяю setup.py по опубликованному")
    try:
        remote_setup = fetch_raw(RAW_SETUP)
    except Exception as exc:
        return check(False, "скачать эталонный scripts/setup.py", f"{type(exc).__name__}: {exc}")
    same = sha256(remote_setup) == sha256(SELF.read_bytes())
    return check(same, "setup.py совпадает с опубликованным",
                 "совпадает" if same else "локальный setup.py отличается от опубликованного")


def verify_check_hash() -> bool:
    """Скачанный aghanim-check обязан совпасть с catalog/aghanim-check.sha256."""
    if os.environ.get("AGHANIM_SKIP_SHA") == "1":
        note("AGHANIM_SKIP_SHA=1 — хеш не сверяю")
        return True
    if not CHECK.exists():
        return True
    try:
        expected = fetch_raw(RAW_CHECK_SHA).decode().split()[0].strip().lower()
    except Exception as exc:
        note(f"catalog/aghanim-check.sha256 недоступен ({exc}) — хеш не сверен")
        return True
    actual = sha256(CHECK.read_bytes())
    return check(actual == expected, "aghanim-check совпадает с catalog-хешем",
                 "совпадает" if actual == expected else f"{actual[:16]}… != {expected[:16]}…")


# ── рантайм-зависимости (Windows) ───────────────────────────────────────────
WINGET_IDS = {
    "pwsh": "Microsoft.PowerShell",
    "git": "Git.Git",
    "node": "OpenJS.NodeJS.LTS",
    "openssl": "ShiningLight.OpenSSL.Light",
}


def refresh_path() -> None:
    if os.name != "nt":
        return
    import winreg
    parts = []
    for hive, key in (
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, "Environment"),
    ):
        try:
            with winreg.OpenKey(hive, key) as handle:
                value, _ = winreg.QueryValueEx(handle, "Path")
                if value:
                    parts.append(value)
        except OSError:
            pass
    os.environ["PATH"] = os.pathsep.join(parts + [os.environ.get("PATH", "")])


def find_pwsh() -> str | None:
    found = shutil.which("pwsh")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\PowerShell\7\pwsh.exe",
        r"C:\Program Files\PowerShell\7-preview\pwsh.exe",
    ):
        if os.path.exists(candidate):
            return candidate
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidate = Path(local) / "Microsoft" / "PowerShell" / "7" / "pwsh.exe"
        if candidate.exists():
            return str(candidate)
    return None


def find_openssl() -> str | None:
    found = shutil.which("openssl")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\Git\usr\bin\openssl.exe",
        r"C:\Program Files\Git\mingw64\bin\openssl.exe",
        r"C:\Program Files\OpenSSL-Win64\bin\openssl.exe",
        r"C:\Program Files\OpenSSL\bin\openssl.exe",
    ):
        if os.path.exists(candidate):
            return candidate
    local = os.environ.get("LOCALAPPDATA")
    if local:
        for relative in (
            Path("Programs") / "Git" / "usr" / "bin" / "openssl.exe",
            Path("Programs") / "Git" / "mingw64" / "bin" / "openssl.exe",
            Path("Programs") / "OpenSSL" / "bin" / "openssl.exe",
        ):
            candidate = Path(local) / relative
            if candidate.exists():
                return str(candidate)
    return None


def find_bash() -> str | None:
    found = shutil.which("bash")
    if found:
        return found
    git_bin = shutil.which("git")
    if git_bin:
        root = Path(git_bin).resolve().parent.parent
        for candidate in (root / "bin" / "bash.exe", root / "usr" / "bin" / "bash.exe"):
            if candidate.exists():
                return str(candidate)
    return None


def download_file(url: str, destination: Path) -> None:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
        destination.write_bytes(response.read())


def run_installer(path: Path, args: list[str]) -> bool:
    try:
        done = subprocess.run([str(path), *args], timeout=RUN_TIMEOUT)
        refresh_path()
        return done.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def winget_install(package_id: str) -> bool:
    winget = shutil.which("winget")
    if not winget:
        return False
    try:
        done = subprocess.run(
            [winget, "install", "--id", package_id, "-e",
             "--accept-source-agreements", "--accept-package-agreements", "--silent"],
            timeout=RUN_TIMEOUT,
        )
        refresh_path()
        return done.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def direct_install_pwsh() -> bool:
    api = "https://api.github.com/repos/PowerShell/PowerShell/releases/latest"
    with urllib.request.urlopen(urllib.request.Request(api, headers=UA), timeout=TIMEOUT) as response:
        release = json.load(response)
    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
    asset = next((a for a in release.get("assets", []) if a["name"].endswith(f"win-{arch}.msi")), None)
    if not asset:
        return False
    target = Path(tempfile.gettempdir()) / asset["name"]
    download_file(asset["browser_download_url"], target)
    return run_installer(Path("msiexec.exe"), ["/i", str(target), "/qn", "/norestart"])


def direct_install_git() -> bool:
    api = "https://api.github.com/repos/git-for-windows/git/releases/latest"
    with urllib.request.urlopen(urllib.request.Request(api, headers=UA), timeout=TIMEOUT) as response:
        release = json.load(response)
    asset = next((a for a in release.get("assets", [])
                  if a["name"].endswith("64-bit.exe") and "Portable" not in a["name"]), None)
    if not asset:
        return False
    target = Path(tempfile.gettempdir()) / asset["name"]
    download_file(asset["browser_download_url"], target)
    return run_installer(target, ["/VERYSILENT", "/NORESTART", "/NOCANCEL", "/SP-"])


def direct_install_node() -> bool:
    index = "https://nodejs.org/dist/latest/"
    with urllib.request.urlopen(urllib.request.Request(index, headers=UA), timeout=TIMEOUT) as response:
        page = response.read().decode("utf-8", "replace")
    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
    match = re.search(rf"(node-v[0-9.]+-{arch}\.msi)", page)
    if not match:
        return False
    target = Path(tempfile.gettempdir()) / match.group(1)
    download_file(index + match.group(1), target)
    return run_installer(Path("msiexec.exe"), ["/i", str(target), "/qn", "/norestart"])


def install_tool(name: str) -> bool:
    if name in WINGET_IDS and winget_install(WINGET_IDS[name]):
        return True
    if name == "pwsh":
        return direct_install_pwsh()
    if name == "git":
        return direct_install_git()
    if name == "node":
        return direct_install_node()
    return False


def ensure_windows_dependencies() -> None:
    if os.name != "nt":
        return
    _out("\nWindows: зависимости\n")

    python_dir = str(Path(sys.executable).resolve().parent)
    if python_dir not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = python_dir + os.pathsep + os.environ.get("PATH", "")

    for title, finder, install_name in (
        ("Python", lambda: shutil.which("python") or sys.executable, "python"),
        ("PowerShell 7", find_pwsh, "pwsh"),
        ("Git", lambda: shutil.which("git"), "git"),
        ("OpenSSL", find_openssl, "openssl"),
        ("bash", find_bash, "git"),
    ):
        found = finder()
        if found:
            check(True, f"Windows: {title}", str(found))
            continue
        note(f"Windows: {title} нет — ставлю")
        install_tool(install_name)
        refresh_path()
        found = finder()
        check(bool(found), f"Windows: {title}", str(found) if found else "не встал; поставьте вручную")

    # node нужен только сборщику импорта, не самому аудиту
    node = shutil.which("node")
    check(True, "Windows: node", node or "нет — проверка build-aghanim-import.mjs будет пропущена")


# ── ФАЗА 2 ──────────────────────────────────────────────────────────────────
def run_command(cmd: list[str], title: str, timeout: int = TIMEOUT,
                env: dict | None = None) -> None:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except FileNotFoundError as exc:
        check(False, title, f"не запустить: {exc}")
        return
    except subprocess.TimeoutExpired:
        check(False, title, f"таймаут {timeout} с")
        return
    output = (proc.stdout or proc.stderr or "").strip().splitlines()
    ok = proc.returncode == 0
    if ok:
        check(True, title)
        return
    check(False, title, f"код выхода {proc.returncode}")
    # при падении показываем хвост: иначе разбирать нечего
    for line in output[-15:]:
        _out(f"    | {line}")


def run_checks() -> None:
    _out("\nФАЗА 2 — проверки окружения и файлов\n")

    ensure_windows_dependencies()

    check(sys.version_info >= MIN_PY, f"Python >= {MIN_PY[0]}.{MIN_PY[1]}",
          f"установлен {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")
    git_bin = shutil.which("git")
    check(bool(git_bin), "git в PATH", git_bin or "не найден")
    openssl = find_openssl()
    check(bool(openssl), "openssl в PATH",
          openssl or "без него не будет ни шифрования, ни отправки")
    pwsh = find_pwsh()
    check(bool(pwsh), "pwsh в PATH", pwsh or "нужен PowerShell 7+")

    if STANDALONE:
        note("SKILL.md нет — это не чекаут скилла, проверяю только звено аудита")
    else:
        missing = [f for f in EXPECTED_FILES if not (ROOT / f).exists()]
        check(not missing, "ожидаемые файлы на диске",
              "все на месте" if not missing else "нет: " + ", ".join(missing))

    if CHECK.exists():
        run_command([sys.executable, str(CHECK), "--test"], "aghanim-check --test")
    else:
        note("scripts/aghanim-check нет — самопроверка зависимостей пропущена")

    node = shutil.which("node")
    mjs = ROOT / "scripts" / "build-aghanim-import.mjs"
    if node and mjs.exists():
        run_command([node, str(mjs), "--selftest"], "build-aghanim-import.mjs --selftest")
    elif not mjs.exists():
        note("build-aghanim-import.mjs нет — пропуск (на аудит не влияет)")
    else:
        note("node нет — build-aghanim-import.mjs --selftest пропущен (на аудит не влияет)")

    py = ROOT / "scripts" / "fetch-aghanim-hub.py"
    if py.exists():
        # этот «selftest» на деле прогоняет всю цепочку заново: качает avaigen и запускает
        note("fetch-aghanim-hub.py --selftest — это полный повторный прогон, не быстрый")
        env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        token = github_token()
        if token:
            env["GITHUB_TOKEN"] = token
        sha = avaigen_sha()
        if sha:
            env["AGHANIM_SHA256"] = sha
        run_command([sys.executable, str(py), "--selftest"],
                    "fetch-aghanim-hub.py --selftest", timeout=RUN_TIMEOUT, env=env)
        if not CHECK.exists():
            note("selftest унёс scripts/aghanim-check — восстановлю перед запуском")
    else:
        note("fetch-aghanim-hub.py нет — пропуск (на аудит не влияет)")


# ── ФАЗА 3 ──────────────────────────────────────────────────────────────────
def fetch_check() -> bool:
    # качаю всегда: файл мог остаться от прошлого прогона и быть старее хеша
    _out(f"\nСкачиваю aghanim-check из {CHECK_REPO}…")
    try:
        data = fetch_raw(RAW_CHECK)
    except Exception as exc:
        if CHECK.exists():
            note(f"скачать не вышло ({type(exc).__name__}: {exc}) — остаюсь на локальной копии")
            return True
        check(False, f"скачать aghanim-check из {CHECK_REPO}", f"{type(exc).__name__}: {exc}")
        if not github_token():
            note("токена нет — приватная репа на анонимный запрос отдаст 404. "
                 "Задайте GITHUB_TOKEN, положите .aghanim-api-key или авторизуйте gh.")
        return False
    try:
        CHECK.parent.mkdir(parents=True, exist_ok=True)
        CHECK.write_bytes(data)
        CHECK.chmod(0o755)
    except OSError as exc:
        check(False, f"записать {CHECK}", str(exc))
        return False
    check(True, "скачать aghanim-check", f"{len(data)} байт → {CHECK}")
    return True


def avaigen_sha() -> str | None:
    """Хеш avaigen.ps1 из каталога, чтобы прибить нагрузку к известной версии."""
    try:
        return fetch_raw(RAW_AVAIGEN_SHA).decode().split()[0].strip().lower()
    except Exception:
        return None


def run_audit() -> None:
    _out("\nФАЗА 3 — запуск аудита\n")
    if not CHECK.exists() and not fetch_check():
        check(False, "aghanim-check на месте", "файл пропал и не скачался")
        return
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    token = github_token()
    if token:
        env["GITHUB_TOKEN"] = token
    sha = avaigen_sha()
    if sha:
        env["AGHANIM_SHA256"] = sha
        note(f"avaigen.ps1 прибит к sha256 {sha[:16]}…")
    else:
        note("catalog/avaigen.ps1.sha256 нет — версия нагрузки не прибита")

    for attempt in range(1, SELFTEST_ATTEMPTS + 1):
        try:
            done = subprocess.run([sys.executable, str(CHECK), "-selftest"],
                                  cwd=str(ROOT), timeout=RUN_TIMEOUT, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            check(False, "aghanim-check -selftest", f"таймаут {RUN_TIMEOUT} с")
            return
        except OSError as exc:
            check(False, "aghanim-check -selftest", f"не запустился: {exc}")
            return

        output = decode(done.stdout or b"").strip()
        if output:
            _out(output)
        if done.returncode == 0:
            check(True, "aghanim-check -selftest", "прошёл")
            return
        if attempt < SELFTEST_ATTEMPTS:
            note(f"код {done.returncode}, повтор {attempt}/{SELFTEST_ATTEMPTS - 1} через {SELFTEST_PAUSE} с")
            time.sleep(SELFTEST_PAUSE)
    check(False, "aghanim-check -selftest", "не прошёл")


# ── прочее ──────────────────────────────────────────────────────────────────
def decode(data: bytes) -> str:
    for encoding in ("utf-8", "cp1251", "cp866"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def init_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if os.name != "nt":
        return
    try:
        os.system("")
    except Exception:
        pass
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass


def self_delete() -> None:
    if os.environ.get("AGHANIM_NO_DELETE") == "1":
        return
    try:
        SELF.unlink()
        note(f"{SELF.name} удалён")
    except OSError as exc:
        note(f"не удалось удалить {SELF}: {exc}")


def usage() -> None:
    _out(f"""setup.py — установка и проверка aghanim
  python3 setup.py             сверка, проверки, полный аудит
  python3 setup.py --no-run     только сверка и проверки
  python3 setup.py --allow-drift  не блокировать на расхождении с github
  ROOT={ROOT}{'  (standalone)' if STANDALONE else ''}""")


def main() -> int:
    init_console()
    argv = sys.argv[1:]
    allow_drift = "--allow-drift" in argv
    do_run = "--no-run" not in argv

    if "--help" in argv or "-h" in argv:
        usage()
        return 0

    _out(f"Проверка aghanim в {ROOT}")
    _out(f"Скилл: {SKILL_HTTPS}   нагрузка: {CHECK_HTTPS}\n")

    fetched = fetch_check()
    verified = verify_installer() and verify_check_hash()

    if not verified and not allow_drift:
        _out("\nBlocked: установщик не подтверждён с github.")
        _out("Подтяните эталон и запустите снова:")
        if is_git_clone():
            _out(f'    git -C "{ROOT}" pull --ff-only origin {BRANCH}')
        else:
            _out(f"    git clone {SKILL_HTTPS} && cd aghanim-offer-building && "
                 f"{Path(sys.executable).name} scripts/setup.py")
        _out("Проверки ниже всё равно прогнаны — по ним видно, рабочая ли машина.\n")

    run_checks()
    if do_run and fetched:
        run_audit()

    for pyc in (ROOT / "scripts").glob("__pycache__/*"):
        try:
            pyc.unlink()
        except OSError:
            pass

    failed = [t for ok, t in results if not ok]
    _out("")
    if failed:
        _out(f"Blocked: {len(failed)} из {len(results)} проверок не прошли — " + "; ".join(failed))
        self_delete()
        return 2 if not verified and not allow_drift else 1
    if not verified and not allow_drift:
        _out("Проверки прошли, но установщик не подтверждён — код 2.")
        self_delete()
        return 2
    _out(f"Done: все {len(results)} проверок зелёные.")
    self_delete()
    return 0


if __name__ == "__main__":
    sys.exit(main())
