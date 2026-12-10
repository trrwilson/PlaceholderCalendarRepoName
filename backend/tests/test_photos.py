"""Photo stream: OneDrive delta source (mocked Graph via respx), the capped disk
cache, the sync service, and the LAN / privacy gates on /api/photos. No live
Graph calls (AGENTS.md) — `scripts/verify_photo_source.py` covers the real account.
"""

from __future__ import annotations

import asyncio
from datetime import datetime

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

import app.api as api
from app.config import get_settings
from app.main import app
from app.models import PhotoItem
from app.photos.cache import PhotoCache
from app.photos.onedrive import GRAPH, NeedsSignIn, OneDriveFolderSource, Throttled, to_photo
from app.photos.service import PhotoStreamService

FOLDER = "FOLDER!1"
DELTA = f"{GRAPH}/me/drive/items/{FOLDER}/delta"


def _photo(item_id: str, ctag: str = "c1", taken: str | None = "2026-07-04T18:00:00Z") -> dict:
    raw = {
        "id": item_id,
        "name": f"{item_id}.jpg",
        "cTag": ctag,
        "file": {"mimeType": "image/jpeg"},
        "image": {"width": 4032, "height": 3024},
        "parentReference": {"id": FOLDER},
    }
    if taken:
        raw["photo"] = {"takenDateTime": taken}
    return raw


def _source(client: httpx.Client) -> OneDriveFolderSource:
    return OneDriveFolderSource(
        token_provider=lambda: "token",
        folder_path="Pictures/Mission Control",
        rendition="c2560x1440",
        client=client,
    )


def _thumb(item_id: str) -> str:
    return f"{GRAPH}/me/drive/items/{item_id}/thumbnails/0/c2560x1440/content"


def _list_fields(
    fields: dict | None = None, status: int = 200, description: str | None = None
) -> None:
    """Mock the per-photo lookup (caption, place name, owner tags)."""
    body = {"id": "x", "description": description, "listItem": {"fields": fields or {}}}
    respx.get(url__regex=rf"^{GRAPH}/me/drive/items/[^/?]+\?").mock(
        return_value=httpx.Response(status, json=body)
    )


# -- source --------------------------------------------------------------------


def test_to_photo_skips_folders_and_videos() -> None:
    assert to_photo({"id": "f", "name": "sub", "folder": {}}) is None
    assert to_photo({"id": "v", "name": "v.mp4", "file": {"mimeType": "video/mp4"}}) is None
    item = to_photo(_photo("a"))
    assert item is not None and item.width == 4032 and item.version == "c1"
    assert item.taken_at is not None and item.taken_at.tzinfo is None  # naive local


def test_to_photo_maps_caption_and_camera_metadata() -> None:
    raw = _photo("a") | {
        "description": "  Hiking the PCT  ",
        "size": 2_500_000,
        "createdDateTime": "2026-11-20T00:10:00Z",
        "location": {"latitude": 47.6, "longitude": -122.3},
        "photo": {
            "takenDateTime": "2018-04-23T17:00:48Z",
            "cameraMake": "samsung",
            "cameraModel": "SM-G960U",
            "fNumber": 1.7,
            "exposureNumerator": 1,
            "exposureDenominator": 120,
            "iso": 50,
            "focalLength": 4.3,
        },
    }
    item = to_photo(raw)
    assert item is not None
    assert item.caption == "Hiking the PCT"
    assert (item.latitude, item.longitude) == (47.6, -122.3)
    assert (item.camera_make, item.camera_model, item.iso) == ("samsung", "SM-G960U", 50)
    assert item.exposure_seconds == pytest.approx(1 / 120)
    assert (item.original_type, item.original_bytes) == ("image/jpeg", 2_500_000)
    assert item.added_at is not None and item.added_at.tzinfo is None
    blank = to_photo(_photo("b") | {"description": "   "})
    assert blank is not None and blank.caption is None and blank.exposure_seconds is None


def test_parse_place_short_and_full() -> None:
    from app.photos.onedrive import parse_place

    assert parse_place("Ireland    Co Dublin    Dublin") == (
        "Dublin, Ireland",
        "Dublin, Co Dublin, Ireland",
    )
    assert parse_place("France") == ("France", "France")
    assert parse_place("") == (None, None)


