"""Transcribe meeting audio on the CPU and align words to local speaker labels."""
from __future__ import annotations

import logging
from pathlib import Path

from ..config import Settings

LOGGER = logging.getLogger("vaani")


class LocalMeetingTranscriber:
    def __init__(self) -> None:
        self._whisper = None
        self._diarizer = None

    def _load_models(self) -> None:
        import sherpa_onnx
        from faster_whisper import WhisperModel

        models = Settings.from_home().data_dir / "meeting-models"
        segmentation = models / "segmentation.onnx"
        embedding = models / "speaker-embedding.onnx"
        if not segmentation.is_file() or not embedding.is_file():
            raise RuntimeError(f"Local meeting speaker models missing in {models}")
        config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
            segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
                pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                    model=str(segmentation)
                ),
                num_threads=2,
            ),
            embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(embedding), num_threads=2
            ),
            clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=0.5),
            min_duration_on=0.3,
            min_duration_off=0.5,
        )
        if not config.validate():
            raise RuntimeError("Local meeting speaker models are invalid")
        self._diarizer = sherpa_onnx.OfflineSpeakerDiarization(config)
        self._whisper = WhisperModel(
            "small", device="cpu", compute_type="int8", cpu_threads=4, local_files_only=True
        )

    def transcribe(self, path: Path) -> dict:
        import soundfile as sf

        if self._whisper is None:
            self._load_models()
        audio, rate = sf.read(path, dtype="float32")
        if rate != self._diarizer.sample_rate or audio.ndim != 1:
            raise ValueError("Local meeting audio must be 16 kHz mono")
        speakers = self._diarizer.process(audio).sort_by_start_time()
        segments, _ = self._whisper.transcribe(audio, word_timestamps=True, vad_filter=True)
        words = []
        first = 0
        for segment in segments:
            for word in segment.words or ():
                while first < len(speakers) and speakers[first].end <= word.start:
                    first += 1
                best_overlap, label = 0.0, "spk:?"
                for index in range(first, len(speakers)):
                    speaker = speakers[index]
                    if speaker.start >= word.end:
                        break
                    overlap = min(word.end, speaker.end) - max(word.start, speaker.start)
                    if overlap > best_overlap:
                        best_overlap, label = overlap, f"spk:{speaker.speaker}"
                words.append({
                    "text": word.word.strip(), "start": word.start, "end": word.end, "speaker": label,
                })
        LOGGER.info("event=meeting_local_transcribed part=%s words=%d", path.name, len(words))
        return {"words": words}
