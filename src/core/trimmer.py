"""Motor de Recorte Rápido (Trim / Clip) para Links Remotos (YouTube/X/Instagram) e Arquivos Locais via FFmpeg."""
import math
import os
import re
import sys
import time
import threading
import subprocess
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from src.core.converter import (
    MediaFileInfo,
    get_ffmpeg_executable,
    probe_media_file,
    is_encoder_available,
)
from src.utils.helpers import format_duration, sanitize_filename, ensure_directory, get_ytdlp_js_opts
from src.utils.logger import log_info, log_error, log_warning
from src.utils.validators import detect_platform, clean_url


# Modos de corte suportados
TRIM_MODE_FAST = "fast"        # Stream copy (-c copy) — instantâneo, sem perda
TRIM_MODE_PRECISE = "precise"  # Re-encode (GPU/CPU) — precisão exata de quadro

# Qualidades disponíveis para links remotos
REMOTE_QUALITY_OPTIONS: List[Tuple[str, Optional[int]]] = [
    ("Melhor Disponível", None),
    ("4K (2160p)", 2160),
    ("2K (1440p)", 1440),
    ("1080p (Full HD)", 1080),
    ("720p (HD)", 720),
    ("480p (SD)", 480),
]


@dataclass
class TrimSourceInfo:
    """Metadados normalizados da fonte a recortar (link remoto ou arquivo local)."""
    source_type: str  # "url" ou "file"
    source: str       # URL limpa ou caminho absoluto do arquivo
    title: str
    duration_sec: float
    is_video: bool = True
    uploader: str = ""
    platform: str = ""
    file_ext: str = ".mp4"
    error: Optional[str] = None


def parse_timestamp(value: str) -> Optional[float]:
    """
    Converte strings de tempo em segundos (float).
    Aceita formatos: 'HH:MM:SS', 'MM:SS', 'SS' (com ou sem decimais '.5').
    Retorna None se inválido ou negativo.
    """
    if value is None:
        return None
    raw = str(value).strip().replace(",", ".")
    if not raw:
        return None

    parts = raw.split(":")
    if len(parts) > 3:
        return None

    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None

    if any(n < 0 for n in nums):
        return None

    if len(parts) == 1:
        return nums[0]
    if len(parts) == 2:
        mins, secs = nums
        if secs >= 60.0:
            return None
        return mins * 60.0 + secs
    hours, mins, secs = nums
    if mins >= 60.0 or secs >= 60.0:
        return None
    return hours * 3600.0 + mins * 60.0 + secs


def format_timestamp_hms(seconds: float) -> str:
    """Formata segundos em 'HH:MM:SS'."""
    total = max(0, int(round(seconds)))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def format_timestamp_slug(seconds: float) -> str:
    """Formata segundos em slug seguro para nome de arquivo (ex.: '01h02m05s' ou '02m00s')."""
    total = max(0, int(round(seconds)))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h:02d}h{m:02d}m{s:02d}s"
    return f"{m:02d}m{s:02d}s"


def validate_trim_range(
    start_sec: Optional[float],
    end_sec: Optional[float],
    total_duration: float = 0.0,
) -> Tuple[bool, str]:
    """Valida o intervalo [start_sec, end_sec] antes de disparar qualquer processo."""
    if start_sec is None:
        return False, "Tempo inicial inválido. Use HH:MM:SS ou MM:SS (ex.: 00:00:00)."
    if end_sec is None:
        return False, "Tempo final inválido. Use HH:MM:SS ou MM:SS (ex.: 00:02:00)."
    if start_sec < 0:
        return False, "O tempo inicial não pode ser negativo."
    if end_sec <= start_sec:
        return False, "O tempo final deve ser maior que o tempo inicial."
    if total_duration > 0 and start_sec >= total_duration:
        return False, f"O tempo inicial ultrapassa a duração total ({format_timestamp_hms(total_duration)})."
    if total_duration > 0 and end_sec > total_duration + 1.0:
        return False, f"O tempo final ({format_timestamp_hms(end_sec)}) ultrapassa a duração total ({format_timestamp_hms(total_duration)})."
    return True, ""


