"""Record private test clips and compare local faster-whisper models on identical audio.

Usage from the project root:
    venv311\Scripts\python.exe tools\stt_compare.py record
    venv311\Scripts\python.exe tools\stt_compare.py compare

Recordings and downloaded model weights stay under .benchmarks/stt (git-ignored).
"""

from __future__ import annotations

import argparse
import gc
import json
import statistics
import threading
import time
from fractions import Fraction
from pathlib import Path

import numpy as np
import soundfile as sf


ROOT = Path(__file__).resolve().parents[1]
BENCHMARK = ROOT / '.benchmarks' / 'stt'
CLIPS = BENCHMARK / 'clips'
MANIFEST = BENCHMARK / 'manifest.json'
MODELS = ('small', 'large-v3-turbo', 'large-v3')
PHRASES = (
    ('en_app', 'en', 'Jarvis, open ChatGPT and find flights to Amman.'),
    ('en_name', 'en', 'The secret phrase is Copper Fern.'),
    ('ar', 'ar', 'يا جارفس، افتح سبوتيفاي وقل لي الوقت في عمّان.'),
    ('es', 'es', 'Hola Jarvis, abre Spotify y dime la hora en Madrid.'),
    ('fr', 'fr', "Bonjour Jarvis, ouvre Spotify et dis-moi l'heure à Paris."),
)


def record() -> None:
    import sounddevice as sd

    CLIPS.mkdir(parents=True, exist_ok=True)
    entries = []
    print('Clips are saved locally in', CLIPS, flush=True)
    for name, language, prompt in PHRASES:
        print(f'\nSay ({language}): {prompt}', flush=True)
        if input('Press Enter to record, or type s to skip this language: ').strip().lower() == 's':
            print('Skipped.', flush=True)
            continue
        stop = threading.Event()
        frames = []
        with sd.InputStream(samplerate=16000, channels=1, dtype='int16', blocksize=480) as stream:
            def wait_for_enter():
                input('Recording. Press Enter immediately after speaking...')
                stop.set()

            listener = threading.Thread(target=wait_for_enter, daemon=True)
            listener.start()
            while not stop.is_set():
                frame, overflowed = stream.read(480)
                if overflowed:
                    print('Warning: microphone overflow during this clip.', flush=True)
                frames.append(frame.copy())
            listener.join(timeout=1)
        wave = np.concatenate(frames, axis=0).reshape(-1)
        path = CLIPS / f'{name}.wav'
        sf.write(path, wave, 16000, subtype='PCM_16')
        entries.append({'name': name, 'language': language, 'expected': prompt, 'path': str(path)})
        print(f'Saved {path} ({len(wave) / 16000:.1f} s)', flush=True)
    if not entries:
        raise ValueError('No clips were recorded.')
    MANIFEST.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding='utf-8')
    print('\nRun the compare command next.', flush=True)


def compare(manifest_path: Path, models: tuple[str, ...]) -> None:
    from faster_whisper import WhisperModel

    entries = json.loads(manifest_path.read_text(encoding='utf-8'))
    BENCHMARK.mkdir(parents=True, exist_ok=True)
    model_cache = BENCHMARK / 'models'
    model_cache.mkdir(exist_ok=True)
    results = []
    for model_name in models:
        print(f'\nLoading {model_name} (first use may download free model weights)...', flush=True)
        started = time.perf_counter()
        model = WhisperModel(model_name, device='cuda', compute_type='float16',
                             download_root=str(model_cache))
        load_seconds = time.perf_counter() - started
        print(f'{model_name} loaded in {load_seconds:.1f} s', flush=True)
        for entry in entries:
            audio, sample_rate = sf.read(entry['path'], dtype='float32')
            if audio.ndim != 1:
                raise ValueError(f"{entry['path']} must be mono WAV")
            if sample_rate != 16000:
                from scipy.signal import resample_poly
                ratio = Fraction(16000, sample_rate)
                audio = resample_poly(audio, ratio.numerator, ratio.denominator)
            started = time.perf_counter()
            detected, probability, all_probabilities = model.detect_language(audio=audio)
            detect_seconds = time.perf_counter() - started
            # Fix the known spoken language here to compare word recognition
            # separately from language-identification mistakes.
            durations = []
            transcript = ''
            for _ in range(2):
                started = time.perf_counter()
                segments, _ = model.transcribe(audio, language=entry['language'], beam_size=5)
                transcript = ' '.join(segment.text for segment in segments).strip()
                durations.append(time.perf_counter() - started)
            result = {
                'model': model_name,
                'clip': entry['name'],
                'expected_language': entry['language'],
                'detected_language': detected,
                'detected_probability': round(probability, 3),
                'allowed_language_scores': {
                    code: round(dict(all_probabilities).get(code, 0.0), 3)
                    for code in ('en', 'ar', 'es', 'fr')
                },
                'language_detection_seconds': round(detect_seconds, 3),
                'median_transcription_seconds': round(statistics.median(durations), 3),
                'expected': entry['expected'],
                'transcript': transcript,
            }
            results.append(result)
            print(json.dumps(result, ensure_ascii=False), flush=True)
        del model
        gc.collect()
    output = BENCHMARK / 'results.json'
    output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
    print('\nResults saved to', output, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='command', required=True)
    subparsers.add_parser('record')
    comparison = subparsers.add_parser('compare')
    comparison.add_argument('--manifest', type=Path, default=MANIFEST)
    comparison.add_argument('--models', nargs='+', choices=MODELS, default=list(MODELS))
    args = parser.parse_args()
    if args.command == 'record':
        record()
    else:
        compare(args.manifest, tuple(args.models))


if __name__ == '__main__':
    main()
