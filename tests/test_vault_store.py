from __future__ import annotations

import stat
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from stashbot.modules.vault import store as store_module
from stashbot.modules.vault.store import VaultIntegrityError, VaultStore, VaultStoreError

ID1 = "aaaa1111" + "0" * 24
ID2 = "aaab2222" + "0" * 24


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[VaultStore]:
    s = await VaultStore.open(tmp_path / "vault" / "vault.db", tmp_path / "vault" / "blobs")
    try:
        yield s
    finally:
        await s.close()


async def _put(store: VaultStore, item_id: str, thumb: bool = True) -> None:
    await store.put(
        item_id,
        key_version=1,
        wrapped_dek=b"w" * 92,
        meta_ct=b"m" * 40,
        content_ct=b"c" * 100,
        thumb_ct=b"t" * 10 if thumb else None,
    )


async def test_put_get_read(store: VaultStore) -> None:
    await _put(store, ID1)
    record = await store.get(ID1)
    assert record is not None and record.blob_size == 100 and record.has_thumb
    assert await store.read_content(record) == b"c" * 100
    assert await store.read_thumb(record) == b"t" * 10
    path = store.content_path(ID1)
    assert path.parent.name == "aa"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert await store.verify() == []


async def test_resolve_prefix(store: VaultStore) -> None:
    await _put(store, ID1)
    await _put(store, ID2)
    assert (await store.resolve("AAAA1")).id == ID1
    with pytest.raises(VaultStoreError):
        await store.resolve("aaa")  # too short
    with pytest.raises(VaultStoreError):
        await store.resolve("aaa%")  # LIKE wildcard is escaped → not found
    with pytest.raises(VaultStoreError):
        await store.resolve("bbbb")


async def test_ambiguous_prefix(store: VaultStore) -> None:
    await _put(store, "abcd1" + "0" * 27)
    await _put(store, "abcd2" + "0" * 27)
    with pytest.raises(VaultStoreError):
        await store.resolve("abcd")


async def test_delete_is_crypto_shredding(store: VaultStore) -> None:
    await _put(store, ID1)
    assert await store.delete(ID1) is True
    assert await store.delete(ID1) is False
    record = await store.get(ID1)
    assert record is not None and record.deleted
    assert record.wrapped_dek == b"" and record.meta_ct == b""
    assert not store.content_path(ID1).exists() and not store.thumb_path(ID1).exists()
    assert await store.records() == []
    assert await store.verify() == []


async def test_verify_detects_problems(store: VaultStore) -> None:
    await _put(store, ID1)
    await _put(store, ID2)
    store.content_path(ID1).write_bytes(b"x" * 100)  # same size, different hash
    store.thumb_path(ID2).unlink()
    (store.content_path(ID2).parent / "orphan.bin").write_bytes(b"?")
    problems = {(p.item_id, p.problem) for p in await store.verify()}
    assert (ID1, "Größe/Hash stimmt nicht") in problems
    assert (ID2, "Thumbnail fehlt") in problems
    assert (None, "verwaiste Datei orphan.bin") in problems
    record = await store.get(ID1)
    assert record is not None
    with pytest.raises(VaultIntegrityError):
        await store.read_content(record)


async def test_failed_verify_rolls_back(store: VaultStore, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_verify(path: Path, size: int, sha: str) -> None:
        raise VaultIntegrityError("simulated")

    monkeypatch.setattr(store_module, "_verify_file", broken_verify)
    with pytest.raises(VaultIntegrityError):
        await _put(store, ID1)
    assert await store.get(ID1) is None
    assert not store.content_path(ID1).exists()
    assert not list(store.content_path(ID1).parent.glob("*.part"))


async def test_remove(store: VaultStore) -> None:
    await _put(store, ID1, thumb=False)
    await store.remove(ID1)
    assert await store.get(ID1) is None and not store.content_path(ID1).exists()
