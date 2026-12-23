from __future__ import annotations

import json
import platform
from dataclasses import dataclass, field

import pytest

from watcherobot.distribution.events import ErrorCode, ProgressEvent
from watcherobot.distribution.marketplace import (
    MarketplaceError,
    load_official_marketplace,
)
from watcherobot.distribution.ports import CatalogDocument, HubNetworkError


CATALOG_COMMIT = "c" * 40
FIRST_COMMIT = "a" * 40
SECOND_COMMIT = "b" * 40
FIRST_SPACE = "alice/WatcherRobot-com.example.first"
SECOND_SPACE = "bob/WatcherRobot-com.example.second"


def _manifest(
    app_id: str,
    *,
    name: str,
    requires_watcherobot: str = ">=1.0,<2.0",
    extra: dict[str, object] | None = None,
) -> bytes:
    payload: dict[str, object] = {
        "schema_version": 2,
        "id": app_id,
        "name": name,
        "version": "1.2.3",
        "requires_watcherobot": requires_watcherobot,
        "dependencies": ["httpx>=0.28,<1"],
        "supported_host_platforms": ["windows", "macos"],
        "description": f"{name} description",
        "author": "Developer",
        "icon": "",
    }
    if extra:
        payload.update(extra)
    return json.dumps(payload).encode("utf-8")


@dataclass
class FakeMarketplaceHub:
    catalog: CatalogDocument
    manifests: dict[tuple[str, str], bytes] = field(default_factory=dict)
    failure: str = ""
    calls: list[tuple[str, object]] = field(default_factory=list)

    def read_public_catalog(self, *, repo_id: str, path: str) -> CatalogDocument:
        self.calls.append(("catalog", (repo_id, path)))
        if self.failure == "catalog":
            raise HubNetworkError("network unavailable")
        return self.catalog

    def read_public_catalog_directory(self, *, repo_id: str, prefix: str):
        from watcherobot.distribution.ports import CatalogDirectoryDocument

        self.calls.append(("catalog", (repo_id, prefix)))
        if self.failure == "catalog":
            raise HubNetworkError("network unavailable")
        raw = self.catalog.content
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return CatalogDirectoryDocument(
                commit=self.catalog.commit,
                files=((f"{prefix.strip('/')}/invalid.json", raw),),
            )
        if not isinstance(parsed, list):
            return CatalogDirectoryDocument(
                commit=self.catalog.commit,
                files=((f"{prefix.strip('/')}/invalid.json", raw),),
            )
        entries: list[tuple[str, bytes]] = []
        for idx, item in enumerate(parsed):
            if isinstance(item, dict) and isinstance(item.get("repo_id"), str) and "/WatcherRobot-" in item["repo_id"]:
                stem = item["repo_id"].split("/WatcherRobot-", 1)[1]
            else:
                stem = f"entry-{idx}"
            entries.append(
                (
                    f"{prefix.strip('/')}/{stem}.json",
                    json.dumps(item).encode("utf-8"),
                )
            )
        return CatalogDirectoryDocument(commit=self.catalog.commit, files=tuple(entries))

    def read_repository_file(
        self,
        *,
        repo_id: str,
        commit: str,
        path: str,
    ) -> bytes:
        self.calls.append(("file", (repo_id, commit, path)))
        if self.failure == repo_id:
            raise HubNetworkError("space unavailable")
        return self.manifests[(repo_id, commit)]


@dataclass
class RecordingEvents:
    events: list[ProgressEvent] = field(default_factory=list)

    def emit(self, event) -> None:
        assert isinstance(event, ProgressEvent)
        self.events.append(event)


def _catalog(entries: object) -> CatalogDocument:
    return CatalogDocument(
        content=json.dumps(entries).encode("utf-8"),
        commit=CATALOG_COMMIT,
    )


def test_empty_official_catalog_needs_no_login_or_space_reads() -> None:
    hub = FakeMarketplaceHub(catalog=_catalog([]))
    events = RecordingEvents()

    result = load_official_marketplace(provider="huggingface",
        hub=hub,
        events=events,
        watcherobot_version="1.5.0",
    )

    assert result.to_dict() == {
        "catalog_commit": CATALOG_COMMIT,
        "applications": [],
    }
    assert hub.calls == [
        (
            "catalog",
            ("Orulink/watcherobot-app-store", "apps/"),
        )
    ]
    assert [event.stage for event in events.events] == ["fetching_catalog"]