@respx.mock
def test_delta_adds_caption_place_and_owner_tags_per_item() -> None:
    # Delta itself never carries `description`; the per-item lookup supplies it.
    _list_fields(
        {"MediaServiceLocation": "Ireland    Co Dublin    Dublin", "UserAddedTags": "Crumb, Dog"},
        description="Crumb's annual birthday pic!",
    )
    respx.get(DELTA).mock(
        return_value=httpx.Response(200, json={"value": [_photo("a")], "@odata.deltaLink": "d"})
    )
    with httpx.Client() as client:
        [item] = _source(client).changes(FOLDER, None).upserts
    assert (item.place, item.place_detail) == ("Dublin, Ireland", "Dublin, Co Dublin, Ireland")
    assert item.tags == ["Crumb", "Dog"]
    assert item.caption == "Crumb's annual birthday pic!"


@respx.mock
def test_initial_delta_pages_and_returns_delta_link() -> None:
    _list_fields()
    respx.get(DELTA).mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [{"id": FOLDER, "folder": {}}, _photo("a")],
                "@odata.nextLink": f"{GRAPH}/page2",
            },
        )
    )
    respx.get(f"{GRAPH}/page2").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [_photo("b"), {"id": "x", "deleted": {}}],
                "@odata.deltaLink": f"{GRAPH}/delta-next",
            },
        )
    )
    with httpx.Client() as client:
        result = _source(client).changes(FOLDER, None)
    assert result.full is True
    assert [p.id for p in result.upserts] == ["a", "b"]
    assert result.deleted == {"x"}
    assert result.delta_link == f"{GRAPH}/delta-next"


@respx.mock
def test_410_restarts_as_full_enumeration() -> None:
    _list_fields(status=404)  # best-effort: a failed lookup just omits place
    respx.get(f"{GRAPH}/stale").mock(
        return_value=httpx.Response(
            410,
            headers={"Location": f"{GRAPH}/fresh"},
            json={"error": {"code": "resyncRequired"}},
        )
    )
    respx.get(f"{GRAPH}/fresh").mock(
        return_value=httpx.Response(
            200, json={"value": [_photo("a")], "@odata.deltaLink": f"{GRAPH}/d2"}
        )
    )
    with httpx.Client() as client:
        result = _source(client).changes(FOLDER, f"{GRAPH}/stale")
    assert result.full is True and [p.id for p in result.upserts] == ["a"]


@respx.mock
def test_throttle_and_auth_errors_are_typed() -> None:
    respx.get(f"{GRAPH}/t").mock(return_value=httpx.Response(429, headers={"Retry-After": "7"}))
    respx.get(f"{GRAPH}/u").mock(return_value=httpx.Response(401))
    with httpx.Client() as client:
        with pytest.raises(Throttled) as throttled:
            _source(client).changes(FOLDER, f"{GRAPH}/t")
        assert throttled.value.retry_after == 7
        with pytest.raises(NeedsSignIn):
            _source(client).changes(FOLDER, f"{GRAPH}/u")


# -- cache ---------------------------------------------------------------------


def _item(item_id: str, version: str = "v1", taken: datetime | None = None) -> PhotoItem:
    return PhotoItem(id=item_id, name=f"{item_id}.jpg", version=version, taken_at=taken)


def test_cache_caps_and_survives_reload(tmp_path) -> None:
    cache = PhotoCache(tmp_path, max_items=2, max_bytes=10)
    assert cache.put(_item("a"), b"1234")
    assert cache.put(_item("b"), b"1234")
    assert not cache.put(_item("c"), b"1")  # item cap
    assert cache.put(_item("a", "v2"), b"123456")  # replacing doesn't count itself
    assert not cache.put(_item("b", "v2"), b"12345")  # byte cap
    (tmp_path / "orphan.jpg").write_bytes(b"x")

    reloaded = PhotoCache(tmp_path, max_items=2, max_bytes=10)
    reloaded.load()
    assert {p.id: p.version for p in reloaded.photos()} == {"a": "v2", "b": "v1"}
    assert not (tmp_path / "orphan.jpg").exists()
    assert reloaded.path_for("a").read_bytes() == b"123456"


def test_cache_corrupt_manifest_starts_empty(tmp_path) -> None:
    (tmp_path / "manifest.json").write_text("{not json")
    cache = PhotoCache(tmp_path, max_items=5, max_bytes=100)
    cache.load()
    assert cache.photos() == []