def _pick_hardware_or_cpu_video_args(ffmpeg_exe: str) -> Tuple[List[str], str]:
    """Retorna argumentos de encoder de vídeo (GPU prioritária ou CPU fast) para fallback."""
    if is_encoder_available("h264_nvenc"):
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "22", "-pix_fmt", "yuv420p"], "GPU NVIDIA"
    if is_encoder_available("h264_qsv"):
        return ["-c:v", "h264_qsv", "-preset", "fast", "-global_quality", "22", "-pix_fmt", "yuv420p"], "GPU Intel"
    if is_encoder_available("h264_amf"):
        return ["-c:v", "h264_amf", "-quality", "balanced", "-pix_fmt", "yuv420p"], "GPU AMD"
    return ["-c:v", "libx264", "-preset", "fast", "-crf", "20", "-threads", "0", "-pix_fmt", "yuv420p"], "CPU"


def _format_ffmpeg_headers(headers: Optional[Dict[str, str]]) -> Optional[str]:
    """Serializa cabeçalhos HTTP do yt-dlp no formato CRLF esperado por `-headers` do FFmpeg."""
    if not headers:
        return None
    lines = []
    for key, val in headers.items():
        k = str(key).replace("\r", "").replace("\n", "").strip()
        v = str(val).replace("\r", "").replace("\n", "").strip()
        if k and v:
            lines.append(f"{k}: {v}")
    if not lines:
        return None
    return "\r\n".join(lines) + "\r\n"


def _build_remote_format_selector(audio_only: bool = False, max_height: Optional[int] = None) -> str:
    """
    Constrói seletor de formato do yt-dlp priorizando sempre `protocol=https` (streams HTTP diretos
    com suporte a Range Requests), evitando manifestos HLS/m3u8 que falham em cortes longos.
    """
    if audio_only:
        return "bestaudio[protocol=https][ext=m4a]/bestaudio[protocol=https]/bestaudio[ext=m4a]/bestaudio/best"
    if max_height is None:
        return (
            "bestvideo[protocol=https]+bestaudio[protocol=https][ext=m4a]/"
            "bestvideo[protocol=https]+bestaudio[protocol=https]/"
            "bestvideo+bestaudio[ext=m4a]/bestvideo+bestaudio/best"
        )
    if max_height > 1080:
        return (
            f"bestvideo[protocol=https][height<={max_height}]+bestaudio[protocol=https][ext=m4a]/"
            f"bestvideo[protocol=https][height<={max_height}]+bestaudio[protocol=https]/"
            f"bestvideo[height<={max_height}]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={max_height}]+bestaudio/"
            f"best[height<={max_height}]/best"
        )
    return (
        f"bestvideo[protocol=https][vcodec^=avc1][height<={max_height}]+bestaudio[protocol=https][ext=m4a]/"
        f"bestvideo[protocol=https][ext=mp4][height<={max_height}]+bestaudio[protocol=https][ext=m4a]/"
        f"bestvideo[protocol=https][height<={max_height}]+bestaudio[protocol=https]/"
        f"bestvideo[vcodec^=avc1][height<={max_height}]+bestaudio[ext=m4a]/"
        f"bestvideo[ext=mp4][height<={max_height}]+bestaudio[ext=m4a]/"
        f"bestvideo[height<={max_height}]+bestaudio/"
        f"best[height<={max_height}]/best"
    )


class _YtdlpTrimmerLogger:
    """Encaminha avisos e erros do yt-dlp durante o recorte para o arquivo nexus_debug.log."""

    def debug(self, msg: str):
        pass

    def warning(self, msg: str):
        if msg:
            log_warning(f"[Trimmer][yt-dlp] {msg}")

    def error(self, msg: str):
        if msg:
            log_error(f"[Trimmer][yt-dlp] {msg}")


