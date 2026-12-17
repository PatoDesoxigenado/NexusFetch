"""Testes unitários, de motor FFmpeg local e de interface para o Recorte Rápido (Trim / Clip)."""
import os
import subprocess
import pytest
import customtkinter as ctk

from src.config import MODULE_TRIMMER
from src.core.converter import get_ffmpeg_executable, probe_media_file
from src.core.trimmer import (
    MediaTrimmer,
    TrimSourceInfo,
    TRIM_MODE_FAST,
    TRIM_MODE_PRECISE,
    parse_timestamp,
    format_timestamp_hms,
    format_timestamp_slug,
    validate_trim_range,
    build_local_trim_command,
    build_remote_trim_command,
    _build_remote_format_selector,
)
from src.ui.components.trimmer_view import TrimmerView
from src.ui.components.navbar import NavBar


def test_parse_and_format_timestamps():
    assert parse_timestamp("00:00:00") == 0.0
    assert parse_timestamp("00:02:00") == 120.0
    assert parse_timestamp("2:14:46") == 2 * 3600 + 14 * 60 + 46
    assert parse_timestamp("01:30") == 90.0
    assert parse_timestamp("45.5") == 45.5
    assert parse_timestamp("") is None
    assert parse_timestamp("-5") is None
    assert parse_timestamp("00:75") is None
    assert parse_timestamp("abc") is None

    assert format_timestamp_hms(120) == "00:02:00"
    assert format_timestamp_hms(2 * 3600 + 14 * 60 + 46) == "02:14:46"
    assert format_timestamp_slug(120) == "02m00s"
    assert format_timestamp_slug(3665) == "01h01m05s"


def test_validate_trim_range():
    ok, _ = validate_trim_range(0.0, 120.0, 8086.0)
    assert ok is True

    ok_inv, msg_inv = validate_trim_range(120.0, 60.0, 8086.0)
    assert ok_inv is False
    assert "maior" in msg_inv.lower()

    ok_over, msg_over = validate_trim_range(0.0, 9000.0, 8086.0)
    assert ok_over is False
    assert "ultrapassa" in msg_over.lower()


def test_remote_command_uses_input_seeking_before_i():
    """Garante que -ss e -t vêm ANTES de cada -i para nunca baixar o vídeo completo."""
    cmd, label = build_remote_trim_command(
        ffmpeg_exe="ffmpeg",
        video_url="https://example.com/video.mp4",
        audio_url="https://example.com/audio.m4a",
        output_path="out.mp4",
        start_sec=3600.0,
        duration_sec=120.0,
        headers={"User-Agent": "TestAgent"},
        audio_only=False,
        mode=TRIM_MODE_FAST,
    )
    assert label == "Stream Copy"
    # Verifica que -ss precede -i para ambos os inputs (video e audio)
    i_indices = [idx for idx, tok in enumerate(cmd) if tok == "-i"]
    ss_indices = [idx for idx, tok in enumerate(cmd) if tok == "-ss"]
    assert len(i_indices) == 2
    assert len(ss_indices) == 2
    assert ss_indices[0] < i_indices[0]
    assert ss_indices[1] < i_indices[1]
    assert "-c" in cmd and "copy" in cmd