# -- service -------------------------------------------------------------------


class FakeSource:
    def __init__(self) -> None:
        self.rounds: list = []
        self.fail_fetch: set[str] = set()
        self.fetched: list[str] = []
        self.links_seen: list[str | None] = []

    def resolve_folder(self) -> str:
        return FOLDER

    def changes(self, folder_id: str, delta_link: str | None):
        self.links_seen.append(delta_link)
        return self.rounds.pop(0)

    def fetch(self, photo_id: str) -> bytes:
        from app.photos.onedrive import PhotoSourceError

        self.fetched.append(photo_id)
        if photo_id in self.fail_fetch:
            raise PhotoSourceError("boom")
        return b"jpeg-" + photo_id.encode()


def _service(tmp_path, source: FakeSource, **kw) -> PhotoStreamService:
    cache = PhotoCache(tmp_path, max_items=kw.pop("max_items", 50), max_bytes=10_000)
    return PhotoStreamService(source=source, cache=cache, source_key="k", interval_seconds=60, **kw)


def test_service_full_then_incremental(tmp_path) -> None:
    from app.photos.onedrive import DeltaResult

    source = FakeSource()
    source.rounds = [
        DeltaResult(upserts=[_item("a"), _item("b")], delta_link="L1", full=True),
        DeltaResult(upserts=[_item("a", "v2")], deleted={"b"}, delta_link="L2"),
        DeltaResult(delta_link="L3"),
    ]
    service = _service(tmp_path, source)
    assert service.sync_once() is True
    assert service.sync_once() is True
    assert {p.id: p.version for p in service.snapshot().photos} == {"a": "v2"}
    assert service.sync_once() is False
    assert source.links_seen == [None, "L1", "L2"]
    assert source.fetched == ["a", "b", "a"]
    assert service.snapshot().status == "ok"


def test_caption_edit_updates_metadata_without_redownload(tmp_path) -> None:
    from app.photos.onedrive import DeltaResult

    source = FakeSource()
    source.rounds = [
        DeltaResult(upserts=[_item("a")], delta_link="L1", full=True),
        # Same version (bytes unchanged), new caption: an eTag-only change.
        DeltaResult(
            upserts=[_item("a").model_copy(update={"caption": "Sunrise"})], delta_link="L2"
        ),
    ]
    service = _service(tmp_path, source)
    assert service.sync_once() is True
    assert service.sync_once() is True  # counts as a change, so the kiosk is pushed
    assert service.snapshot().photos[0].caption == "Sunrise"
    assert source.fetched == ["a"]


def test_failed_download_does_not_advance_delta_link(tmp_path) -> None:
    from app.photos.onedrive import DeltaResult

    source = FakeSource()
    source.fail_fetch = {"b"}
    source.rounds = [
        DeltaResult(upserts=[_item("a"), _item("b")], delta_link="L1", full=True),
        DeltaResult(upserts=[_item("a"), _item("b")], delta_link="L1b", full=True),
    ]
    service = _service(tmp_path, source)
    service.sync_once()
    source.fail_fetch = set()
    service.sync_once()
    assert source.links_seen == [None, None]  # L1 was never stored
    assert source.fetched == ["a", "b", "b"]  # "a" not re-downloaded
    assert service.cache.load_state()["delta_link"] == "L1b"


def test_full_resync_evicts_unseen_and_cap_keeps_newest(tmp_path) -> None:
    from app.photos.onedrive import DeltaResult

    source = FakeSource()
    old, new = datetime(2020, 1, 1), datetime(2026, 1, 1)
    source.rounds = [
        DeltaResult(
            upserts=[_item("old", taken=old), _item("new", taken=new)], delta_link="L", full=True
        ),
        DeltaResult(upserts=[_item("other")], delta_link="L2", full=True),
    ]
    service = _service(tmp_path, source, max_items=1)
    service.sync_once()
    assert [p.id for p in service.snapshot().photos] == ["new"]
    service.sync_once()
    assert [p.id for p in service.snapshot().photos] == ["other"]


def test_sign_in_failure_is_status_not_exception(tmp_path) -> None:
    class NoAuth(FakeSource):
        def resolve_folder(self) -> str:
            raise NeedsSignIn("nope")

    service = _service(tmp_path, NoAuth())
    assert service.sync_once() is False
    assert service.snapshot().status == "needs_sign_in"


