"""Regression tests for Experimental SDK core RTC + hidden built-in demo RTC surfaces."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

import watcherobot.application as application_pkg
import watcherobot.application.rtc as application_rtc_mod
from watcherobot.application import ApplicationContext
from watcherobot.robot import WatcheRobot


ROOT = Path(__file__).resolve().parents[2]
BUNDLED_APPS_JSON = ROOT / "src" / "watcherobot" / "bundled-apps.json"
MEDIA_LAB_ROOT = ROOT / "examples" / "sdk_media_lab"

EXPERIMENTAL_RTC_EXPORTS = (
    "ApplicationRtc",
    "RTC_PROTOCOL",
    "RTC_AUDIO_CAPABILITY",
    "RTC_VIDEO_CAPABILITY",
    "RtcSessionRejectedError",
)
DISABLED_RTC_EXPORTS = EXPERIMENTAL_RTC_EXPORTS

EXCLUDED_RTC_BUNDLED_FILES = {
    "web/RNNOISE-LICENSE.txt",
    "web/RNNOISE-NOTICE.md",
    "web/RNNOISE-UPSTREAM-LICENSE.txt",
    "web/combined-scene.mjs",
    "web/mjpeg-chunk-reassembly.mjs",
    "web/mjpeg-transport.mjs",
    "web/rnnoise-vendor.mjs",
    "web/rtc-audio-capture.mjs",
    "web/rtc-audio-diagnostic.mjs",
    "web/rtc-audio-health.mjs",
    "web/rtc-audio-latency.mjs",
    "web/rtc-connection-recovery.mjs",
    "web/rtc-echo-probe.mjs",
    "web/rtc-noise-core.mjs",
    "web/rtc-noise-playback.mjs",
    "web/rtc-noise-worklet.mjs",
    "web/rtc-test-speech.mjs",
    "web/video-feedback.mjs",
    "web/video-frame-queue.mjs",
}


class _MinimalTransportStub:
    capabilities: tuple[str, ...] = ()
    device_info: dict[str, object] = {}
    resource_snapshot: dict[str, object] = {}
    resource_baseline: dict[str, object] = {}
    resource_history: list[dict[str, object]] = []

    def set_callbacks(self, *_callbacks: object) -> None:
        return None

    def set_desktop_callback(self, _callback: object) -> None:
        return None

    def add_message_listener(self, _callback: object) -> None:
        return None

    def remove_message_listener(self, _callback: object) -> None:
        return None

    def close(self) -> None:
        return None


def _load_media_lab_service_module():
    spec = importlib.util.spec_from_file_location(
        "sdk_media_lab_service_disabled_check",
        MEDIA_LAB_ROOT / "service.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("symbol", EXPERIMENTAL_RTC_EXPORTS)
def test_application_package_exports_experimental_rtc_symbols(symbol: str) -> None:
    assert hasattr(application_pkg, symbol)
    assert symbol in application_pkg.__all__


@pytest.mark.parametrize("symbol", EXPERIMENTAL_RTC_EXPORTS)
def test_application_rtc_module_exposes_experimental_symbols(symbol: str) -> None:
    assert hasattr(application_rtc_mod, symbol)
    assert "Experimental" in (application_rtc_mod.__doc__ or "")


def test_application_context_exposes_experimental_rtc_attribute() -> None:
    context = ApplicationContext(app_id="test_app", transport=_MinimalTransportStub())  # type: ignore[arg-type]
    assert isinstance(context.rtc, application_rtc_mod.ApplicationRtc)
    assert "Experimental" in (application_rtc_mod.ApplicationRtc.__doc__ or "")


def test_robot_exposes_experimental_resource_rtc_baseline() -> None:
    assert hasattr(WatcheRobot, "resource_rtc_baseline")
    assert "Experimental" in (WatcheRobot.resource_rtc_baseline.__doc__ or "")


def test_bundled_sdk_test_bench_excludes_rtc_frontend_assets() -> None:
    catalog = json.loads(BUNDLED_APPS_JSON.read_text(encoding="utf-8"))
    files = set(catalog["sdk-test-bench"]["files"])
    assert files.isdisjoint(EXCLUDED_RTC_BUNDLED_FILES)


def test_sdk_media_lab_runs_without_rtc_and_hides_rtc_routes_and_panels(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    service_module = _load_media_lab_service_module()

    class _FakeAnimation:
        available_ids: tuple[str, ...] = ()

    class _FakeRobot:
        capabilities = ("audio", "camera", "microphone", "motion", "light", "animation")
        device_info = {"device_id": "watcher-01", "animations": []}
        resource_snapshot: dict[str, object] = {}
        resource_snapshot_received_at = None
        resource_baseline: dict[str, object] = {}
        resource_history: list[dict[str, object]] = []
        audio = object()
        camera = object()
        microphone = object()
        motion = object()
        light = object()
        animation = _FakeAnimation()
        vision = object()

        def refresh_device_info(self, *, timeout: float = 1.0) -> dict[str, object]:
            return dict(self.device_info)

    service = service_module.MediaLabService(
        robot=_FakeRobot(),
        artifacts_dir=tmp_path / "artifacts",
        sample_audio=MEDIA_LAB_ROOT / "assets" / "sample_speech.wav",
        device_status_provider=lambda: {"online": False, "state": "disconnected"},
        device_pairer=lambda _code, _ip=None: {"accepted": True},
    )
    app = service_module.create_web_app(service, web_root=MEDIA_LAB_ROOT / "web")
    route_paths = {getattr(route, "path", "") for route in app.routes}
    assert not any(
        path.startswith(("/api/rtc/", "/api/video/", "/api/diagnostics/rtc-"))
        for path in route_paths
    )

    with TestClient(app) as client:
        index_response = client.get("/")
        assert index_response.status_code == 200
        html = re.sub(r"<!--.*?-->", "", index_response.text, flags=re.DOTALL)
        assert 'id="scenePanel"' not in html
        assert 'id="liveVideoPanel"' not in html
        assert 'id="rtcAudioPanel"' not in html
        # Ordinary non-RTC controls remain available.
        assert 'id="pairingPanel"' in html
        assert 'id="concurrencyStation"' in html
        assert 'id="faceTrackingPanel"' in html
        assert 'id="inferencePanel"' in html

        status_response = client.get("/api/status")
        assert status_response.status_code == 200
        assert "rtc" not in status_response.json()


def test_robot_intercom_entrypoint_reports_clear_disabled_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import sys

    intercom_root = ROOT / "examples" / "robot_intercom"
    spec = importlib.util.spec_from_file_location(
        "robot_intercom_app_disabled_check",
        intercom_root / "app.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    leaked_names = ("service", "local_http")
    saved_modules = {name: sys.modules.get(name) for name in leaked_names}
    for name in leaked_names:
        sys.modules.pop(name, None)
    monkeypatch.syspath_prepend(str(intercom_root))
    try:
        spec.loader.exec_module(module)
        with pytest.raises(RuntimeError, match="temporarily unavailable"):
            asyncio.run(module.main())
    finally:
        for name, previous in saved_modules.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