def test_local_trim_real_ffmpeg(tmp_path):
    """Gera um vídeo sintético de 10s e recorta 3s (00:00:02 -> 00:00:05) validando com ffprobe."""
    ffmpeg = get_ffmpeg_executable()
    if not ffmpeg:
        pytest.skip("FFmpeg indisponível no ambiente")

    src_video = str(tmp_path / "sample_10s.mp4")
    subprocess.run(
        [
            ffmpeg, "-y",
            "-f", "lavfi", "-i", "testsrc=duration=10:size=320x240:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-c:a", "aac",
            src_video,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    out_dir = str(tmp_path / "clips")
    info = TrimSourceInfo(
        source_type="file",
        source=src_video,
        title="sample_10s",
        duration_sec=10.0,
        is_video=True,
        file_ext=".mp4",
    )

    trimmer = MediaTrimmer()
    ok, msg, out_path = trimmer.trim(
        source_info=info,
        start_sec=2.0,
        end_sec=5.0,
        output_dir=out_dir,
        audio_only=False,
        mode=TRIM_MODE_FAST,
    )
    assert ok is True, msg
    assert out_path and os.path.isfile(out_path)

    probed = probe_media_file(out_path)
    assert probed is not None
    assert 2.0 <= probed.duration_sec <= 4.5


@pytest.fixture(scope="module")
def ctk_trim_root():
    root = ctk.CTk()
    root.withdraw()
    yield root
    try:
        root.destroy()
    except Exception:
        pass


def test_ui_trimmer_view_and_navbar_menu(ctk_trim_root):
    selected = []
    nav = NavBar(ctk_trim_root, on_module_selected=lambda m: selected.append(m))
    nav._select_from_menu(MODULE_TRIMMER)
    assert selected == [MODULE_TRIMMER]
    assert nav.current_module == MODULE_TRIMMER

    view = TrimmerView(ctk_trim_root)
    assert view.btn_trim.cget("state") == "disabled"
    assert view.entry_start.get() == "00:00:00"

    # Simula primeiro vídeo curto (10s) com intervalo personalizado (00:00:02 -> 00:00:10)
    short_info = TrimSourceInfo(
        source_type="url",
        source="https://youtu.be/short10s",
        title="Clipe Curto",
        duration_sec=10.0,
        is_video=True,
        platform="youtube",
    )
    view._finish_analysis(short_info)
    assert view.entry_end.get() == "00:00:10"
    view.entry_start.delete(0, "end")
    view.entry_start.insert(0, "00:00:02")

    # Simula troca para segundo vídeo longo (2h14m46s) — deve resetar Início/Fim e opções 4K presentes
    mock_info = TrimSourceInfo(
        source_type="url",
        source="https://youtu.be/q4ekFpRjgKQ",
        title="Alanzoka Teste 2h",
        duration_sec=8086.0,
        is_video=True,
        platform="youtube",
    )
    view._finish_analysis(mock_info)
    assert view.btn_trim.cget("state") == "normal"
    assert "02:14:46" in view.lbl_source_info.cget("text")
    assert view.entry_start.get() == "00:00:00"
    assert view.entry_end.get() == "00:01:00"
    assert "4K (2160p)" in view.opt_quality.cget("values")
    assert not hasattr(view, "opt_mode")


def test_remote_format_selector_prioritizes_https():
    sel_audio = _build_remote_format_selector(audio_only=True, max_height=None)
    assert sel_audio.startswith("bestaudio[protocol=https]")

    sel_best = _build_remote_format_selector(audio_only=False, max_height=None)
    assert sel_best.startswith("bestvideo[protocol=https]+bestaudio[protocol=https]")

    sel_4k = _build_remote_format_selector(audio_only=False, max_height=2160)
    assert sel_4k.startswith("bestvideo[protocol=https][height<=2160]+bestaudio[protocol=https]")

    sel_1080 = _build_remote_format_selector(audio_only=False, max_height=1080)
    assert sel_1080.startswith("bestvideo[protocol=https][vcodec^=avc1][height<=1080]+bestaudio[protocol=https]")


def test_get_ytdlp_js_opts_detects_runtimes(tmp_path, monkeypatch):
    from src.utils.helpers import get_ytdlp_js_opts
    monkeypatch.setattr(os.path, "expanduser", lambda p: str(tmp_path) if p == "~" else p)
    monkeypatch.setattr("shutil.which", lambda name: f"C:/bin/{name}.exe" if name in ("deno", "node") else None)
    opts = get_ytdlp_js_opts()
    assert opts["remote_components"] == ["ejs:github"]
    assert opts["js_runtimes"] == {"deno": {}, "node": {}}

    # Agora cria deno local em ~/.nexusfetch/bin e valida prioridade com path explícito
    bin_dir = tmp_path / ".nexusfetch" / "bin"
    bin_dir.mkdir(parents=True)
    deno_file = bin_dir / ("deno.exe" if os.name == "nt" else "deno")
    deno_file.write_bytes(b"fake")
    opts_local = get_ytdlp_js_opts()
    assert opts_local["js_runtimes"]["deno"] == {"path": str(deno_file)}


def test_trim_remote_aborts_immediately_on_hls_precheck(tmp_path, monkeypatch):
    class FakeYdl:
        def __init__(self, opts):
            self.opts = opts
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def extract_info(self, url, download=False):
            return {
                "title": "Fake Video",
                "requested_formats": [
                    {"format_id": "628", "height": 2160, "vcodec": "vp09", "acodec": "none", "protocol": "m3u8_native", "url": "https://manifest.googlevideo.com/a.m3u8"},
                    {"format_id": "234", "height": None, "vcodec": "none", "acodec": "mp4a", "protocol": "m3u8_native", "url": "https://manifest.googlevideo.com/b.m3u8"},
                ],
            }

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYdl)
    trimmer = MediaTrimmer()
    info = TrimSourceInfo(
        source_type="url",
        source="https://youtu.be/YDYOgEvafH8",
        title="Fake Video",
        duration_sec=8169.0,
    )
    ok, err, out_path = trimmer.trim(
        source_info=info,
        start_sec=4200.0,
        end_sec=4260.0,
        output_dir=str(tmp_path),
        audio_only=False,
        max_height=None,
    )
    assert ok is False
    assert out_path is None
    assert "apenas stream HLS" in err


def test_trim_cancel_terminates_ffmpeg_immediately(tmp_path):
    ffmpeg = get_ffmpeg_executable()
    if not ffmpeg:
        pytest.skip("FFmpeg indisponível no ambiente")

    import threading, time
    trimmer = MediaTrimmer()
    out_file = str(tmp_path / "cancelled.mp4")
    # Gera fluxo sintético longo (~60s) com reencode lento para garantir cancelamento durante execução
    cmd = [
        ffmpeg, "-y", "-re",
        "-f", "lavfi", "-i", "testsrc=duration=60:size=320x240:rate=30",
        "-c:v", "libx264", "-preset", "ultrafast",
        out_file,
    ]
    threading.Timer(0.6, trimmer.cancel).start()
    t0 = time.monotonic()
    ok, err = trimmer._run_ffmpeg(cmd, 60.0)
    elapsed = time.monotonic() - t0
    assert ok is False
    assert "cancelado" in err.lower()
    assert elapsed < 4.0


def test_trim_remote_honors_available_at_before_ffmpeg(tmp_path, monkeypatch):
    """Garante que o trimmer aguarde `available_at` antes de disparar o FFmpeg."""
    import time

    target_available_at = time.time() + 0.15
    call_times = []
    progress_msgs = []

    class FakeYdl:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False):
            return {
                "title": "Ad Gated Video",
                "http_headers": {"User-Agent": "TestAgent"},
                "requested_formats": [
                    {
                        "format_id": "401",
                        "height": 2160,
                        "vcodec": "av01",
                        "acodec": "none",
                        "protocol": "https",
                        "url": "https://cdn.example.com/v.mp4",
                        "available_at": target_available_at,
                    },
                    {
                        "format_id": "140",
                        "height": None,
                        "vcodec": "none",
                        "acodec": "mp4a.40.2",
                        "protocol": "https",
                        "url": "https://cdn.example.com/a.m4a",
                        "available_at": target_available_at,
                    },
                ],
            }

    def fake_run_ffmpeg(self, cmd, clip_duration, on_progress=None, status_prefix=""):
        call_times.append(time.time())
        out_path = cmd[-1]
        with open(out_path, "wb") as f:
            f.write(b"fake-mp4")
        return True, ""

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYdl)
    monkeypatch.setattr(MediaTrimmer, "_run_ffmpeg", fake_run_ffmpeg)

    trimmer = MediaTrimmer()
    info = TrimSourceInfo(
        source_type="url",
        source="https://youtu.be/YDYOgEvafH8",
        title="Ad Gated Video",
        duration_sec=120.0,
        platform="youtube",
    )
    ok, msg, out_path = trimmer.trim(
        source_info=info,
        start_sec=10.0,
        end_sec=20.0,
        output_dir=str(tmp_path),
        on_progress=lambda pct, text: progress_msgs.append(text),
    )
    assert ok is True, msg
    assert out_path and os.path.isfile(out_path)
    assert len(call_times) == 1
    assert call_times[0] >= target_available_at
    assert any("Aguardando liberação" in m for m in progress_msgs)