@pytest.mark.parametrize("provider", ["huggingface", "gitee"])
def test_schema_three_catalog_uses_daemon_protocol_not_application_sdk(provider: str) -> None:
    payload = json.loads(_manifest("com.example.first", name="First"))
    payload["schema_version"] = 3
    payload["requires_sdk"] = payload.pop("requires_watcherobot")
    payload["requires_daemon"] = {"application_protocol": ">=1,<2"}
    hub = FakeMarketplaceHub(
        catalog=_catalog([{"repo_id": FIRST_SPACE, "commit": FIRST_COMMIT}]),
        manifests={(FIRST_SPACE, FIRST_COMMIT): json.dumps(payload).encode()},
    )
    result = load_official_marketplace(
        provider=provider, hub=hub, watcherobot_version="0.1.9"
    )
    assert result.applications[0].compatible
    assert result.applications[0].schema_version == 3


def test_official_catalog_reads_each_manifest_at_its_fixed_commit() -> None:
    hub = FakeMarketplaceHub(
        catalog=_catalog(
            [
                {"repo_id": FIRST_SPACE, "commit": FIRST_COMMIT},
                {"repo_id": SECOND_SPACE, "commit": SECOND_COMMIT},
            ]
        ),
        manifests={
            (FIRST_SPACE, FIRST_COMMIT): _manifest(
                "com.example.first",
                name="First",
            ),
            (SECOND_SPACE, SECOND_COMMIT): _manifest(
                "com.example.second",
                name="Second",
                requires_watcherobot=">=2.0,<3.0",
            ),
        },
    )

    result = load_official_marketplace(provider="huggingface",
        hub=hub,
        watcherobot_version="1.5.0",
    )

    assert result.catalog_commit == CATALOG_COMMIT
    assert [app.app_id for app in result.applications] == [
        "com.example.first",
        "com.example.second",
    ]
    assert [app.compatible for app in result.applications] == [True, False]
    from watcherobot.distribution.visual_templates import (
        default_app_cover_data_url,
        default_app_icon_data_url,
    )

    first = result.applications[0].to_dict()
    assert first == {
        "repo_id": FIRST_SPACE,
        "commit": FIRST_COMMIT,
        "source_url": (
            f"https://huggingface.co/spaces/{FIRST_SPACE}/tree/{FIRST_COMMIT}"
        ),
        "schema_version": 2,
        "id": "com.example.first",
        "name": "First",
        "version": "1.2.3",
        "requires_watcherobot": ">=1.0,<2.0",
        "dependencies": ["httpx>=0.28,<1"],
        "supported_host_platforms": ["windows", "macos"],
        "description": "First description",
        "author": "Developer",
        "icon": "",
        "images": [],
        "visual_template_category": "general",
        "compatible": True,
        "host_compatible": platform.system() in {"Windows", "Darwin"},
    }
    assert result.to_dict()["visual_templates"] == {
        "general": {
            "app_icon_data_url": default_app_icon_data_url("general"),
            "app_cover_data_url": default_app_cover_data_url("general"),
        }
    }
    assert hub.calls[1:] == [
        ("file", (FIRST_SPACE, FIRST_COMMIT, "app.json")),
        ("file", (SECOND_SPACE, SECOND_COMMIT, "app.json")),
    ]


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        b"{}",
        json.dumps(
            [
                {"repo_id": FIRST_SPACE, "commit": FIRST_COMMIT},
                {"repo_id": FIRST_SPACE, "commit": SECOND_COMMIT},
            ]
        ).encode("utf-8"),
        json.dumps(
            [{"repo_id": FIRST_SPACE, "commit": "main"}]
        ).encode("utf-8"),
    ],
)
def test_invalid_official_catalog_stops_before_space_reads(content: bytes) -> None:
    hub = FakeMarketplaceHub(
        catalog=CatalogDocument(content=content, commit=CATALOG_COMMIT)
    )

    with pytest.raises(MarketplaceError) as captured:
        load_official_marketplace(provider="huggingface", hub=hub, watcherobot_version="1.5.0")

    assert captured.value.code is ErrorCode.CATALOG_INVALID
    assert [name for name, _ in hub.calls] == ["catalog"]


