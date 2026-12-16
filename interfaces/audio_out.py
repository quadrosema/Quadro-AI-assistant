# interfaces/audio_out.py
# TTS Stack: Kokoro (Permanent Jarvis V3 engine)
# Voice blend: bm_daniel:60 am_michael:40

import asyncio
import numpy as np
import sounddevice as sd
import re
from core.reply_presentation import spoken_text

def inject_pauses(text: str) -> str:
    """
    Massage text for more natural TTS prosody before synthesis.
    """
    text = re.sub(r' {2,}', ' ', text)
    return text.strip()

class AudioOutput:
    def __init__(self):
        print('[AudioOut] Loading Kokoro and speech dependencies...', flush=True)
        import torch
        from kokoro import KPipeline
        print('[AudioOut] Initializing Kokoro TTS pipeline...', flush=True)
        device = 'cuda' if torch.cuda.is_available() else 'cpu'
        self.pipeline = KPipeline(lang_code='a', repo_id='hexgrad/Kokoro-82M')
        self.pipeline.model.to(device)

        # Load and blend tensors exactly once
        try:
            v_daniel = self.pipeline.load_voice("bm_daniel")
            v_michael = self.pipeline.load_voice("am_michael")
        except AttributeError:
            v_daniel = self.pipeline._load_voice("bm_daniel")
            v_michael = self.pipeline._load_voice("am_michael")

        self.blended_voice = 0.6 * v_daniel + 0.4 * v_michael
        self.speed = 0.85
        self.sample_rate = 24000
        
        self.playback_callback = None
        self._is_interrupted = False

    async def speak(self, text: str) -> None:
        """
        Accepts plain text, strips XML/stage tags just in case,
        and generates audio via Kokoro.
        """
        self._is_interrupted = False
        
        processed = inject_pauses(spoken_text(text))
        
        if not processed:
            return

        try:
            def _synthesize():
                generator = self.pipeline(processed, voice=self.blended_voice, speed=self.speed)
                chunks = []
                for _, _, audio in generator:
                    if self._is_interrupted:
                        return None
                    chunks.append(np.array(audio, dtype=np.float32))
                
                if not chunks or self._is_interrupted:
                    return None
                return np.concatenate(chunks)

            full_audio = await asyncio.to_thread(_synthesize)
            
            if full_audio is not None and not self._is_interrupted:
                sd.play(full_audio, samplerate=self.sample_rate)
                if self.playback_callback:
                    self.playback_callback("speaking", "")
                # Wait asynchronously so we don't block the event loop
                while sd.get_stream() is not None and sd.get_stream().active:
                    if self._is_interrupted:
                        sd.stop()
                        break
                    await asyncio.sleep(0.05)
                
        except Exception as e:
            print(f"[AudioOut Error] {e}")
            if self.playback_callback:
                self.playback_callback("error", str(e))
        finally:
            if self.playback_callback:
                self.playback_callback("finished", "")

    def interrupt(self) -> None:
        self._is_interrupted = True
        sd.stop()

    def teardown(self) -> None:
        self.interrupt()