def test_trim_remote_cancel_during_available_at_wait(tmp_path, monkeypatch):
    """Cancelar durante a espera de `available_at` deve abortar imediatamente sem chamar FFmpeg."""
    import threading
    import time

    ffmpeg_called = []

    class FakeYdl:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False):
            return {
                "title": "Long Wait Video",
                "http_headers": {"User-Agent": "TestAgent"},
                "requested_formats": [
                    {
                        "format_id": "401",
                        "height": 2160,
                        "vcodec": "av01",
                        "acodec": "none",
                        "protocol": "https",
                        "url": "https://cdn.example.com/v.mp4",
                        "available_at": time.time() + 15.0,
                    },
                    {
                        "format_id": "140",
                        "height": None,
                        "vcodec": "none",
                        "acodec": "mp4a.40.2",
                        "protocol": "https",
                        "url": "https://cdn.example.com/a.m4a",
                        "available_at": time.time() + 15.0,
                    },
                ],
            }

    def fake_run_ffmpeg(self, *args, **kwargs):
        ffmpeg_called.append(True)
        return True, ""

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYdl)
    monkeypatch.setattr(MediaTrimmer, "_run_ffmpeg", fake_run_ffmpeg)

    trimmer = MediaTrimmer()
    info = TrimSourceInfo(
        source_type="url",
        source="https://youtu.be/YDYOgEvafH8",
        title="Long Wait Video",
        duration_sec=120.0,
        platform="youtube",
    )
    threading.Timer(0.25, trimmer.cancel).start()
    t0 = time.monotonic()
    ok, err, out_path = trimmer.trim(
        source_info=info,
        start_sec=10.0,
        end_sec=20.0,
        output_dir=str(tmp_path),
    )
    elapsed = time.monotonic() - t0
    assert ok is False
    assert out_path is None
    assert "cancelado" in err.lower()
    assert elapsed < 1.5
    assert ffmpeg_called == []