def test_invalid_fixed_manifest_has_catalog_error_with_source_details() -> None:
    hub = FakeMarketplaceHub(
        catalog=_catalog(
            [{"repo_id": FIRST_SPACE, "commit": FIRST_COMMIT}]
        ),
        manifests={
            (FIRST_SPACE, FIRST_COMMIT): _manifest(
                "com.example.first",
                name="First",
                extra={"unknown": "field"},
            )
        },
    )

    with pytest.raises(MarketplaceError) as captured:
        load_official_marketplace(provider="huggingface", hub=hub, watcherobot_version="1.5.0")

    assert captured.value.code is ErrorCode.CATALOG_INVALID
    assert captured.value.details == {
        "repo_id": FIRST_SPACE,
        "commit": FIRST_COMMIT,
    }


def test_manifest_id_must_match_the_reviewed_space_name() -> None:
    hub = FakeMarketplaceHub(
        catalog=_catalog(
            [{"repo_id": FIRST_SPACE, "commit": FIRST_COMMIT}]
        ),
        manifests={
            (FIRST_SPACE, FIRST_COMMIT): _manifest(
                "com.example.different",
                name="Different",
            )
        },
    )

    with pytest.raises(MarketplaceError) as captured:
        load_official_marketplace(provider="huggingface", hub=hub, watcherobot_version="1.5.0")

    assert captured.value.code is ErrorCode.CATALOG_INVALID
    assert captured.value.details["id"] == "com.example.different"


@pytest.mark.parametrize("failure", ["catalog", FIRST_SPACE])
def test_public_hub_failure_has_stable_remote_error(failure: str) -> None:
    hub = FakeMarketplaceHub(
        catalog=_catalog(
            [{"repo_id": FIRST_SPACE, "commit": FIRST_COMMIT}]
        ),
        manifests={
            (FIRST_SPACE, FIRST_COMMIT): _manifest(
                "com.example.first",
                name="First",
            )
        },
        failure=failure,
    )

    with pytest.raises(MarketplaceError) as captured:
        load_official_marketplace(provider="huggingface", hub=hub, watcherobot_version="1.5.0")

    assert captured.value.code is ErrorCode.REMOTE_ERROR
    assert "network unavailable" not in str(captured.value)


def test_catalog_rate_limit_keeps_a_distinct_error_code():
    from watcherobot.distribution.ports import HubRateLimitError
    class LimitedHub:
        def read_public_catalog_directory(self, **kwargs):
            raise HubRateLimitError('private transport detail')
    with pytest.raises(MarketplaceError) as captured:
        load_official_marketplace(provider='gitee', hub=LimitedHub())
    assert captured.value.code == ErrorCode.RATE_LIMITED
    assert 'private' not in str(captured.value)


def test_marketplace_preserves_http_status_without_remote_body():
    from watcherobot.distribution.ports import HubRateLimitError
    class LimitedHub:
        def read_public_catalog_directory(self, **kwargs):
            raise HubRateLimitError('private remote body', http_status=403)
    with pytest.raises(MarketplaceError) as caught:
        load_official_marketplace(provider='gitee', hub=LimitedHub())
    assert caught.value.details == {'http_status': 403, 'stage': 'fetching_catalog'}
    assert 'private remote body' not in str(caught.value)


@pytest.mark.parametrize("provider", ["gitee", "huggingface"])
def test_marketplace_embeds_icon_using_selected_hub_and_reviewed_commit(provider):
    import base64
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"/>'

    class IconHub(FakeMarketplaceHub):
        def read_repository_file(self, *, repo_id, commit, path):
            if path == "assets/icon.svg":
                self.calls.append(("file", (repo_id, commit, path)))
                return svg
            return super().read_repository_file(repo_id=repo_id, commit=commit, path=path)

    hub = IconHub(catalog=_catalog([{"repo_id": FIRST_SPACE, "commit": FIRST_COMMIT}]),
                  manifests={(FIRST_SPACE, FIRST_COMMIT): _manifest("com.example.first", name="First", extra={"icon": "assets/icon.svg"})})
    result = load_official_marketplace(provider=provider, hub=hub, watcherobot_version="1.5.0")
    assert result.to_dict()["applications"][0]["icon_data_url"] == "data:image/svg+xml;base64," + base64.b64encode(svg).decode()
    assert hub.calls[-1] == ("file", (FIRST_SPACE, FIRST_COMMIT, "assets/icon.svg"))