def _resolve_remote_streams(
    url: str,
    audio_only: bool = False,
    max_height: Optional[int] = None,
    player_clients: Optional[List[str]] = None,
) -> Tuple[Optional[str], Optional[str], Optional[Dict[str, str]], Optional[Dict[str, str]], Dict, List[Tuple], float]:
    """
    Usa yt-dlp (sem baixar nada!) para resolver as URLs diretas de stream de vídeo e áudio.
    Prioriza streams HTTPS diretos para permitir seek remoto instantâneo.
    Retorna: (video_url, audio_url, video_headers, audio_headers, raw_info, fmt_summary, available_at)
    """
    import yt_dlp

    fmt = _build_remote_format_selector(audio_only=audio_only, max_height=max_height)

    ydl_opts = {
        "quiet": True,
        "no_warnings": False,
        "noplaylist": True,
        "skip_download": True,
        "format": fmt,
        "logger": _YtdlpTrimmerLogger(),
        "socket_timeout": 15,
    }
    ydl_opts.update(get_ytdlp_js_opts())
    if player_clients:
        ydl_opts["extractor_args"] = {"youtube": {"player_client": list(player_clients)}}

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            raise RuntimeError("Não foi possível obter informações do link.")

        if "entries" in info and info["entries"]:
            info = info["entries"][0]

        requested = info.get("requested_formats")
        headers = info.get("http_headers")
        req_list = requested if requested else [info]
        fmt_summary = [
            (f.get("format_id"), f.get("height"), f.get("protocol"))
            for f in req_list
        ]
        available_at = float(
            max([info.get("available_at") or 0] + [f.get("available_at") or 0 for f in req_list])
        )

        if audio_only:
            if requested:
                audio_fmt = next((f for f in requested if f.get("acodec") != "none"), requested[-1])
                a_hdr = audio_fmt.get("http_headers") or headers
                return None, audio_fmt.get("url"), None, a_hdr, info, fmt_summary, available_at
            return None, info.get("url"), None, headers, info, fmt_summary, available_at

        if requested and len(requested) >= 2:
            v_fmt = next((f for f in requested if f.get("vcodec") not in (None, "none")), requested[0])
            a_fmt = next((f for f in requested if f.get("acodec") not in (None, "none") and f is not v_fmt), requested[1])
            v_hdr = v_fmt.get("http_headers") or headers
            a_hdr = a_fmt.get("http_headers") or headers
            return v_fmt.get("url"), a_fmt.get("url"), v_hdr, a_hdr, info, fmt_summary, available_at

        # Stream único (muxed — vídeo + áudio juntos)
        return info.get("url"), None, headers, headers, info, fmt_summary, available_at


def analyze_trim_source(source: str) -> TrimSourceInfo:
    """Analisa rapidamente um link remoto ou arquivo local para preencher título e duração."""
    cleaned = (source or "").strip()
    if not cleaned:
        return TrimSourceInfo("file", "", "", 0.0, error="Informe um link ou selecione um arquivo.")

    # Arquivo local
    if os.path.isfile(cleaned):
        info: Optional[MediaFileInfo] = probe_media_file(cleaned)
        if not info:
            return TrimSourceInfo("file", cleaned, os.path.basename(cleaned), 0.0, error="Arquivo de mídia inválido ou não suportado.")
        return TrimSourceInfo(
            source_type="file",
            source=cleaned,
            title=os.path.splitext(info.name)[0],
            duration_sec=float(info.duration_sec or 0.0),
            is_video=info.is_video,
            uploader="Arquivo Local",
            platform="local",
            file_ext=info.ext or (".mp4" if info.is_video else ".mp3"),
        )

    # Link remoto
    cleaned_url = clean_url(cleaned)
    platform = detect_platform(cleaned_url)
    if not platform:
        return TrimSourceInfo(
            "url",
            cleaned_url,
            "",
            0.0,
            error="Link inválido ou plataforma não suportada (use YouTube, Twitter/X ou Instagram).",
        )

    try:
        import yt_dlp
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": True,
            "socket_timeout": 15,
        }
        ydl_opts.update(get_ytdlp_js_opts())
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(cleaned_url, download=False)
            if not info:
                return TrimSourceInfo("url", cleaned_url, "", 0.0, error="Não foi possível ler metadados do link.")
            if "entries" in info and info["entries"]:
                info = info["entries"][0]

            duration = float(info.get("duration") or 0.0)
            title = str(info.get("title") or "Video")
            uploader = str(info.get("uploader") or info.get("channel") or "")
            return TrimSourceInfo(
                source_type="url",
                source=cleaned_url,
                title=title,
                duration_sec=duration,
                is_video=True,
                uploader=uploader,
                platform=platform,
                file_ext=".mp4",
            )
    except Exception as e:
        log_error(f"[Trimmer] Falha ao analisar link {cleaned}", e)
        return TrimSourceInfo("url", cleaned, "", 0.0, error=f"Falha ao analisar link: {str(e)[:120]}")