def test_trim_remote_403_retries_same_url_then_alternate_client(tmp_path, monkeypatch):
    """Em HTTP 403: Estágio A reutiliza a mesma URL após espera; Estágio B alterna para visionos/web."""
    import time

    ydl_calls = []
    ffmpeg_urls = []
    wait_calls = []

    class FakeYdl:
        def __init__(self, opts):
            self.opts = opts
            ydl_calls.append(opts.get("extractor_args"))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False):
            tag = "alt" if self.opts.get("extractor_args") else "init"
            return {
                "title": "Retry Video",
                "http_headers": {"User-Agent": "TestAgent"},
                "requested_formats": [
                    {
                        "format_id": "401",
                        "height": 2160,
                        "vcodec": "av01",
                        "acodec": "none",
                        "protocol": "https",
                        "url": f"https://cdn.example.com/{tag}_v.mp4",
                        "available_at": 0,
                    },
                    {
                        "format_id": "140",
                        "height": None,
                        "vcodec": "none",
                        "acodec": "mp4a.40.2",
                        "protocol": "https",
                        "url": f"https://cdn.example.com/{tag}_a.m4a",
                        "available_at": 0,
                    },
                ],
            }

    def fake_run_ffmpeg(self, cmd, clip_duration, on_progress=None, status_prefix=""):
        inputs = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-i"]
        ffmpeg_urls.append(inputs)
        if len(ffmpeg_urls) <= 2:
            return False, "Server returned 403 Forbidden (access denied)"
        with open(cmd[-1], "wb") as f:
            f.write(b"ok-mp4")
        return True, ""

    orig_wait = MediaTrimmer._wait_until_available

    def spy_wait(self, available_at, on_progress=None, safety_margin=1.0, **kwargs):
        wait_calls.append((available_at - time.time(), safety_margin))
        if available_at and available_at > time.time():
            return orig_wait(self, time.time() + 0.05, on_progress=on_progress, safety_margin=0.0, **kwargs)
        return orig_wait(self, available_at, on_progress=on_progress, safety_margin=safety_margin, **kwargs)

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYdl)
    monkeypatch.setattr(MediaTrimmer, "_run_ffmpeg", fake_run_ffmpeg)
    monkeypatch.setattr(MediaTrimmer, "_wait_until_available", spy_wait)

    trimmer = MediaTrimmer()
    info = TrimSourceInfo(
        source_type="url",
        source="https://youtu.be/YDYOgEvafH8",
        title="Retry Video",
        duration_sec=120.0,
        platform="youtube",
    )
    ok, msg, out_path = trimmer.trim(
        source_info=info,
        start_sec=10.0,
        end_sec=20.0,
        output_dir=str(tmp_path),
    )
    assert ok is True, msg
    assert out_path and os.path.isfile(out_path)
    # 1a chamada ydl = default (None), 2a chamada ydl = alternate (visionos/web) após 2 falhas 403
    assert len(ydl_calls) == 2
    assert ydl_calls[0] is None
    assert ydl_calls[1] == {"youtube": {"player_client": ["visionos", "web"]}}
    # Chamada 1 e 2 usam MESMA URL inicial (Estágio A); Chamada 3 usa URL alternativa (Estágio B)
    assert len(ffmpeg_urls) == 3
    assert ffmpeg_urls[0] == ["https://cdn.example.com/init_v.mp4", "https://cdn.example.com/init_a.m4a"]
    assert ffmpeg_urls[1] == ffmpeg_urls[0]
    assert ffmpeg_urls[2] == ["https://cdn.example.com/alt_v.mp4", "https://cdn.example.com/alt_a.m4a"]
    # Garante que Estágio A invocou espera de ~3s
    assert any(delta > 1.5 and margin == 0.0 for delta, margin in wait_calls)