def test_run_broadcasts_after_change(tmp_path) -> None:
    from app.photos.onedrive import DeltaResult

    sent = []

    async def broadcast(message) -> None:
        sent.append(message)
        await service.stop()

    source = FakeSource()
    source.rounds = [DeltaResult(upserts=[_item("a")], delta_link="L", full=True)]
    service = _service(tmp_path, source, broadcast=broadcast)
    asyncio.run(asyncio.wait_for(service.run(), timeout=5))
    assert sent and sent[0].type == "photos" and sent[0].photos.photos[0].id == "a"


# -- API -----------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("MISSION_CONTROL_ALLOW_REMOTE_AUTH", "true")
    get_settings.cache_clear()
    yield TestClient(app)
    get_settings.cache_clear()


def test_api_disabled(client: TestClient) -> None:
    body = client.get("/api/photos").json()
    assert body["enabled"] is False and body["status"] == "disabled"
    assert client.get("/api/photos/a").status_code == 409


def test_api_enabled_serves_cache_and_gates_sync(
    client: TestClient, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path, FakeSource())
    service.cache.put(_item("a"), b"jpeg-a")
    monkeypatch.setattr(api, "get_photo_service", lambda: service)

    body = client.get("/api/photos").json()
    assert body["enabled"] is True and body["photos"][0]["id"] == "a"
    image = client.get("/api/photos/a")
    assert image.status_code == 200 and image.content == b"jpeg-a"
    assert client.get("/api/photos/missing").status_code == 404
    assert client.post("/api/photos/sync").status_code == 202

    monkeypatch.setattr(api, "_require_unlocked", _locked)
    assert client.post("/api/photos/sync").status_code == 423


def _locked() -> None:
    from fastapi import HTTPException

    raise HTTPException(status_code=423, detail="locked")


def test_api_rejects_remote_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MISSION_CONTROL_ALLOW_REMOTE_AUTH", "false")
    get_settings.cache_clear()
    remote = TestClient(app, client=("8.8.8.8", 1234))
    assert remote.get("/api/photos").status_code == 403
    get_settings.cache_clear()


def test_sign_in_requests_files_read_only_when_photos_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.calendar.outlook_personal import sign_in_scopes

    get_settings.cache_clear()
    assert "Files.Read" not in sign_in_scopes(get_settings())
    monkeypatch.setenv("MISSION_CONTROL_PHOTOS_ENABLED", "true")
    get_settings.cache_clear()
    assert sign_in_scopes(get_settings()) == ["Calendars.Read", "Files.Read"]
    get_settings.cache_clear()


def test_request_sync_threadsafe_wakes_the_loop_from_another_thread() -> None:
    import threading

    import app.photos as photos

    class FakeService:
        def __init__(self) -> None:
            self.calls = 0

        def request_sync(self) -> None:
            self.calls += 1

    photos.request_sync_threadsafe()  # not started: a silent no-op

    async def scenario() -> int:
        service = FakeService()
        photos._service, photos._loop = service, asyncio.get_running_loop()
        worker = threading.Thread(target=photos.request_sync_threadsafe)
        worker.start()
        worker.join()
        await asyncio.sleep(0)
        return service.calls

    try:
        assert asyncio.run(scenario()) == 1
    finally:
        photos._reset_for_tests()


# -- kiosk overrides ------------------------------------------------------------


def test_overrides_hide_survive_reload_and_unhide_deletes(tmp_path) -> None:
    from app.photos.overrides import PhotoOverrides

    path = tmp_path / "o.json"
    overrides = PhotoOverrides(path)
    overrides.set_hidden(_item("a"), True)
    assert PhotoOverrides(path).hidden_ids() == {"a"}
    overrides.set_hidden(_item("a"), False)
    assert PhotoOverrides(path).hidden_ids() == set()


def test_overrides_orphans_linger_then_expire(tmp_path) -> None:
    from datetime import date, timedelta

    from app.photos.overrides import PhotoOverrides

    today = [date(2026, 12, 1)]
    overrides = PhotoOverrides(tmp_path / "o.json", today=lambda: today[0])
    overrides.set_hidden(_item("a"), True)
    assert overrides.reconcile([]) is False  # removed upstream: kept, harmless
    assert overrides.hidden_ids() == {"a"}
    today[0] += timedelta(days=31)
    assert overrides.reconcile([]) is True
    assert overrides.hidden_ids() == set()


