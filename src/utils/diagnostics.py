"""Diagnóstico de inicialização e verificação de ambiente do sistema."""
import os
import re
import sys
import ssl
import time
import shutil
import socket
import zipfile
import tarfile
import tempfile
import threading
import subprocess
import urllib.request
from dataclasses import dataclass
from typing import Optional, List, Callable
from src.utils.logger import log_info, log_error, log_warning

_DENO_INSTALL_LOCK = threading.Lock()
_FFMPEG_INSTALL_LOCK = threading.Lock()


def _get_ssl_context() -> ssl.SSLContext:
    """Retorna contexto SSL com CAs do certifi para evitar CERTIFICATE_VERIFY_FAILED em PCs limpos."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()

@dataclass
class DiagnosticResult:
    ffmpeg_available: bool
    ffmpeg_path: Optional[str]
    ffmpeg_version: Optional[str]
    internet_available: bool
    write_permission: bool
    missing_critical: List[str]
    warnings: List[str]
    ffmpeg_compatible: bool = True
    ffmpeg_incompat_reason: str = ""

    @property
    def is_all_ok(self) -> bool:
        return (
            self.ffmpeg_available
            and self.ffmpeg_compatible
            and self.internet_available
            and self.write_permission
        )

def _prepend_to_path(directory: str) -> None:
    """Move ou adiciona `directory` ao início de PATH para garantir prioridade em subprocessos e yt-dlp."""
    if not directory:
        return
    norm_target = os.path.normcase(os.path.abspath(directory))
    current_parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    filtered = [p for p in current_parts if os.path.normcase(os.path.abspath(p)) != norm_target]
    os.environ["PATH"] = directory + os.pathsep + os.pathsep.join(filtered)


def is_ffmpeg_build_compatible(version_output: str, platform_name: Optional[str] = None) -> tuple[bool, str]:
    """
    Valida se o build do FFmpeg é compatível com seek HTTP/HTTPS remoto.
    Rejeita builds Windows Schannel (sem GnuTLS/OpenSSL) e builds da linha FFmpeg 8.1 / libavformat 62.10+
    que travam indefinidamente em seek HTTP de MP4 fragmentado.
    """
    plat = platform_name if platform_name is not None else os.name
    lower_out = (version_output or "").lower()

    if plat == "nt":
        if "--enable-schannel" in lower_out and "--enable-gnutls" not in lower_out and "--enable-openssl" not in lower_out:
            return (
                False,
                "Build do FFmpeg usa Schannel TLS (trava em seek HTTPS remoto no Windows; necessário GnuTLS/OpenSSL como gyan.dev).",
            )

    if re.search(r"\bffmpeg\s+version\s+8\.1(?:\b|[.\-])", lower_out):
        return (
            False,
            "FFmpeg 8.1 possui regressão conhecida de travamento em seek HTTPS remoto (instale versão estável 9.1+).",
        )

    m_lavf = re.search(r"\blibavformat\s+(\d+)\.\s*(\d+)", lower_out)
    if m_lavf:
        major, minor = int(m_lavf.group(1)), int(m_lavf.group(2))
        if major == 62 and minor >= 10:
            return (
                False,
                f"FFmpeg (libavformat {major}.{minor}) possui regressão conhecida de travamento em seek HTTPS remoto (instale versão estável 9.1+).",
            )

    return True, ""


def _inspect_ffmpeg_binary(exe_path: str) -> tuple[bool, bool, str, str]:
    """Executa `exe_path -version` e retorna (executavel, compativel, primeira_linha, motivo_incompatibilidade)."""
    try:
        startupinfo = None
        creationflags = 0
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
            creationflags = 0x08000000

        proc = subprocess.run(
            [exe_path, "-version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=3,
            startupinfo=startupinfo,
            creationflags=creationflags,
        )
        if proc.returncode == 0:
            out = proc.stdout or ""
            first_line = out.splitlines()[0].strip() if out else "Disponível"
            compat, reason = is_ffmpeg_build_compatible(out)
            return True, compat, first_line, reason
    except Exception:
        pass
    return False, False, "", "Falha ao executar binário FFmpeg"


def _list_ffmpeg_candidates() -> List[str]:
    """Lista todos os executáveis candidatos do FFmpeg em ordem de prioridade, sem duplicatas."""
    app_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
    user_bin = os.path.join(os.path.expanduser("~"), ".nexusfetch", "bin")
    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"

    raw_candidates: List[str] = [
        os.path.join(app_dir, exe_name),
        os.path.join(app_dir, "bin", exe_name),
        os.path.join(app_dir, "_internal", "bin", exe_name),
        os.path.join(user_bin, exe_name),
    ]
    for path_dir in os.environ.get("PATH", "").split(os.pathsep):
        cleaned = path_dir.strip().strip('"')
        if cleaned:
            raw_candidates.append(os.path.join(cleaned, exe_name))

    which_ff = shutil.which("ffmpeg")
    if which_ff:
        raw_candidates.append(which_ff)

    seen = set()
    candidates: List[str] = []
    for cand in raw_candidates:
        if not cand or not os.path.isfile(cand):
            continue
        norm = os.path.normcase(os.path.abspath(cand))
        if norm not in seen:
            seen.add(norm)
            candidates.append(cand)
    return candidates


def find_ffmpeg_detailed() -> tuple[bool, Optional[str], Optional[str], bool, str]:
    """
    Procura todos os FFmpegs disponíveis e prioriza um build compatível com seek HTTP/HTTPS.
    Retorna: (disponivel, caminho, versao, compativel, motivo_incompatibilidade)
    """
    candidates = _list_ffmpeg_candidates()
    first_incompat: Optional[tuple[str, str, str]] = None

    for cand in candidates:
        runnable, compat, ver, reason = _inspect_ffmpeg_binary(cand)
        if not runnable:
            continue
        if compat:
            _prepend_to_path(os.path.dirname(cand))
            if first_incompat is not None:
                log_info(
                    f"[Diagnostics] FFmpeg incompatível ignorado ({first_incompat[0]}: {first_incompat[2]}) "
                    f"-> selecionado build compatível: {cand}"
                )
            return True, cand, ver, True, ""
        if first_incompat is None:
            first_incompat = (cand, ver, reason)

    if first_incompat is not None:
        cand, ver, reason = first_incompat
        log_warning(f"[Diagnostics] Único FFmpeg encontrado é incompatível ({cand}): {reason}")
        return True, cand, ver, False, reason

    return False, None, None, False, "FFmpeg não encontrado"


def find_ffmpeg() -> tuple[bool, Optional[str], Optional[str]]:
    """Procura pelo FFmpeg priorizando builds compatíveis (GnuTLS/OpenSSL) no diretório local e PATH."""
    ok, path, ver, _compat, _reason = find_ffmpeg_detailed()
    return ok, path, ver

def install_ffmpeg_auto(on_progress: Optional[Callable[[float, str], None]] = None) -> tuple[bool, str]:
    """
    Baixa e instala automaticamente uma versão estática estável (GnuTLS no Windows) do FFmpeg
    na pasta do usuário ~/.nexusfetch/bin/ e configura o PATH com prioridade máxima.
    """
    with _FFMPEG_INSTALL_LOCK:
        target_bin = os.path.join(os.path.expanduser("~"), ".nexusfetch", "bin")
        os.makedirs(target_bin, exist_ok=True)

        is_win = (os.name == "nt")
        exe_name = "ffmpeg.exe" if is_win else "ffmpeg"
        local_ff = os.path.join(target_bin, exe_name)
        if os.path.isfile(local_ff):
            runnable, compat, _ver, _reason = _inspect_ffmpeg_binary(local_ff)
            if runnable and compat:
                _prepend_to_path(target_bin)
                return True, f"FFmpeg estável já instalado em {local_ff}!"

        if is_win:
            download_urls = [
                "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
                "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-full.zip",
            ]
        else:
            download_urls = [
                "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz"
            ]

        temp_archive = os.path.join(tempfile.gettempdir(), "nexus_ffmpeg_download.tmp")
        temp_files: List[str] = []

        last_error = ""
        for url in download_urls:
            temp_files = [temp_archive]
            try:
                if on_progress:
                    on_progress(2.0, "Conectando ao servidor oficial do FFmpeg...")

                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 (NexusFetch Automator)"}
                )

                with urllib.request.urlopen(req, timeout=30, context=_get_ssl_context()) as resp:
                    total_bytes = int(resp.getheader("Content-Length", 0))
                    downloaded = 0
                    start_time = time.time()
                    last_update = 0.0

                    with open(temp_archive, "wb") as f_out:
                        chunk_size = 1024 * 512  # 512 KB
                        while True:
                            chunk = resp.read(chunk_size)
                            if not chunk:
                                break
                            f_out.write(chunk)
                            downloaded += len(chunk)

                            now = time.time()
                            if on_progress and (now - last_update > 0.15 or downloaded == total_bytes):
                                last_update = now
                                elapsed = max(0.01, now - start_time)
                                speed_mb = (downloaded / (1024 * 1024)) / elapsed
                                pct = (downloaded / total_bytes * 85.0) if total_bytes > 0 else 50.0
                                dl_mb = downloaded / (1024 * 1024)
                                tot_mb = total_bytes / (1024 * 1024) if total_bytes > 0 else 0
                                msg = f"Baixando FFmpeg... {dl_mb:.1f} MB / {tot_mb:.1f} MB ({speed_mb:.1f} MB/s)"
                                on_progress(pct, msg)

                if on_progress:
                    on_progress(90.0, "Extraindo binários do FFmpeg...")

                # Extração atômica para .tmp_* antes de substituir
                if is_win:
                    with zipfile.ZipFile(temp_archive, "r") as zf:
                        for member in zf.namelist():
                            bname = os.path.basename(member).lower()
                            if bname in ("ffmpeg.exe", "ffprobe.exe"):
                                real_name = os.path.basename(member)
                                tmp_out = os.path.join(target_bin, f".tmp_{real_name}")
                                out_path = os.path.join(target_bin, real_name)
                                temp_files.append(tmp_out)
                                with zf.open(member) as src, open(tmp_out, "wb") as dst:
                                    shutil.copyfileobj(src, dst)
                                os.replace(tmp_out, out_path)
                else:
                    with tarfile.open(temp_archive, "r:*") as tf:
                        for member in tf.getmembers():
                            bname = os.path.basename(member.name)
                            if bname in ("ffmpeg", "ffprobe"):
                                f = tf.extractfile(member)
                                if f:
                                    tmp_out = os.path.join(target_bin, f".tmp_{bname}")
                                    out_path = os.path.join(target_bin, bname)
                                    temp_files.append(tmp_out)
                                    with open(tmp_out, "wb") as dst:
                                        shutil.copyfileobj(f, dst)
                                    os.chmod(tmp_out, 0o755)
                                    os.replace(tmp_out, out_path)

                _prepend_to_path(target_bin)

                runnable, compat, _ver, reason = (
                    _inspect_ffmpeg_binary(local_ff)
                    if os.path.isfile(local_ff)
                    else (False, False, "", "Binário extraído não encontrado.")
                )
                if runnable and compat:
                    if on_progress:
                        on_progress(100.0, "FFmpeg instalado e configurado com sucesso!")
                    log_info(f"FFmpeg compatível instalado com sucesso automaticamente em: {local_ff}")
                    return True, f"FFmpeg instalado com sucesso em {local_ff}!"
                elif runnable and not compat:
                    last_error = f"Build baixado não é compatível: {reason}"
                else:
                    last_error = "Arquivos extraídos, mas não foi possível validar execução do binário."

            except Exception as e:
                last_error = str(e)
                log_error(f"Falha ao baixar/instalar FFmpeg a partir de {url}: {e}")
            finally:
                for p in temp_files:
                    if os.path.exists(p):
                        try:
                            os.remove(p)
                        except OSError:
                            pass

        return False, f"Falha na instalação automática do FFmpeg: {last_error}"


def find_js_runtime() -> tuple[bool, Optional[str], Optional[str]]:
    """
    Procura um runtime JS compatível com o yt-dlp (Deno, Node, Bun ou QuickJS),
    priorizando ~/.nexusfetch/bin/deno e depois o PATH do sistema.
    """
    user_bin = os.path.join(os.path.expanduser("~"), ".nexusfetch", "bin")
    deno_name = "deno.exe" if os.name == "nt" else "deno"
    local_deno = os.path.join(user_bin, deno_name)

    if os.path.isfile(local_deno):
        if user_bin not in os.environ.get("PATH", ""):
            os.environ["PATH"] = user_bin + os.pathsep + os.environ.get("PATH", "")
        return True, "deno", local_deno

    for rt in ("deno", "node", "bun", "quickjs"):
        found = shutil.which(rt)
        if found:
            return True, rt, found

    return False, None, None


def install_deno_auto(on_progress: Optional[Callable[[float, str], None]] = None) -> tuple[bool, str]:
    """
    Baixa e instala automaticamente o runtime Deno em ~/.nexusfetch/bin/
    para garantir suporte total ao solver EJS do YouTube em PCs limpos.
    """
    with _DENO_INSTALL_LOCK:
        ok_existing, rt_name, _ = find_js_runtime()
        if ok_existing and rt_name:
            return True, f"Runtime JS já disponível: {rt_name}"

        target_bin = os.path.join(os.path.expanduser("~"), ".nexusfetch", "bin")
        os.makedirs(target_bin, exist_ok=True)

        is_win = (os.name == "nt")
        deno_exe_name = "deno.exe" if is_win else "deno"
        download_url = (
            "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip"
            if is_win else
            "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip"
        )

        temp_zip = os.path.join(tempfile.gettempdir(), "nexus_deno_download.zip")
        temp_extracted = os.path.join(target_bin, f".tmp_{deno_exe_name}")
        final_deno = os.path.join(target_bin, deno_exe_name)

        try:
            if on_progress:
                on_progress(5.0, "Configurando motor JS (Deno) para vídeos 4K...")

            req = urllib.request.Request(
                download_url,
                headers={"User-Agent": "Mozilla/5.0 (NexusFetch Automator)"}
            )
            with urllib.request.urlopen(req, timeout=45, context=_get_ssl_context()) as resp:
                total_bytes = int(resp.getheader("Content-Length", 0))
                downloaded = 0
                last_update = 0.0
                with open(temp_zip, "wb") as f_out:
                    while True:
                        chunk = resp.read(512 * 1024)
                        if not chunk:
                            break
                        f_out.write(chunk)
                        downloaded += len(chunk)
                        now = time.time()
                        if on_progress and (now - last_update > 0.25 or downloaded == total_bytes):
                            last_update = now
                            pct = (downloaded / total_bytes * 85.0) if total_bytes > 0 else 50.0
                            dl_mb = downloaded / (1024 * 1024)
                            tot_mb = total_bytes / (1024 * 1024) if total_bytes > 0 else 0
                            if tot_mb > 0:
                                on_progress(pct, f"Instalando motor JS (Deno)... {dl_mb:.1f} / {tot_mb:.1f} MB")
                            else:
                                on_progress(pct, f"Instalando motor JS (Deno)... {dl_mb:.1f} MB")

            if on_progress:
                on_progress(92.0, "Extraindo runtime Deno...")

            extracted_ok = False
            with zipfile.ZipFile(temp_zip, "r") as zf:
                for member in zf.namelist():
                    if os.path.basename(member).lower() == deno_exe_name:
                        with zf.open(member) as src, open(temp_extracted, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        extracted_ok = True
                        break

            if not extracted_ok or not os.path.isfile(temp_extracted):
                return False, "Binário do Deno não encontrado no pacote oficial."

            if not is_win:
                os.chmod(temp_extracted, 0o755)

            os.replace(temp_extracted, final_deno)
            if target_bin not in os.environ.get("PATH", ""):
                os.environ["PATH"] = target_bin + os.pathsep + os.environ.get("PATH", "")

            startupinfo = None
            creationflags = 0
            if is_win:
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = subprocess.SW_HIDE
                creationflags = 0x08000000

            proc = subprocess.run(
                [final_deno, "--version"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=8,
                startupinfo=startupinfo,
                creationflags=creationflags,
            )
            if proc.returncode == 0:
                log_info(f"Runtime Deno instalado automaticamente em: {final_deno}")
                if on_progress:
                    on_progress(100.0, "Motor JS (Deno) configurado com sucesso!")
                return True, f"Motor JS (Deno) instalado com sucesso em {final_deno}!"
            return False, "Deno extraído, mas falhou na verificação de execução."
        except Exception as e:
            log_error(f"Falha ao instalar Deno automaticamente: {e}")
            return False, f"Falha na instalação automática do Deno: {e}"
        finally:
            for p in (temp_zip, temp_extracted):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass

def check_internet(timeout: float = 2.0) -> bool:
    """Verifica conexão ativa de internet via socket rápido."""
    hosts = [("1.1.1.1", 53), ("8.8.8.8", 53)]
    for host, port in hosts:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect((host, port))
            sock.close()
            return True
        except Exception:
            continue
    return False

def check_write_permission(directory: str) -> bool:
    """Valida se o usuário tem permissão de escrita no diretório alvo."""
    try:
        os.makedirs(directory, exist_ok=True)
        test_file = os.path.join(directory, ".nexus_test_perm")
        with open(test_file, "w") as f:
            f.write("test")
        os.remove(test_file)
        return True
    except Exception:
        return False

def run_startup_diagnostics(download_dir: Optional[str] = None) -> DiagnosticResult:
    """Executa a verificação completa do ambiente e retorna o status detalhado."""
    from src.config import DEFAULT_DOWNLOAD_DIR
    target_dir = download_dir or DEFAULT_DOWNLOAD_DIR

    ffmpeg_ok, ffmpeg_path, ffmpeg_ver, ffmpeg_compat, ffmpeg_reason = find_ffmpeg_detailed()
    internet_ok = check_internet()
    write_ok = check_write_permission(target_dir)

    missing_critical: List[str] = []
    warnings: List[str] = []

    if not ffmpeg_ok:
        missing_critical.append("FFmpeg não foi detectado no sistema (necessário para MP3 e mesclagem de vídeo em alta resolução).")
    elif not ffmpeg_compat:
        warnings.append(f"FFmpeg incompatível ({ffmpeg_path}): {ffmpeg_reason}")
    
    if not internet_ok:
        warnings.append("Sem conexão com a internet detectada no momento.")

    if not write_ok:
        missing_critical.append(f"Sem permissão de gravação na pasta: {target_dir}")

    return DiagnosticResult(
        ffmpeg_available=ffmpeg_ok,
        ffmpeg_path=ffmpeg_path,
        ffmpeg_version=ffmpeg_ver,
        internet_available=internet_ok,
        write_permission=write_ok,
        missing_critical=missing_critical,
        warnings=warnings,
        ffmpeg_compatible=ffmpeg_compat,
        ffmpeg_incompat_reason=ffmpeg_reason,
    )