def test_trim_remote_upgrades_incompatible_ffmpeg_before_running(tmp_path, monkeypatch):
    """Se FFmpeg atual for 8.1/Schannel, recorte remoto deve instalar build estável antes do FFmpeg."""
    events = []

    class FakeYdl:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False):
            return {
                "title": "Stable Test",
                "http_headers": {"User-Agent": "TestAgent"},
                "requested_formats": [
                    {
                        "format_id": "401",
                        "height": 2160,
                        "vcodec": "av01",
                        "acodec": "none",
                        "protocol": "https",
                        "url": "https://cdn.example.com/v.mp4",
                        "available_at": 0,
                    },
                    {
                        "format_id": "140",
                        "height": None,
                        "vcodec": "none",
                        "acodec": "mp4a.40.2",
                        "protocol": "https",
                        "url": "https://cdn.example.com/a.m4a",
                        "available_at": 0,
                    },
                ],
            }

    state = {"upgraded": False}

    def fake_find_detailed():
        if not state["upgraded"]:
            return True, "C:/old/ffmpeg-8.1.exe", "ffmpeg 8.1", False, "FFmpeg 8.1 regressão"
        return True, "C:/stable/ffmpeg-9.1.exe", "ffmpeg 9.1", True, ""

    def fake_install_auto(on_progress=None):
        events.append("install_ffmpeg_auto")
        state["upgraded"] = True
        return True, "FFmpeg 9.1 instalado"

    def fake_run_ffmpeg(self, cmd, clip_duration, on_progress=None, status_prefix=""):
        events.append(("run_ffmpeg", cmd[0]))
        with open(cmd[-1], "wb") as f:
            f.write(b"ok-mp4")
        return True, ""

    monkeypatch.setattr("src.utils.diagnostics.find_ffmpeg_detailed", fake_find_detailed)
    monkeypatch.setattr("src.utils.diagnostics.install_ffmpeg_auto", fake_install_auto)
    monkeypatch.setattr("src.core.trimmer.get_ffmpeg_executable", lambda: "C:/stable/ffmpeg-9.1.exe" if state["upgraded"] else "C:/old/ffmpeg-8.1.exe")
    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYdl)
    monkeypatch.setattr(MediaTrimmer, "_run_ffmpeg", fake_run_ffmpeg)

    trimmer = MediaTrimmer()
    info = TrimSourceInfo(
        source_type="url",
        source="https://youtu.be/YDYOgEvafH8",
        title="Stable Test",
        duration_sec=120.0,
        platform="youtube",
    )
    ok, msg, out_path = trimmer.trim(
        source_info=info,
        start_sec=10.0,
        end_sec=20.0,
        output_dir=str(tmp_path),
    )
    assert ok is True, msg
    assert out_path and os.path.isfile(out_path)
    assert events == ["install_ffmpeg_auto", ("run_ffmpeg", "C:/stable/ffmpeg-9.1.exe")]
