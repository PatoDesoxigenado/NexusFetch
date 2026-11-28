"""Utilitário para seleção, recorte quadrado central (1:1) e injeção ID3v2.3 de capa de álbum em MP3."""
import io
import os
import subprocess
import tempfile
from typing import Any, Dict, Optional

from PIL import Image, ImageStat

from src.utils.logger import log_error, log_warning


def select_best_thumbnail_url(info: Optional[Dict[str, Any]]) -> Optional[str]:
    """
    Seleciona a URL de thumbnail de maior resolução disponível nos metadados do yt-dlp.
    Prioriza maior área (width * height) e formatos padrão confiáveis, com fallback para `info['thumbnail']`.
    """
    if not info:
        return None

    thumbnails = info.get("thumbnails") or []
    best_url: Optional[str] = None
    best_score = -1

    for thumb in thumbnails:
        if not isinstance(thumb, dict):
            continue
        url = thumb.get("url")
        if not url or not str(url).startswith("http"):
            continue

        width = int(thumb.get("width") or 0)
        height = int(thumb.get("height") or 0)
        area = width * height

        # Leve preferência por JPEG/PNG direto caso empate em resolução (ex.: maxresdefault)
        url_lower = str(url).lower()
        ext_bonus = 1 if url_lower.endswith((".jpg", ".jpeg", ".png")) else 0
        pref = int(thumb.get("preference") or 0)
        score = area * 10 + ext_bonus + pref

        if score > best_score:
            best_score = score
            best_url = str(url)

    if best_url:
        return best_url

    fallback = info.get("thumbnail")
    if fallback and str(fallback).startswith("http"):
        return str(fallback)
    return None


def _strip_4_3_letterbox_bars(img: Image.Image) -> Image.Image:
    """
    Remove barras horizontais pretas típicas de thumbnails 4:3 (ex.: hqdefault 480x360
    com 45px pretos no topo e na base) antes do recorte quadrado central.
    """
    w, h = img.size
    if w <= h or h < 40:
        return img

    if abs((w / h) - (4.0 / 3.0)) >= 0.08:
        return img

    bar_h = max(1, int(round(h * 0.125)))
    if bar_h * 2 >= h:
        return img

    def _is_black_band(band: Image.Image) -> bool:
        means = ImageStat.Stat(band).mean
        return bool(means) and (sum(means) / len(means)) < 12.0

    top_band = img.crop((0, 0, w, bar_h))
    bottom_band = img.crop((0, h - bar_h, w, h))
    if _is_black_band(top_band) and _is_black_band(bottom_band):
        return img.crop((0, bar_h, w, h - bar_h))

    return img


def crop_cover_to_square(image_bytes: bytes) -> bytes:
    """
    Converte os bytes da thumbnail para JPEG RGB e recorta exatamente o quadrado central (1:1).
    Em thumbnails 16:9 do YouTube Music (ex.: 1280x720), extrai o centro 720x720 eliminando as bordas laterais.
    """
    with Image.open(io.BytesIO(image_bytes)) as raw_img:
        img = raw_img.convert("RGB")

    img = _strip_4_3_letterbox_bars(img)
    w, h = img.size

    if w > h:
        left = (w - h) // 2
        img = img.crop((left, 0, left + h, h))
    elif h > w:
        top = (h - w) // 2
        img = img.crop((0, top, w, top + w))

    out_buf = io.BytesIO()
    img.save(out_buf, format="JPEG", quality=95, subsampling=0)
    return out_buf.getvalue()


def embed_cover_art_in_mp3(mp3_path: str, cover_jpeg_bytes: bytes, ffmpeg_path: str) -> bool:
    """
    Injeta capa JPEG (ID3v2.3 APIC / attached_pic) no arquivo MP3 de forma atômica via FFmpeg,
    preservando as tags de áudio existentes e evitando arquivos temporários residuais.
    """
    if not mp3_path or not os.path.isfile(mp3_path):
        return False
    if not cover_jpeg_bytes or not ffmpeg_path or not os.path.isfile(ffmpeg_path):
        return False

    mp3_dir = os.path.dirname(os.path.abspath(mp3_path))
    temp_jpg_path: Optional[str] = None
    temp_mp3_path: Optional[str] = None

    try:
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf_jpg:
            tf_jpg.write(cover_jpeg_bytes)
            temp_jpg_path = tf_jpg.name

        with tempfile.NamedTemporaryFile(dir=mp3_dir, prefix=".nexus_cover_", suffix=".mp3", delete=False) as tf_mp3:
            temp_mp3_path = tf_mp3.name

        startupinfo = None
        creationflags = 0
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
            creationflags = 0x08000000

        cmd = [
            ffmpeg_path,
            "-y",
            "-i", mp3_path,
            "-i", temp_jpg_path,
            "-map", "0:a",
            "-map", "1:0",
            "-c", "copy",
            "-id3v2_version", "3",
            "-metadata:s:v", "title=Album cover",
            "-metadata:s:v", "comment=Cover (front)",
            temp_mp3_path,
        ]

        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
            startupinfo=startupinfo,
            creationflags=creationflags,
        )

        if proc.returncode == 0 and os.path.isfile(temp_mp3_path) and os.path.getsize(temp_mp3_path) > 0:
            os.replace(temp_mp3_path, mp3_path)
            temp_mp3_path = None
            return True

        stderr_txt = proc.stderr.decode("utf-8", errors="replace")[-300:] if proc.stderr else ""
        log_warning(f"FFmpeg falhou ao embutir capa no MP3 ({proc.returncode}): {stderr_txt}")
        return False
    except Exception as e:
        log_error(f"Erro ao embutir capa no MP3 '{mp3_path}': {e}")
        return False
    finally:
        for p in (temp_jpg_path, temp_mp3_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