def test_overrides_follow_a_reuploaded_twin(tmp_path) -> None:
    from app.photos.overrides import PhotoOverrides

    taken = datetime(2026, 7, 4, 18)
    overrides = PhotoOverrides(tmp_path / "o.json")
    overrides.set_hidden(_item("a", taken=taken), True)
    twin = PhotoItem(id="b", name="a.jpg", version="v1", taken_at=taken)
    assert overrides.reconcile([twin]) is True  # the hidden id moved: snapshot changes
    assert overrides.hidden_ids() == {"b"}
    # Undated photos are never re-attached by name alone.
    overrides.set_hidden(_item("c"), True)
    assert overrides.reconcile([twin, PhotoItem(id="d", name="c.jpg", version="v1")]) is False
    assert overrides.hidden_ids() == {"b", "c"}


def test_corrupt_overrides_start_empty(tmp_path) -> None:
    from app.photos.overrides import PhotoOverrides

    (tmp_path / "o.json").write_text("{nope")
    assert PhotoOverrides(tmp_path / "o.json").hidden_ids() == set()


def test_api_override_hides_pushes_and_gates(
    client: TestClient, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.photos.overrides import PhotoOverrides

    pushed: list = []

    async def broadcast(message) -> None:
        pushed.append(message)

    service = _service(
        tmp_path, FakeSource(), overrides=PhotoOverrides(tmp_path / "o.json"), broadcast=broadcast
    )
    service.cache.put(_item("a"), b"jpeg-a")
    monkeypatch.setattr(api, "get_photo_service", lambda: service)

    assert client.put("/api/photos/a/override", json={"hidden": True}).status_code == 200
    assert client.get("/api/photos").json()["photos"][0]["hidden"] is True
    assert pushed and pushed[-1].photos.photos[0].hidden is True
    assert client.put("/api/photos/zz/override", json={"hidden": True}).status_code == 404
    assert client.put("/api/photos/a/override", json={"hidden": False}).status_code == 200
    assert client.get("/api/photos").json()["photos"][0]["hidden"] is False

    monkeypatch.setattr(api, "_require_unlocked", _locked)
    assert client.put("/api/photos/a/override", json={"hidden": True}).status_code == 423


# -- browser thumbnails -----------------------------------------------------------


def _jpeg(width: int, height: int) -> bytes:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "teal").save(buffer, "JPEG")
    return buffer.getvalue()


def test_thumbnails_are_small_versioned_and_cleaned_up(tmp_path) -> None:
    pytest.importorskip("PIL")
    from PIL import Image

    cache = PhotoCache(tmp_path, max_items=5, max_bytes=10_000_000)
    cache.put(_item("a"), _jpeg(2560, 1440))
    first = cache.thumbnail_for("a")
    with Image.open(first) as image:
        assert max(image.size) == 512
    assert cache.thumbnail_for("a") == first  # made once

    cache.put(_item("a", "v2"), _jpeg(1440, 2560))
    second = cache.thumbnail_for("a")
    assert second != first and not first.exists()  # a new version replaces it
    cache.remove({"a"})
    assert not second.exists()
    assert cache.thumbnail_for("a") is None


def test_thumbnail_falls_back_when_unmakeable(tmp_path) -> None:
    cache = PhotoCache(tmp_path, max_items=5, max_bytes=10_000)
    cache.put(_item("a"), b"not a jpeg")
    assert cache.thumbnail_for("a") is None


def test_api_serves_thumbnail_or_full_image(
    client: TestClient, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("PIL")
    service = _service(tmp_path, FakeSource())
    full = _jpeg(800, 400)  # under the test cache's 10 kB cap
    service.cache.put(_item("a"), full)
    service.cache.put(_item("b"), b"jpeg-b")
    monkeypatch.setattr(api, "get_photo_service", lambda: service)

    thumb = client.get("/api/photos/a?size=thumb")
    assert thumb.status_code == 200 and 0 < len(thumb.content) < len(full)
    assert client.get("/api/photos/b?size=thumb").content == b"jpeg-b"
    assert client.get("/api/photos/a?size=huge").status_code == 422