def build_local_trim_command(
    ffmpeg_exe: str,
    input_path: str,
    output_path: str,
    start_sec: float,
    duration_sec: float,
    audio_only: bool = False,
    mode: str = TRIM_MODE_FAST,
) -> Tuple[List[str], str]:
    """
    Constrói o comando FFmpeg otimizado para corte de arquivo local.
    Usa `-ss` ANTES de `-i` (input seeking) para pular instantaneamente para o trecho.
    """
    cmd: List[str] = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-ss", f"{start_sec:.3f}",
        "-i", input_path,
        "-t", f"{duration_sec:.3f}",
    ]

    engine_label = "Instantâneo"
    if audio_only:
        ext = os.path.splitext(output_path)[1].lower()
        if ext == ".mp3":
            cmd += ["-vn", "-c:a", "libmp3lame", "-b:a", "320k"]
        else:
            cmd += ["-vn", "-c:a", "copy"]
        engine_label = "Áudio"
    elif mode == TRIM_MODE_FAST:
        cmd += ["-c", "copy", "-avoid_negative_ts", "make_zero"]
        if output_path.lower().endswith(".mp4"):
            cmd += ["-movflags", "+faststart"]
    else:
        v_args, hw_label = _pick_hardware_or_cpu_video_args(ffmpeg_exe)
        cmd += v_args + ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
        engine_label = f"Preciso ({hw_label})"

    cmd.append(output_path)
    return cmd, engine_label


def build_remote_trim_command(
    ffmpeg_exe: str,
    video_url: Optional[str],
    audio_url: Optional[str],
    output_path: str,
    start_sec: float,
    duration_sec: float,
    headers: Optional[Dict[str, str]] = None,
    audio_only: bool = False,
    mode: str = TRIM_MODE_FAST,
    audio_headers: Optional[Dict[str, str]] = None,
) -> Tuple[List[str], str]:
    """
    Constrói o comando FFmpeg com HTTP Range Seeking (`-ss` ANTES de cada `-i`).
    Baixa EXCLUSIVAMENTE o trecho [start_sec, start_sec + duration_sec], nunca o vídeo completo.
    """
    cmd: List[str] = [ffmpeg_exe, "-y", "-hide_banner"]
    v_hdr_str = _format_ffmpeg_headers(headers)
    a_hdr_str = _format_ffmpeg_headers(audio_headers or headers)

    def _add_remote_input(stream_url: str, hdr_str: Optional[str]):
        cmd.extend([
            "-rw_timeout", "20000000",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
        ])
        if hdr_str:
            cmd.extend(["-headers", hdr_str])
        cmd.extend([
            "-ss", f"{start_sec:.3f}",
            "-t", f"{duration_sec:.3f}",
            "-i", stream_url,
        ])

    engine_label = "Stream Copy"
    if audio_only:
        target_url = audio_url or video_url
        if not target_url:
            raise ValueError("Nenhuma URL de stream de áudio disponível.")
        _add_remote_input(target_url, a_hdr_str)
        cmd += ["-vn", "-c:a", "libmp3lame", "-b:a", "320k"]
        engine_label = "Áudio Direto"
    else:
        if not video_url:
            raise ValueError("Nenhuma URL de stream de vídeo disponível.")
        _add_remote_input(video_url, v_hdr_str)
        if audio_url:
            _add_remote_input(audio_url, a_hdr_str)
            cmd += ["-map", "0:v:0", "-map", "1:a:0"]

        if mode == TRIM_MODE_FAST:
            cmd += ["-c", "copy", "-avoid_negative_ts", "make_zero"]
            if output_path.lower().endswith(".mp4"):
                cmd += ["-movflags", "+faststart"]
        else:
            v_args, hw_label = _pick_hardware_or_cpu_video_args(ffmpeg_exe)
            cmd += v_args + ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
            engine_label = f"Preciso ({hw_label})"

    cmd.append(output_path)
    return cmd, engine_label


