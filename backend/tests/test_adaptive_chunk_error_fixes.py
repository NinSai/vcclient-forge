"""Adaptive chunk controller + error Fix classification."""
from vcclient.domain.adaptive_chunk import AdaptiveChunkController
from vcclient.domain.error_fixes import classify_error
from vcclient.domain.updater import pick_asset


def test_steps_up_on_dropouts_with_sustain_and_cooldown():
    c = AdaptiveChunkController(enabled=True)
    times = [300.0] * 50  # all over 200ms chunk
    assert c.evaluate(now=0, chunk_sec=0.2, times_ms=times) is None
    pending = c.evaluate(now=6, chunk_sec=0.2, times_ms=times)
    assert pending and pending["chunk_sec"] == 0.25
    assert c.consume_pending() == pending
    # cooldown prevents immediate re-step
    assert c.evaluate(now=10, chunk_sec=0.25, times_ms=times) is None


def test_steps_down_with_headroom_and_manual_pause():
    c = AdaptiveChunkController(enabled=True)
    times = [20.0] * 50
    assert c.evaluate(now=0, chunk_sec=0.5, times_ms=times) is None
    pending = c.evaluate(now=31, chunk_sec=0.5, times_ms=times)
    assert pending and pending["chunk_sec"] == 0.4
    c.consume_pending()
    c.note_manual_change(now=100)
    assert c.evaluate(now=200, chunk_sec=0.4, times_ms=times) is None
    assert "manual" in c.status(0.4)["reason"]


def test_disabled_and_bounds():
    c = AdaptiveChunkController(enabled=False)
    assert c.evaluate(now=100, chunk_sec=0.2, times_ms=[999.0] * 50) is None
    c.enabled = True
    assert c.evaluate(now=100, chunk_sec=1.0, times_ms=[9999.0] * 50) is None  # at max


def test_classify_common_errors():
    cases = [
        ("device_not_found", "Audio device not found", "rescan_devices"),
        (None, "WinError 10048 port in use", "port_in_use"),
        (None, "model file corrupt", "redownload_model"),
        (None, "OBS connection refused", "reconnect_obs"),
        (None, "Plugin failed to load as VST3Plugin", "open_vst"),
        (None, "virtual cable missing", "vbcable_wizard"),
    ]
    for code, msg, fix_id in cases:
        fix = classify_error(code, msg)
        assert fix and fix["id"] == fix_id, (code, msg)
    assert classify_error(None, "something else entirely") is None


def test_updater_picks_planned_release_assets():
    release = {"assets": [
        {"name": "vcclient-win-x64-standard-v2.0.78-forge.0.8.0.7z", "browser_download_url": "https://x/1"},
        {"name": "vcclient-win-x64-standard-v2.0.78-forge.0.8.0.zip", "browser_download_url": "https://x/2"},
        {"name": "vcclient-linux-x64-standard-v2.0.78-forge.0.8.0.7z", "browser_download_url": "https://x/3"},
        {"name": "SHA256SUMS.txt", "browser_download_url": "https://x/4"},
    ]}
    package, checksum = pick_asset(release)
    assert package["name"].endswith(".zip")  # zip preferred
    assert checksum["name"] == "SHA256SUMS.txt"
