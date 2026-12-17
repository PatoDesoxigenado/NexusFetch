"""Testes para o módulo de diagnósticos do sistema."""
import io
import os
import tempfile
import zipfile
from unittest.mock import MagicMock, patch

from src.utils.diagnostics import (
    find_ffmpeg,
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
