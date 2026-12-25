import ctypes
import sys
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from vcclient.logger import logger

_PROCESS_POWER_THROTTLING_INFO_CLASS = 4
_PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
_PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1
_PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION = 0x4
_ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
_HIGH_PRIORITY_CLASS = 0x00000080
_REALTIME_PRIORITY_CLASS = 0x00000100
_HIGHER_OR_EQUAL_PRIORITIES = (
    _ABOVE_NORMAL_PRIORITY_CLASS,
    _HIGH_PRIORITY_CLASS,
    _REALTIME_PRIORITY_CLASS,
)
_TIMER_RESOLUTION_MS = 1
_MMCSS_TASK_NAME = "Pro Audio"
_MACOS_QOS_CLASS_USER_INTERACTIVE = 0x21
# THREAD_PRIORITY_* values. TIME_CRITICAL (15) is deliberately never used:
# it can starve the UI and other apps for the whole session.
_THREAD_PRIORITY_VALUES = {"above_normal": 1, "highest": 2}
_AVRT_PRIORITY_HIGH = 1
_DUPLICATE_SAME_ACCESS = 0x2
_THREAD_PRIORITY_ERROR_RETURN = 0x7FFFFFFF


def _last_error() -> int:
    return int(getattr(ctypes, "get_last_error", lambda: 0)())


def _resolve_priority_options(enabled: bool | None, level: str | None) -> tuple[bool, str]:
    """Explicit args win; otherwise the persisted warm-up/audio settings.

    Imported lazily so ``main.py`` can import this module before the domain
    layer. Any failure falls back to the historical behaviour (enabled).
    """
    if enabled is not None and level is not None:
        return enabled, level
    try:
        from vcclient.domain.model_warmup import get_warmup_audio_settings

        settings = get_warmup_audio_settings()
        if enabled is None:
            enabled = settings.audio_thread_priority_enabled
        if level is None:
            level = settings.audio_priority_level
    except Exception as exc:  # settings must never break audio
        logger.debug("Audio priority settings unavailable, using defaults: %s", exc)
        enabled = True if enabled is None else enabled
        level = level or "highest"
    return bool(enabled), level if level in _THREAD_PRIORITY_VALUES else "highest"


