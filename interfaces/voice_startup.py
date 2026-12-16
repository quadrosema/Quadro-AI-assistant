"""Bounded optional voice initialization, without blocking Qt or loop shutdown."""
import asyncio
import threading


def dispose(resources):
    if resources:
        for resource in reversed(resources):
            try: resource.teardown()
            except Exception: pass


def build_voice():
    # Native/model imports belong to this daemon worker, never Qt's timerEvent.
    from interfaces.audio_out import AudioOutput
    from interfaces.audio_in import AudioInput
    output = AudioOutput()
    try:
        print('[Boot] Loading Whisper speech input...', flush=True)
        return output, AudioInput()
    except BaseException:
        dispose((output,))
        raise


async def load_voice(*, timeout=45.0, factory=build_voice):
    """Transfer resources once, or tear down any late result after abandonment.

    Python cannot cancel a native import. A single daemon loader is deliberately
    outside asyncio's executor, so timing out/cancelling it cannot make the GUI
    or loop shutdown wait indefinitely. No retry occurs within the same runtime.
    """
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    abandoned = threading.Event()
    lock, state = threading.Lock(), {'resources': None}

    def take_resources():
        with lock:
            resources, state['resources'] = state['resources'], None
            return resources

    def complete(error):
        resources = take_resources()
        if abandoned.is_set() or future.done():
            dispose(resources)
        else:
            future.set_result((resources, error))

    def work():
        resources, error = None, None
        try: resources = factory()
        except BaseException as exc:
            error = type(exc).__name__
        with lock:
            stopped = abandoned.is_set()
            if not stopped: state['resources'] = resources
        if stopped:
            dispose(resources)
            return
        try: loop.call_soon_threadsafe(complete, error)
        except RuntimeError: dispose(take_resources())  # The owning loop already closed.

    threading.Thread(target=work, name='jarvis-voice-startup', daemon=True).start()
    try:
        resources, error = await asyncio.wait_for(future, timeout)
        if error:
            print(f'[Boot] Voice unavailable ({error}); text chat remains available.', flush=True)
        return resources
    except (TimeoutError, asyncio.CancelledError) as error:
        abandoned.set()
        dispose(take_resources())
        if future.done() and not future.cancelled(): dispose(future.result()[0])
        if isinstance(error, asyncio.CancelledError): raise
        print(f'[Boot] Voice loading exceeded {timeout:g}s; continuing in text mode. Restart to retry voice.', flush=True)
        return None
