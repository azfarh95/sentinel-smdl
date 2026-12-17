"""POST /transcribe/upload: size/type gates, shared helper, temp-file cleanup (no real whisper)."""
import asyncio
import io
import os

import pytest
from fastapi import HTTPException, UploadFile

from app import main


def _up(name, data):
    return UploadFile(file=io.BytesIO(data), filename=name)


def _run(**kw):
    return asyncio.run(main.transcribe_upload(**kw))


@pytest.fixture()
def tmpdir_(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "UPLOAD_TMP_DIR", str(tmp_path))
    return tmp_path


def _fake(seen):
    def f(real, model_size, language):
        seen.update(real=real, exists=os.path.exists(real), model=model_size, lang=language)
        return {"text": "hello", "segments": [{"start": 0, "end": 1, "text": "hello"}]}
    return f


def test_ok_returns_text_and_deletes_temp(tmpdir_, monkeypatch):
    seen = {}
    monkeypatch.setattr(main, "_transcribe_file", _fake(seen))
    out = _run(audio=_up("a.webm", b"xx"), model=None, language="en", engine="auto")
    assert out["ok"] and out["text"] == "hello" and out["segment_count"] == 1
    assert seen["exists"] and seen["real"].endswith(".webm") and seen["lang"] == "en"
    assert not os.path.exists(seen["real"]) and list(tmpdir_.iterdir()) == []


def test_too_big_is_413(tmpdir_, monkeypatch):
    monkeypatch.setattr(main, "UPLOAD_MAX_BYTES", 4)
    with pytest.raises(HTTPException) as e:
        _run(audio=_up("a.ogg", b"12345"), model=None, language=None, engine="auto")
    assert e.value.status_code == 413 and list(tmpdir_.iterdir()) == []


def test_bad_type_is_415(tmpdir_):
    with pytest.raises(HTTPException) as e:
        _run(audio=_up("a.exe", b"xx"), model=None, language=None, engine="auto")
    assert e.value.status_code == 415


def test_temp_deleted_on_error(tmpdir_, monkeypatch):
    def boom(real, model_size, language):
        raise RuntimeError("whisper died")
    monkeypatch.setattr(main, "_transcribe_file", boom)
    with pytest.raises(HTTPException) as e:
        _run(audio=_up("a.wav", b"xx"), model=None, language=None, engine="auto")
    assert e.value.status_code == 500 and list(tmpdir_.iterdir()) == []