def _windows_boost_current_thread(level: str) -> dict[str, Any] | None:
    """MMCSS "Pro Audio" + SetThreadPriority for the calling thread.

    Fail-safe: each step is independent, failures only log. Returns a record
    for :func:`_windows_unboost`, or None if nothing could be applied.
    """
    record: dict[str, Any] = {
        "mmcss_handle": None,
        "avrt": None,
        "kernel32": None,
        "prev_priority": None,
        "thread_handle": None,
    }
    try:
        avrt = ctypes.WinDLL("avrt", use_last_error=True)  # type: ignore[attr-defined]
        avrt.AvSetMmThreadCharacteristicsW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)]
        avrt.AvSetMmThreadCharacteristicsW.restype = ctypes.c_void_p
        avrt.AvRevertMmThreadCharacteristics.argtypes = [ctypes.c_void_p]
        avrt.AvRevertMmThreadCharacteristics.restype = ctypes.c_int
        task_index = ctypes.c_uint32(0)
        handle = avrt.AvSetMmThreadCharacteristicsW(_MMCSS_TASK_NAME, ctypes.byref(task_index))
        if handle:
            record["mmcss_handle"] = handle
            record["avrt"] = avrt
            try:
                avrt.AvSetMmThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
                avrt.AvSetMmThreadPriority.restype = ctypes.c_int
                if not avrt.AvSetMmThreadPriority(handle, _AVRT_PRIORITY_HIGH):
                    logger.debug("AvSetMmThreadPriority failed with Win32 error %d", _last_error())
            except (AttributeError, OSError) as exc:
                logger.debug("AvSetMmThreadPriority unavailable: %s", exc)
        else:
            logger.warning(
                "AvSetMmThreadCharacteristicsW(%s) failed with Win32 error %d",
                _MMCSS_TASK_NAME,
                _last_error(),
            )
    except (AttributeError, OSError) as exc:
        logger.warning("Failed to initialize Windows MMCSS APIs: %s", exc)

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.GetCurrentThread.argtypes = []
        kernel32.GetCurrentThread.restype = ctypes.c_void_p
        kernel32.GetThreadPriority.argtypes = [ctypes.c_void_p]
        kernel32.GetThreadPriority.restype = ctypes.c_int
        kernel32.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
        kernel32.SetThreadPriority.restype = ctypes.c_int
        thread = kernel32.GetCurrentThread()
        prev = kernel32.GetThreadPriority(thread)
        target = _THREAD_PRIORITY_VALUES[level]
        if prev != _THREAD_PRIORITY_ERROR_RETURN and prev < target:
            if kernel32.SetThreadPriority(thread, target):
                record["prev_priority"] = prev
                record["kernel32"] = kernel32
                # Duplicate the pseudo-handle so priority can be restored
                # from another thread (PortAudio callback threads).
                try:
                    kernel32.GetCurrentProcess.argtypes = []
                    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
                    kernel32.DuplicateHandle.argtypes = [
                        ctypes.c_void_p,
                        ctypes.c_void_p,
                        ctypes.c_void_p,
                        ctypes.POINTER(ctypes.c_void_p),
                        ctypes.c_uint32,
                        ctypes.c_int,
                        ctypes.c_uint32,
                    ]
                    kernel32.DuplicateHandle.restype = ctypes.c_int
                    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                    kernel32.CloseHandle.restype = ctypes.c_int
                    process = kernel32.GetCurrentProcess()
                    dup = ctypes.c_void_p()
                    if kernel32.DuplicateHandle(
                        process, thread, process, ctypes.byref(dup), 0, 0, _DUPLICATE_SAME_ACCESS
                    ):
                        record["thread_handle"] = dup.value
                except (AttributeError, OSError) as exc:
                    logger.debug("DuplicateHandle for audio thread failed: %s", exc)
            else:
                logger.warning("SetThreadPriority(%d) failed with Win32 error %d", target, _last_error())
    except (AttributeError, OSError) as exc:
        logger.warning("Failed to initialize Windows thread priority APIs: %s", exc)

    if record["mmcss_handle"] is None and record["prev_priority"] is None:
        return None
    return record


def _windows_unboost(record: dict[str, Any]) -> None:
    """Undo :func:`_windows_boost_current_thread`; safe from any thread."""
    kernel32 = record.get("kernel32")
    if kernel32 is not None and record.get("prev_priority") is not None:
        try:
            handle = record.get("thread_handle")
            if handle is None:
                handle = kernel32.GetCurrentThread()
            if not kernel32.SetThreadPriority(handle, record["prev_priority"]):
                logger.debug("Restoring thread priority failed with Win32 error %d", _last_error())
        except (AttributeError, OSError) as exc:
            logger.debug("Restoring thread priority failed: %s", exc)
    if kernel32 is not None and record.get("thread_handle") is not None:
        try:
            kernel32.CloseHandle(record["thread_handle"])
        except AttributeError, OSError:
            pass
    avrt, mmcss_handle = record.get("avrt"), record.get("mmcss_handle")
    if avrt is not None and mmcss_handle is not None:
        try:
            if not avrt.AvRevertMmThreadCharacteristics(mmcss_handle):
                logger.warning("AvRevertMmThreadCharacteristics failed with Win32 error %d", _last_error())
        except (AttributeError, OSError) as exc:
            logger.debug("AvRevertMmThreadCharacteristics failed: %s", exc)


# PortAudio callback threads are native threads we do not own; the first
# callback on each thread registers it, stop() releases all registrations.
_boost_tls = threading.local()
_boost_registry: dict[int, dict[str, Any]] = {}
_boost_registry_lock = threading.Lock()
_boost_generation = 0
_boost_accepting = True


