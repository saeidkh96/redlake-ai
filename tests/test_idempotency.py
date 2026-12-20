from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from httpx import AsyncClient
from sqlalchemy import event, select

from app.db.models import Dataset, IngestionRun
from app.db.session import Database
from app.services.ingestion import IdempotencyConflict, ingest_file
from app.storage.object_store import FileSystemObjectStore

URL = "/api/v1/datasets/samples/ingestions"


@pytest.mark.anyio
@pytest.mark.parametrize("key", ["", "  ", "x" * 129])
async def test_invalid_key_does_not_create_a_run(client: AsyncClient, key: str) -> None:
    await client.post("/api/v1/datasets", json={"name": "samples"})
    response = await client.post(
        URL, headers={"Idempotency-Key": key}, files={"file": ("sample.csv", b"id\n1\n")}
    )
    assert response.status_code == 422
    assert (await client.get(URL)).json() == []


@pytest.mark.anyio
async def test_storage_failure_is_not_replayed_as_success(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def fail_write(*args: object) -> None:
        calls.append(args)
        raise OSError("offline")

    monkeypatch.setattr(FileSystemObjectStore, "put_bytes", fail_write)
    await client.post("/api/v1/datasets", json={"name": "samples"})
    for _ in range(2):
        response = await client.post(
            URL, headers={"Idempotency-Key": "abc"}, files={"file": ("x.csv", b"id\n1\n")}
        )
        assert response.status_code == 502
        assert response.json()["detail"] == "Raw object storage write failed"
    assert len(calls) == 1
    assert [r["status"] for r in (await client.get(URL)).json()] == ["failed"]


@pytest.mark.parametrize("different", [False, True])
def test_concurrent_uploads_write_once(tmp_path: Path, different: bool) -> None:
    db = Database(f"sqlite:///{tmp_path / 'race.db'}")
    db.create_schema()
    storage = FileSystemObjectStore(tmp_path / "objects")
    with db.session_factory.begin() as session:
        session.add(Dataset(name="samples"))
    # Both transactions must pass the initial lookup before either can insert.
    rendezvous = Barrier(2, timeout=10)

    def upload(body: bytes) -> str:
        with db.session_factory() as session:
            dataset = session.scalars(select(Dataset)).one()
            event.listen(session, "before_flush", lambda *_: rendezvous.wait(), once=True)
            try:
                run, replayed = ingest_file(
                    db=session,
                    storage=storage,
                    dataset=dataset,
                    filename="x.csv",
                    content_type="text/csv",
                    body=body,
                    idempotency_key="race",
                )
            except IdempotencyConflict:
                return "conflict"
            assert run.status == "succeeded"
            return "replay" if replayed else "created"

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            bodies = [b"id\n1\n", b"id\n2\n" if different else b"id\n1\n"]
            assert set(pool.map(upload, bodies)) == {
                "created",
                "conflict" if different else "replay",
            }
        with db.session_factory() as session:
            assert session.scalars(select(IngestionRun)).one().status == "succeeded"
        assert len(list(storage.root.rglob("x.csv"))) == 1
    finally:
        db.dispose()
