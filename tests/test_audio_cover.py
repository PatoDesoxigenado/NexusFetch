"""Testes unitários e de integração FFmpeg para seleção, recorte 1:1 e injeção de capa em MP3."""
import io
import json
import os
import subprocess
import pytest
from PIL import Image

from src.core.converter import get_ffmpeg_executable, get_ffprobe_executable
from src.utils.audio_cover import (
    select_best_thumbnail_url,
    crop_cover_to_square,
    embed_cover_art_in_mp3,
)


def _img_to_jpeg_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def test_select_best_thumbnail_url():
    info = {
        "thumbnail": "https://i.ytimg.com/vi/abc/hqdefault.jpg",
        "thumbnails": [
            {"url": "https://i.ytimg.com/vi/abc/default.jpg", "width": 120, "height": 90},
            {"url": "https://i.ytimg.com/vi/abc/maxresdefault.webp", "width": 1280, "height": 720, "preference": 0},
            {"url": "https://i.ytimg.com/vi/abc/maxresdefault.jpg", "width": 1280, "height": 720, "preference": 0},
        ],
    }
    assert select_best_thumbnail_url(info) == "https://i.ytimg.com/vi/abc/maxresdefault.jpg"
    assert select_best_thumbnail_url({"thumbnail": "https://example.com/cover.jpg"}) == "https://example.com/cover.jpg"
    assert select_best_thumbnail_url({}) is None


def test_crop_cover_to_square_16_9_center():
    # Simula thumbnail 1280x720 do YT Music: bordas laterais escuras [0..280) e [1000..1280), centro verde [280..1000)
    img = Image.new("RGB", (1280, 720), (40, 0, 0))
    center = Image.new("RGB", (720, 720), (0, 200, 50))
    img.paste(center, (280, 0))

    cropped_bytes = crop_cover_to_square(_img_to_jpeg_bytes(img))
    out_img = Image.open(io.BytesIO(cropped_bytes))
    assert out_img.size == (720, 720)
    r, g, b = out_img.getpixel((360, 360))
    assert g > 170 and r < 30
    r_edge, g_edge, _ = out_img.getpixel((2, 360))
    assert g_edge > 170 and r_edge < 30


def test_crop_cover_to_square_real_reference_thumb():
    ref_path = os.path.join("tests", "teste_thumb", "SE EU TE PEDIR_thumb.jpg")
    if not os.path.isfile(ref_path):
        pytest.skip("Arquivo de referência teste_thumb não presente")

    with open(ref_path, "rb") as f:
        cropped_bytes = crop_cover_to_square(f.read())

    out_img = Image.open(io.BytesIO(cropped_bytes))
    assert out_img.size == (720, 720)


def test_crop_cover_to_square_4_3_letterbox_and_already_square():
    # Simula 480x360 com barras pretas de 45px no topo e base (faixa central azul 480x270)
    lb = Image.new("RGB", (480, 360), (0, 0, 0))
    mid = Image.new("RGB", (480, 270), (20, 90, 220))
    lb.paste(mid, (0, 45))

    cropped_lb = Image.open(io.BytesIO(crop_cover_to_square(_img_to_jpeg_bytes(lb))))
    assert cropped_lb.size == (270, 270)
    _, _, b = cropped_lb.getpixel((135, 135))
    assert b > 190

    # Imagem já quadrada 600x600 deve manter 600x600
    sq = Image.new("RGB", (600, 600), (220, 180, 30))
    cropped_sq = Image.open(io.BytesIO(crop_cover_to_square(_img_to_jpeg_bytes(sq))))
    assert cropped_sq.size == (600, 600)


def test_embed_cover_art_in_mp3_real_ffmpeg(tmp_path):
    ffmpeg = get_ffmpeg_executable()
    ffprobe = get_ffprobe_executable()
    if not ffmpeg or not ffprobe:
        pytest.skip("FFmpeg/FFprobe indisponível no ambiente")

    mp3_file = str(tmp_path / "sample_music.mp3")
    subprocess.run(
        [
            ffmpeg, "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:a", "libmp3lame", "-b:a", "192k",
            "-metadata", "title=SE EU TE PEDIR",
            "-metadata", "artist=Anny",
            "-metadata", "album=Teste Album",
            mp3_file,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    cover_img = Image.new("RGB", (720, 720), (180, 30, 60))
    cover_bytes = _img_to_jpeg_bytes(cover_img)

    ok = embed_cover_art_in_mp3(mp3_file, cover_bytes, ffmpeg)
    assert ok is True

    # Não deve sobrar nenhum arquivo temporário na pasta
    files_in_dir = os.listdir(tmp_path)
    assert files_in_dir == ["sample_music.mp3"]

    probe_proc = subprocess.run(
        [ffprobe, "-v", "quiet", "-print_format", "json", "-show_streams", "-show_format", mp3_file],
        check=True,
        capture_output=True,
        text=True,
    )
    meta = json.loads(probe_proc.stdout)
    streams = meta.get("streams", [])
    tags = {k.lower(): v for k, v in (meta.get("format", {}).get("tags") or {}).items()}

    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    video_streams = [s for s in streams if s.get("codec_type") == "video"]

    assert len(audio_streams) == 1
    assert audio_streams[0].get("codec_name") == "mp3"
    assert len(video_streams) == 1
    assert video_streams[0].get("codec_name") == "mjpeg"
    assert video_streams[0].get("width") == 720
    assert video_streams[0].get("height") == 720
    assert video_streams[0].get("disposition", {}).get("attached_pic") == 1
    assert tags.get("title") == "SE EU TE PEDIR"
    assert tags.get("artist") == "Anny"
    assert tags.get("album") == "Teste Album"