def boost_current_audio_thread(enabled: bool | None = None, level: str | None = None) -> bool:
    """Boost the calling (PortAudio callback) thread once. No-op off Windows.

    Cheap after the first call per thread (thread-local generation check),
    so it is safe at the top of an audio callback. Toggling the setting
    applies to threads started after the change (next session).
    """
    if sys.platform != "win32":
        return False
    if getattr(_boost_tls, "generation", None) == _boost_generation:
        return bool(getattr(_boost_tls, "boosted", False))
    _boost_tls.generation = _boost_generation
    _boost_tls.boosted = False
    if not _boost_accepting:
        return False  # streams stopping; do not re-register after release
    resolved_enabled, resolved_level = _resolve_priority_options(enabled, level)
    if not resolved_enabled:
        return False
    record = _windows_boost_current_thread(resolved_level)
    if record is None:
        return False
    with _boost_registry_lock:
        _boost_registry[threading.get_ident()] = record
    _boost_tls.boosted = True
    return True


def release_boosted_audio_threads() -> None:
    """Revert every callback-thread boost (call when streams stop)."""
    global _boost_generation, _boost_accepting
    with _boost_registry_lock:
        records = list(_boost_registry.values())
        _boost_registry.clear()
        _boost_generation += 1
        _boost_accepting = False
    for record in records:
        _windows_unboost(record)


def begin_audio_thread_boost() -> None:
    """Allow callback threads to register again (call when streams start)."""
    global _boost_generation, _boost_accepting
    with _boost_registry_lock:
        records = list(_boost_registry.values())
        _boost_registry.clear()
        _boost_generation += 1
        _boost_accepting = True
    for record in records:  # leftovers from a previous session, if any
        _windows_unboost(record)


class _ProcessPowerThrottlingState(ctypes.Structure):
    _fields_ = [
        ("Version", ctypes.c_uint32),
        ("ControlMask", ctypes.c_uint32),
        ("StateMask", ctypes.c_uint32),
    ]


def disable_power_throttling() -> bool:
    """Opt the current process out of Windows 11 Power Throttling and EcoQoS.

    Applies EXECUTION_SPEED and IGNORE_TIMER_RESOLUTION separately so partial
    support on older Windows builds still disables execution speed throttling.
    """
    if sys.platform != "win32":
        return False

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_current_process = kernel32.GetCurrentProcess
        get_current_process.argtypes = []
        get_current_process.restype = ctypes.c_void_p

        set_process_information = kernel32.SetProcessInformation
        set_process_information.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        set_process_information.restype = ctypes.c_int
    except (AttributeError, OSError) as exc:
        logger.warning("Failed to resolve Windows power throttling APIs: %s", exc)
        return False

    process_handle = get_current_process()
    all_succeeded = True
    for flag in (
        _PROCESS_POWER_THROTTLING_EXECUTION_SPEED,
        _PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION,
    ):
        state = _ProcessPowerThrottlingState(
            Version=_PROCESS_POWER_THROTTLING_CURRENT_VERSION,
            ControlMask=flag,
            StateMask=0,
        )
        ok = set_process_information(
            process_handle,
            _PROCESS_POWER_THROTTLING_INFO_CLASS,
            ctypes.byref(state),
            ctypes.sizeof(state),
        )
        if not ok:
            err = ctypes.get_last_error()
            logger.warning("SetProcessInformation(mask=0x%x) failed with Win32 error %d", flag, err)
            all_succeeded = False

    return all_succeeded


def set_above_normal_priority() -> bool:
    """Raise the current Windows process priority to ABOVE_NORMAL without downgrading higher classes."""
    if sys.platform != "win32":
        return False

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_current_process = kernel32.GetCurrentProcess
        get_current_process.argtypes = []
        get_current_process.restype = ctypes.c_void_p

        get_priority_class = kernel32.GetPriorityClass
        get_priority_class.argtypes = [ctypes.c_void_p]
        get_priority_class.restype = ctypes.c_uint32

        set_priority_class = kernel32.SetPriorityClass
        set_priority_class.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        set_priority_class.restype = ctypes.c_int
    except (AttributeError, OSError) as exc:
        logger.warning("Failed to resolve Windows process priority APIs: %s", exc)
        return False

    process_handle = get_current_process()
    current_priority = get_priority_class(process_handle)
    if current_priority in _HIGHER_OR_EQUAL_PRIORITIES:
        return True
    if current_priority == 0:
        err = ctypes.get_last_error()
        logger.warning("GetPriorityClass failed with Win32 error %d", err)

    ok = set_priority_class(process_handle, _ABOVE_NORMAL_PRIORITY_CLASS)
    if not ok:
        err = ctypes.get_last_error()
        logger.warning("SetPriorityClass(0x%x) failed with Win32 error %d", _ABOVE_NORMAL_PRIORITY_CLASS, err)
        return False

    return True


