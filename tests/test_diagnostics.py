"""Testes para o módulo de diagnósticos do sistema."""
import io
import os
import tempfile
import zipfile
from unittest.mock import MagicMock, patch

from src.utils.diagnostics import (
    find_ffmpeg,
    find_ffmpeg_detailed,
    is_ffmpeg_build_compatible,
    install_ffmpeg_auto,
    find_js_runtime,
    install_deno_auto,
    check_write_permission,
    run_startup_diagnostics,
)


def test_find_ffmpeg():
    # Na máquina do usuário sabemos que ffmpeg está instalado
    ok, path, ver = find_ffmpeg()
    assert ok is True
    assert path is not None


def test_check_write_permission():
    with tempfile.TemporaryDirectory() as tmpdir:
        assert check_write_permission(tmpdir) is True


def test_run_startup_diagnostics():
    with tempfile.TemporaryDirectory() as tmpdir:
        res = run_startup_diagnostics(download_dir=tmpdir)
        assert res.ffmpeg_available is True
        assert res.write_permission is True


def test_find_js_runtime_detects_local_deno(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "expanduser", lambda p: str(tmp_path) if p == "~" else p)
    bin_dir = tmp_path / ".nexusfetch" / "bin"
    bin_dir.mkdir(parents=True)
    deno_name = "deno.exe" if os.name == "nt" else "deno"
    deno_file = bin_dir / deno_name
    deno_file.write_bytes(b"MZ_FAKE_DENO")

    ok, name, path = find_js_runtime()
    assert ok is True
    assert name == "deno"
    assert path == str(deno_file)


def test_install_deno_auto_extracts_and_verifies(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "expanduser", lambda p: str(tmp_path) if p == "~" else p)
    monkeypatch.setattr("shutil.which", lambda _name: None)

    deno_name = "deno.exe" if os.name == "nt" else "deno"
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr(deno_name, b"MZ_FAKE_DENO_BINARY")
    zip_bytes = zip_buf.getvalue()

    class FakeResp(io.BytesIO):
        def __init__(self, data):
            super().__init__(data)
            self._len = len(data)
        def getheader(self, name, default=0):
            return str(self._len) if name.lower() == "content-length" else default
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass

    mock_proc = MagicMock(returncode=0)
    with patch("urllib.request.urlopen", return_value=FakeResp(zip_bytes)), \
         patch("subprocess.run", return_value=mock_proc):
        ok, msg = install_deno_auto()

    assert ok is True, msg
    assert (tmp_path / ".nexusfetch" / "bin" / deno_name).is_file()


def test_is_ffmpeg_build_compatible_rejects_schannel_on_windows():
    schannel_ver = "ffmpeg version N-123778\nconfiguration: --enable-gpl --enable-schannel\n"
    ok_win, reason = is_ffmpeg_build_compatible(schannel_ver, platform_name="nt")
    assert ok_win is False
    assert "Schannel" in reason

    gnutls_ver = "ffmpeg version 8.0-essentials_build-www.gyan.dev\nconfiguration: --enable-gpl --enable-gnutls\n"
    ok_gyan, reason_gyan = is_ffmpeg_build_compatible(gnutls_ver, platform_name="nt")
    assert ok_gyan is True
    assert reason_gyan == ""

    ok_posix, _ = is_ffmpeg_build_compatible(schannel_ver, platform_name="posix")
    assert ok_posix is True