class MediaTrimmer:
    """Executa recortes rápidos de links remotos e arquivos locais com progresso em tempo real e cancelamento."""

    def __init__(self):
        self._cancel_event = threading.Event()
        self._active_process: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()

    def cancel(self):
        self._cancel_event.set()
        with self._lock:
            proc = self._active_process
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

            def _force_kill():
                try:
                    if proc.poll() is None:
                        proc.kill()
                except Exception:
                    pass

            threading.Timer(0.25, _force_kill).start()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def _wait_until_available(
        self,
        available_at: float,
        on_progress: Optional[Callable[[float, str], None]] = None,
        safety_margin: float = 1.0,
        max_wait: float = 60.0,
        status_template: str = "Aguardando liberação do stream ({sec}s)...",
    ) -> bool:
        """Aguarda de forma cancelável até que o timestamp `available_at` da CDN expire."""
        if not available_at or available_at <= 0:
            return True
        wait_sec = (available_at + safety_margin) - time.time()
        if wait_sec <= 0:
            return True
        wait_sec = min(wait_sec, max_wait)
        log_info(f"[Trimmer] Aguardando liberação do stream ({wait_sec:.1f}s)...")
        deadline = time.monotonic() + wait_sec
        last_sec = -1
        while True:
            if self._cancel_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            ceil_left = max(1, int(math.ceil(remaining)))
            if ceil_left != last_sec:
                last_sec = ceil_left
                if on_progress:
                    on_progress(0.06, status_template.format(sec=ceil_left))
            if self._cancel_event.wait(min(0.25, remaining)):
                return False

    def _run_ffmpeg(
        self,
        cmd: List[str],
        clip_duration: float,
        on_progress: Optional[Callable[[float, str], None]] = None,
        status_prefix: str = "Recortando...",
    ) -> Tuple[bool, str]:
        startupinfo = None
        creationflags = 0
        if sys.platform == "win32":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
            creationflags = 0x08000000

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            startupinfo=startupinfo,
            creationflags=creationflags,
        )
        with self._lock:
            self._active_process = proc

        time_re = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")
        size_re = re.compile(r"size=\s*(\d+(?:\.\d+)?)\s*(KiB|kB|MiB|MB|B)", re.IGNORECASE)
        stderr_tail: List[str] = []

        try:
            if proc.stderr:
                for line in proc.stderr:
                    if self._cancel_event.is_set():
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                        return False, "Recorte cancelado pelo usuário."
                    stripped = line.strip()
                    if stripped:
                        stderr_tail.append(stripped)
                        if len(stderr_tail) > 12:
                            stderr_tail.pop(0)
                    m = time_re.search(line)
                    if m and clip_duration > 0 and on_progress:
                        h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
                        cur = h * 3600 + mi * 60 + s
                        pct = min(0.99, max(0.05, cur / clip_duration))
                        size_suffix = ""
                        sm = size_re.search(line)
                        if sm:
                            val = float(sm.group(1))
                            unit = sm.group(2).lower()
                            mb = val / 1024.0 if unit in ("kib", "kb") else (val if unit in ("mib", "mb") else val / 1048576.0)
                            size_suffix = f" • {mb:.1f} MB"
                        on_progress(pct, f"{status_prefix} ({int(pct * 100)}%){size_suffix}")
            proc.wait()
            if self._cancel_event.is_set():
                return False, "Recorte cancelado pelo usuário."
            if proc.returncode != 0:
                err_msg = stderr_tail[-1] if stderr_tail else f"FFmpeg retornou código {proc.returncode}"
                log_error(f"[Trimmer][FFmpeg] Falhou (rc={proc.returncode}): {' | '.join(stderr_tail[-4:])}")
                return False, err_msg
            return True, ""
        finally:
            if self._cancel_event.is_set() and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            with self._lock:
                self._active_process = None

    def trim(
        self,
        source_info: TrimSourceInfo,
        start_sec: float,
        end_sec: float,
        output_dir: str,
        audio_only: bool = False,
        mode: str = TRIM_MODE_FAST,
        max_height: Optional[int] = None,
        on_progress: Optional[Callable[[float, str], None]] = None,
    ) -> Tuple[bool, str, Optional[str]]:
        """
        Executa o recorte de `source_info` no intervalo [start_sec, end_sec].
        Retorna: (sucesso, mensagem, caminho_do_arquivo_gerado)
        """
        self._cancel_event.clear()

        ok_range, err_range = validate_trim_range(start_sec, end_sec, source_info.duration_sec)
        if not ok_range:
            return False, err_range, None

        ffmpeg_exe = get_ffmpeg_executable()
        if not ffmpeg_exe:
            return False, "FFmpeg não encontrado no sistema.", None

        ensure_directory(output_dir)
        clip_duration = end_sec - start_sec

        base_name = sanitize_filename(source_info.title or "clip")[:80]
        slug = f"{format_timestamp_slug(start_sec)}-{format_timestamp_slug(end_sec)}"
        if audio_only:
            out_ext = ".mp3"
        elif source_info.source_type == "file" and mode == TRIM_MODE_FAST and source_info.file_ext:
            out_ext = source_info.file_ext
        else:
            out_ext = ".mp4"

        candidate = os.path.join(output_dir, f"{base_name}_clip_{slug}{out_ext}")
        counter = 2
        while os.path.exists(candidate):
            candidate = os.path.join(output_dir, f"{base_name}_clip_{slug}_{counter}{out_ext}")
            counter += 1
        output_path = candidate

        t0 = time.monotonic()

        try:
            if source_info.source_type == "file":
                cmd, engine_label = build_local_trim_command(
                    ffmpeg_exe=ffmpeg_exe,
                    input_path=source_info.source,
                    output_path=output_path,
                    start_sec=start_sec,
                    duration_sec=clip_duration,
                    audio_only=audio_only,
                    mode=mode,
                )
                if on_progress:
                    on_progress(0.05, f"Recortando ({engine_label})...")
                ok, err = self._run_ffmpeg(cmd, clip_duration, on_progress, f"Recortando ({engine_label})")
                final_path = output_path
            else:
                from src.utils.diagnostics import find_ffmpeg_detailed, install_ffmpeg_auto

                ff_ok, ff_path, _ff_ver, ff_compat, ff_reason = find_ffmpeg_detailed()
                if ff_ok and not ff_compat:
                    log_warning(f"[Trimmer] FFmpeg atual incompatível ({ff_path}: {ff_reason}). Instalando versão estável...")
                    if on_progress:
                        on_progress(0.03, "FFmpeg incompatível detectado — baixando versão estável...")
                    inst_ok, inst_msg = install_ffmpeg_auto(
                        on_progress=(lambda pct, msg: on_progress(0.03 + (pct / 100.0) * 0.04, msg)) if on_progress else None
                    )
                    if self._cancel_event.is_set():
                        return False, "Recorte cancelado pelo usuário.", None
                    if not inst_ok:
                        return False, f"FFmpeg do sistema incompatível ({ff_reason}) e falha ao baixar versão estável: {inst_msg}", None
                    ffmpeg_exe = get_ffmpeg_executable()

                log_info(
                    f"[Trimmer] Iniciando recorte remoto ({format_timestamp_hms(start_sec)} -> "
                    f"{format_timestamp_hms(end_sec)}, max_height={max_height}, audio_only={audio_only}): {source_info.source}"
                )
                log_info(f"[Trimmer] FFmpeg selecionado: {ffmpeg_exe}")
                if on_progress:
                    on_progress(0.05, "Analisando e obtendo streams diretos...")

                video_url, audio_url, video_headers, audio_headers, _, fmt_summary, available_at = _resolve_remote_streams(
                    url=source_info.source,
                    audio_only=audio_only,
                    max_height=max_height,
                )
                if self._cancel_event.is_set():
                    return False, "Recorte cancelado pelo usuário.", None

                wait_hint = max(0.0, available_at - time.time())
                wait_msg = f" (liberação em {wait_hint:.1f}s)" if wait_hint > 0 else ""
                log_info(f"[Trimmer] Streams selecionados: {fmt_summary}{wait_msg}")

                has_hls = any(
                    "m3u8" in str(proto or "").lower()
                    for _, _, proto in fmt_summary
                ) or any(
                    u and (".m3u8" in u.lower() or "manifest.googlevideo.com" in u.lower())
                    for u in (video_url, audio_url)
                )
                if has_hls and start_sec > 30:
                    log_warning(f"[Trimmer] Pre-check abortou recorte distante sobre stream HLS: {fmt_summary}")
                    return (
                        False,
                        "O YouTube retornou apenas stream HLS para este vídeo (sem link HTTP direto para salto rápido). "
                        "Tente outra qualidade (ex.: 1080p/720p).",
                        None,
                    )

                cmd, engine_label = build_remote_trim_command(
                    ffmpeg_exe=ffmpeg_exe,
                    video_url=video_url,
                    audio_url=audio_url,
                    output_path=output_path,
                    start_sec=start_sec,
                    duration_sec=clip_duration,
                    headers=video_headers,
                    audio_only=audio_only,
                    mode=mode,
                    audio_headers=audio_headers,
                )
                if not self._wait_until_available(available_at, on_progress):
                    return False, "Recorte cancelado pelo usuário.", None

                if on_progress:
                    on_progress(0.08, f"Baixando e recortando trecho ({engine_label})...")
                ok, err = self._run_ffmpeg(cmd, clip_duration, on_progress, f"Recortando trecho ({engine_label})")

                # Estágio A: se a CDN recusar com 403 por jitter de relógio, aguarda na MESMA sessão antes de renovar
                if not ok and not self._cancel_event.is_set() and "403" in (err or ""):
                    log_warning("[Trimmer] HTTP 403 na abertura do stream; aguardando janela de liberação (3s) e tentando novamente...")
                    if not self._wait_until_available(
                        time.time() + 3.0,
                        on_progress,
                        safety_margin=0.0,
                        status_template="Aguardando liberação do stream ({sec}s)...",
                    ):
                        return False, "Recorte cancelado pelo usuário.", None
                    if on_progress:
                        on_progress(0.08, f"Baixando e recortando trecho ({engine_label})...")
                    ok, err = self._run_ffmpeg(cmd, clip_duration, on_progress, f"Recortando trecho ({engine_label})")

                # Estágio B: se 403 persistir, re-resolve com cliente alternativo (visionos/web) para evitar novo pre-roll
                if not ok and not self._cancel_event.is_set() and "403" in (err or ""):
                    log_warning("[Trimmer] HTTP 403 persistiu; renovando streams com cliente alternativo...")
                    if on_progress:
                        on_progress(0.07, "Renovando acesso ao stream...")
                    is_yt = (source_info.platform == "youtube") or (detect_platform(source_info.source) == "youtube")
                    if is_yt:
                        try:
                            video_url, audio_url, video_headers, audio_headers, _, fmt_summary, available_at = _resolve_remote_streams(
                                url=source_info.source,
                                audio_only=audio_only,
                                max_height=max_height,
                                player_clients=["visionos", "web"],
                            )
                        except Exception as alt_exc:
                            log_warning(f"[Trimmer] Cliente alternativo falhou ({alt_exc}); tentando clientes padrão...")
                            video_url, audio_url, video_headers, audio_headers, _, fmt_summary, available_at = _resolve_remote_streams(
                                url=source_info.source,
                                audio_only=audio_only,
                                max_height=max_height,
                            )
                    else:
                        video_url, audio_url, video_headers, audio_headers, _, fmt_summary, available_at = _resolve_remote_streams(
                            url=source_info.source,
                            audio_only=audio_only,
                            max_height=max_height,
                        )
                    if self._cancel_event.is_set():
                        return False, "Recorte cancelado pelo usuário.", None
                    log_info(f"[Trimmer] Streams renovados: {fmt_summary}")
                    if not self._wait_until_available(available_at, on_progress):
                        return False, "Recorte cancelado pelo usuário.", None
                    cmd_retry, engine_label = build_remote_trim_command(
                        ffmpeg_exe=ffmpeg_exe,
                        video_url=video_url,
                        audio_url=audio_url,
                        output_path=output_path,
                        start_sec=start_sec,
                        duration_sec=clip_duration,
                        headers=video_headers,
                        audio_only=audio_only,
                        mode=mode,
                        audio_headers=audio_headers,
                    )
                    if on_progress:
                        on_progress(0.08, f"Baixando e recortando trecho ({engine_label})...")
                    ok, err = self._run_ffmpeg(cmd_retry, clip_duration, on_progress, f"Recortando trecho ({engine_label})")

                # Fallback inteligente caso o container/codec recuse stream copy (não tentar se cancelado ou 403/404)
                if (
                    not ok
                    and not self._cancel_event.is_set()
                    and mode == TRIM_MODE_FAST
                    and not audio_only
                    and "403" not in (err or "")
                    and "404" not in (err or "")
                ):
                    log_warning(f"[Trimmer] Stream copy remoto falhou ({err[:100]}). Tentando fallback preciso...")
                    if os.path.exists(output_path):
                        try:
                            os.remove(output_path)
                        except OSError:
                            pass
                    cmd_fb, fb_label = build_remote_trim_command(
                        ffmpeg_exe=ffmpeg_exe,
                        video_url=video_url,
                        audio_url=audio_url,
                        output_path=output_path,
                        start_sec=start_sec,
                        duration_sec=clip_duration,
                        headers=video_headers,
                        audio_only=False,
                        mode=TRIM_MODE_PRECISE,
                        audio_headers=audio_headers,
                    )
                    if on_progress:
                        on_progress(0.10, f"Adaptando formato do trecho ({fb_label})...")
                    ok, err = self._run_ffmpeg(cmd_fb, clip_duration, on_progress, f"Recortando trecho ({fb_label})")

                final_path = output_path

            if not ok or not final_path:
                if os.path.exists(output_path):
                    try:
                        os.remove(output_path)
                    except OSError:
                        pass
                return False, err or "Falha ao recortar mídia.", None

            if not os.path.exists(final_path) or os.path.getsize(final_path) == 0:
                return False, "Arquivo recortado ficou vazio ou não foi gerado.", None

            elapsed = time.monotonic() - t0
            if on_progress:
                on_progress(1.0, f"✓ Recorte concluído em {elapsed:.1f}s!")
            log_info(
                f"[Trimmer] Recorte concluído em {elapsed:.1f}s: {os.path.basename(final_path)} "
                f"({format_duration(int(clip_duration))})"
            )
            return True, f"✓ Recorte salvo em {elapsed:.1f}s: {os.path.basename(final_path)}", final_path

        except Exception as e:
            log_error("[Trimmer] Erro inesperado durante recorte", e)
            if os.path.exists(output_path):
                try:
                    os.remove(output_path)
                except OSError:
                    pass
            return False, f"Erro no recorte: {str(e)[:140]}", None