@contextmanager
def realtime_audio_thread(enabled: bool | None = None, level: str | None = None) -> Iterator[None]:
    """Raise current thread to real-time scheduling QoS for the block.

    Windows: MMCSS "Pro Audio" + AvSetMmThreadPriority(HIGH) +
    SetThreadPriority (capped at THREAD_PRIORITY_HIGHEST) + 1 ms timer
    resolution, all restored on exit. macOS: User-Interactive QoS. Other
    platforms and ``enabled=False``: no-op. ``enabled``/``level`` default
    to the persisted audio-priority settings. Fail-safe throughout.
    """
    resolved_enabled, resolved_level = _resolve_priority_options(enabled, level)
    if not resolved_enabled:
        yield
        return
    if sys.platform == "darwin":
        libsystem = None
        prev_qos: tuple[int, int] | None = None
        try:
            libsystem = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            libsystem.pthread_self.argtypes = []
            libsystem.pthread_self.restype = ctypes.c_void_p
            libsystem.pthread_get_qos_class_np.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_uint),
                ctypes.POINTER(ctypes.c_int),
            ]
            libsystem.pthread_get_qos_class_np.restype = ctypes.c_int
            libsystem.pthread_set_qos_class_self_np.argtypes = [ctypes.c_uint, ctypes.c_int]
            libsystem.pthread_set_qos_class_self_np.restype = ctypes.c_int

            qos_val = ctypes.c_uint(0)
            rel_val = ctypes.c_int(0)
            if (
                libsystem.pthread_get_qos_class_np(
                    libsystem.pthread_self(), ctypes.byref(qos_val), ctypes.byref(rel_val)
                )
                == 0
                and qos_val.value != 0
            ):
                prev_qos = (int(qos_val.value), int(rel_val.value))
            libsystem.pthread_set_qos_class_self_np(_MACOS_QOS_CLASS_USER_INTERACTIVE, 0)
        except (AttributeError, OSError) as exc:
            logger.debug("Failed to set macOS thread QoS class: %s", exc)
        try:
            yield
        finally:
            if libsystem is not None and prev_qos is not None:
                try:
                    libsystem.pthread_set_qos_class_self_np(prev_qos[0], prev_qos[1])
                except (AttributeError, OSError) as exc:
                    logger.debug("Failed to restore macOS thread QoS class: %s", exc)
        return

    if sys.platform != "win32":
        yield
        return

    winmm = None
    timer_active = False

    try:
        winmm = ctypes.WinDLL("winmm", use_last_error=True)  # type: ignore[attr-defined]
        winmm.timeBeginPeriod.argtypes = [ctypes.c_uint32]
        winmm.timeBeginPeriod.restype = ctypes.c_uint32
        winmm.timeEndPeriod.argtypes = [ctypes.c_uint32]
        winmm.timeEndPeriod.restype = ctypes.c_uint32

        timer_res = winmm.timeBeginPeriod(_TIMER_RESOLUTION_MS)
        if timer_res == 0:
            timer_active = True
        else:
            logger.warning("timeBeginPeriod(%d) failed with MMRESULT %d", _TIMER_RESOLUTION_MS, timer_res)
    except (AttributeError, OSError) as exc:
        logger.warning("Failed to initialize Windows timer resolution APIs: %s", exc)

    record = _windows_boost_current_thread(resolved_level)

    try:
        yield
    finally:
        if record is not None:
            _windows_unboost(record)
        if timer_active and winmm is not None:
            end_res = winmm.timeEndPeriod(_TIMER_RESOLUTION_MS)
            if end_res != 0:
                logger.warning("timeEndPeriod(%d) failed with MMRESULT %d", _TIMER_RESOLUTION_MS, end_res)
