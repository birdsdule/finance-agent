from distillation_kol import config, transcribe


class _FakeTranscriptions:
    def __init__(self, text):
        self._text = text
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        return self._text  # response_format="text" returns a bare string


class _FakeAudio:
    def __init__(self, text):
        self.transcriptions = _FakeTranscriptions(text)


class _FakeAzureClient:
    def __init__(self, text):
        self.audio = _FakeAudio(text)


def test_transcribe_azure_passes_file_and_returns_text(tmp_path):
    audio = tmp_path / "vid.m4a"
    audio.write_bytes(b"fake audio bytes")
    client = _FakeAzureClient("大盘今天反弹，我还是看多算力。")
    text = transcribe.transcribe_azure(audio, client=client)
    assert text == "大盘今天反弹，我还是看多算力。"
    assert client.audio.transcriptions.kwargs["language"] == config.WHISPER_LANG
    assert client.audio.transcriptions.kwargs["model"] == config.AZURE_WHISPER_DEPLOYMENT


def test_transcribe_azure_skips_oversized_file(tmp_path, monkeypatch):
    big = tmp_path / "big.m4a"
    big.write_bytes(b"x" * 10)
    monkeypatch.setattr(transcribe, "AZURE_MAX_BYTES", 5)
    # client must never be called for an oversized file
    text = transcribe.transcribe_azure(big, client=object())
    assert text == ""


def test_transcribe_dispatch_none(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "TRANSCRIBE_BACKEND", "none")
    assert transcribe.transcribe(tmp_path / "x.m4a") == ""