def test_find_ffmpeg_detailed_skips_schannel_and_picks_gyan_on_path(tmp_path, monkeypatch):
    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    ytdlp_dir = tmp_path / "ytdlp_ff"
    gyan_dir = tmp_path / "gyan_ff"
    ytdlp_dir.mkdir()
    gyan_dir.mkdir()
    ytdlp_exe = ytdlp_dir / exe_name
    gyan_exe = gyan_dir / exe_name
    ytdlp_exe.write_bytes(b"fake1")
    gyan_exe.write_bytes(b"fake2")

    monkeypatch.setattr("sys.argv", [str(tmp_path / "NexusFetch.exe")])
    monkeypatch.setattr(os.path, "expanduser", lambda p: str(tmp_path) if p == "~" else p)
    monkeypatch.setenv("PATH", f"{ytdlp_dir}{os.pathsep}{gyan_dir}")
    monkeypatch.setattr("os.name", "nt")

    def fake_run(cmd, **_kwargs):
        exe = cmd[0]
        if str(ytdlp_exe) == exe:
            return MagicMock(returncode=0, stdout="ffmpeg version N-123778\nconfiguration: --enable-schannel\n")
        return MagicMock(returncode=0, stdout="ffmpeg version 9.1-www.gyan.dev\nconfiguration: --enable-gnutls\nlibavformat    63. 16.100\n")

    with patch("subprocess.run", side_effect=fake_run):
        ok, path, ver, compat, reason = find_ffmpeg_detailed()

    assert ok is True
    assert compat is True
    assert reason == ""
    assert path == str(gyan_exe)
    assert "9.1" in (ver or "")
    assert os.environ["PATH"].split(os.pathsep)[0] == str(gyan_dir)


def test_find_ffmpeg_detailed_flags_incompatible_when_only_schannel_exists(tmp_path, monkeypatch):
    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    ytdlp_dir = tmp_path / "ytdlp_only"
    ytdlp_dir.mkdir()
    ytdlp_exe = ytdlp_dir / exe_name
    ytdlp_exe.write_bytes(b"fake1")

    monkeypatch.setattr("sys.argv", [str(tmp_path / "NexusFetch.exe")])
    monkeypatch.setattr(os.path, "expanduser", lambda p: str(tmp_path) if p == "~" else p)
    monkeypatch.setenv("PATH", str(ytdlp_dir))
    monkeypatch.setattr("os.name", "nt")

    with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="ffmpeg version N-123778\nconfiguration: --enable-schannel\n")):
        ok, path, ver, compat, reason = find_ffmpeg_detailed()

    assert ok is True
    assert path == str(ytdlp_exe)
    assert compat is False
    assert "Schannel" in reason


def test_install_ffmpeg_auto_installs_gyan_atomically(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.argv", [str(tmp_path / "NexusFetch.exe")])
    monkeypatch.setattr(os.path, "expanduser", lambda p: str(tmp_path) if p == "~" else p)
    monkeypatch.setenv("PATH", "")

    if os.name != "nt":
        # Teste cobre pacote ZIP Windows; simula apenas em ambiente Windows
        return

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("ffmpeg-8.0-essentials_build/bin/ffmpeg.exe", b"MZ_FAKE_FFMPEG")
        zf.writestr("ffmpeg-8.0-essentials_build/bin/ffprobe.exe", b"MZ_FAKE_FFPROBE")
    zip_bytes = zip_buf.getvalue()

    class FakeResp(io.BytesIO):
        def __init__(self, data):
            super().__init__(data)
            self._len = len(data)
        def getheader(self, name, default=0):
            return str(self._len) if name.lower() == "content-length" else default
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass

    mock_proc = MagicMock(returncode=0, stdout="ffmpeg version 8.0-essentials_build-www.gyan.dev\nconfiguration: --enable-gnutls\n")
    with patch("urllib.request.urlopen", return_value=FakeResp(zip_bytes)), \
         patch("subprocess.run", return_value=mock_proc):
        ok, msg = install_ffmpeg_auto()

    bin_dir = tmp_path / ".nexusfetch" / "bin"
    assert ok is True, msg
    assert (bin_dir / "ffmpeg.exe").is_file()
    assert (bin_dir / "ffprobe.exe").is_file()
    assert os.environ["PATH"].split(os.pathsep)[0] == str(bin_dir)


def test_is_ffmpeg_build_compatible_rejects_ffmpeg_8_1_and_accepts_8_0_and_9_1():
    v80 = (
        "ffmpeg version 8.0-essentials_build-www.gyan.dev\n"
        "configuration: --enable-gpl --enable-gnutls\n"
        "libavutil      60.  8.100 / 60.  8.100\n"
        "libavformat    62.  3.100 / 62.  3.100\n"
    )
    assert is_ffmpeg_build_compatible(v80, platform_name="nt") == (True, "")

    v81 = (
        "ffmpeg version 8.1-full_build-www.gyan.dev\n"
        "configuration: --enable-gpl --enable-gnutls\n"
        "libavutil      60. 26.100 / 60. 26.100\n"
        "libavformat    62. 12.100 / 62. 12.100\n"
    )
    ok81, reason81 = is_ffmpeg_build_compatible(v81, platform_name="nt")
    assert ok81 is False
    assert "8.1" in reason81

    n_git_81 = (
        "ffmpeg version N-123778-g3b55818764-20260331\n"
        "configuration: --enable-gpl --enable-gnutls\n"
        "libavformat    62. 12.100 / 62. 12.100\n"
    )
    ok_git, reason_git = is_ffmpeg_build_compatible(n_git_81, platform_name="nt")
    assert ok_git is False
    assert "62.12" in reason_git

    v91 = (
        "ffmpeg version 9.1-essentials_build-www.gyan.dev\n"
        "configuration: --enable-gpl --enable-gnutls\n"
        "libavutil      61. 19.100 / 61. 19.100\n"
        "libavformat    63. 16.100 / 63. 16.100\n"
    )
    assert is_ffmpeg_build_compatible(v91, platform_name="nt") == (True, "")


def test_install_ffmpeg_auto_is_idempotent_when_local_compatible(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.argv", [str(tmp_path / "NexusFetch.exe")])
    monkeypatch.setattr(os.path, "expanduser", lambda p: str(tmp_path) if p == "~" else p)
    monkeypatch.setenv("PATH", "")

    bin_dir = tmp_path / ".nexusfetch" / "bin"
    bin_dir.mkdir(parents=True)
    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    (bin_dir / exe_name).write_bytes(b"fake")

    mock_proc = MagicMock(
        returncode=0,
        stdout="ffmpeg version 9.1-essentials_build-www.gyan.dev\nconfiguration: --enable-gnutls\nlibavformat    63. 16.100\n",
    )
    with patch("subprocess.run", return_value=mock_proc), \
         patch("urllib.request.urlopen") as mock_urlopen:
        ok, msg = install_ffmpeg_auto()

    assert ok is True
    assert "já instalado" in msg
    mock_urlopen.assert_not_called()
    assert os.environ["PATH"].split(os.pathsep)[0] == str(bin_dir)


def test_diagnostic_modal_shows_incompatible_ffmpeg_upgrade():
    import customtkinter as ctk
    from src.utils.diagnostics import DiagnosticResult
    from src.ui.components.diag_modal import DiagnosticModal

    root = ctk.CTk()
    root.withdraw()
    try:
        res = DiagnosticResult(
            ffmpeg_available=True,
            ffmpeg_path="C:/WinGet/ffmpeg-8.1/ffmpeg.exe",
            ffmpeg_version="ffmpeg version 8.1-full_build",
            internet_available=True,
            write_permission=True,
            missing_critical=[],
            warnings=["FFmpeg 8.1 incompatível"],
            ffmpeg_compatible=False,
            ffmpeg_incompat_reason="FFmpeg 8.1",
        )
        assert res.is_all_ok is False
        modal = DiagnosticModal(root, res)
        assert "Incompatível" in modal.lbl_ffmpeg_status.cget("text")
        assert hasattr(modal, "btn_auto_install")
        assert "Estável" in modal.btn_auto_install.cget("text")
        modal.destroy()
    finally:
        try:
            root.destroy()
        except Exception:
            pass
