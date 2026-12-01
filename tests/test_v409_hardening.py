"""Regression tests for Gomaa v4.0.9 fixes: provenance parity, read-only PPR,
publish_shared embedder_id, recall EMB_CACHE poisoning, and vault sync excludes."""

from types import SimpleNamespace

from gomaa.core import UnifiedMemorySystem
from gomaa.provenance import same_encoder
from gomaa.recall_service import RecallService
from gomaa.stores.sqlite import SQLiteStore
from gomaa.vault import VaultManager

BODY = "A durable engineering note long enough to satisfy admission control."


def test_same_encoder_hash_matches_only_itself():
    assert same_encoder("hash-v1", "hash-v1") is True
    assert same_encoder("hash-v1", "remote:all-MiniLM-L6-v2") is False
    assert same_encoder("hash-v1", None) is False
    assert same_encoder(None, None) is False


def test_hash_query_excludes_null_legacy_vectors_in_sqlite(tmp_path):
    store = SQLiteStore(str(tmp_path / "hash_iso.db"))
    vec = [1.0] + [0.0] * 383
    store.upsert_note("Legacy Real", BODY, [], wing="w", room="r", embedding=vec, embedder_id=None)
    store.upsert_note("Hash Row", BODY, [], wing="w", room="r", embedding=vec, embedder_id="hash-v1")

    hits = {r["title"] for r in store.search_semantic(vec, top_k=10, embedder_id="hash-v1")}
    assert hits == {"Hash Row"}


def test_publish_shared_records_embedder_id(tmp_path):
    mem = UnifiedMemorySystem(
        vault_path=str(tmp_path / "vault"),
        dsn=str(tmp_path / "priv.db"),
        shared_dsn=str(tmp_path / "shared.db"),
        auto_sync=False,
    )
    res = mem.publish_shared("Fleet Policy", BODY, tags=["policy"], wing="shared", room="general")
    assert res["success"] is True

    with mem.shared_db._conn() as conn:
        row = conn.execute("SELECT embedder_id FROM notes WHERE title = ?", ("Fleet Policy",)).fetchone()
    assert row is not None
    assert row["embedder_id"] == mem.embedder.embedder_id


def test_hybrid_search_touch_false_does_not_bump_via_ppr(tmp_path):
    store = SQLiteStore(str(tmp_path / "ppr_ro.db"))
    vec = [1.0] + [0.0] * 383
    a = store.upsert_note("Alpha Node", BODY, [], wing="ops", room="r", embedding=vec, embedder_id="st:mini")
    store.upsert_note("Beta Node", BODY, [], wing="ops", room="r", embedding=vec, embedder_id="st:mini")
    store.update_links(a, ["Beta Node"])

    with store._conn() as conn:
        before = conn.execute("SELECT SUM(access_count) FROM notes").fetchone()[0]
    store.hybrid_search("Alpha", vec, top_k=5, embedder_id="st:mini", touch=False)
    with store._conn() as conn:
        after = conn.execute("SELECT SUM(access_count) FROM notes").fetchone()[0]
    assert before == after


def test_recall_service_does_not_cache_transient_hash_fallback(tmp_path):
    calls = {"n": 0}

    class FlakyEmbedder:
        embed_url = "http://127.0.0.1:8760"
        embedder_id = "hash-v1"

        def embed_query(self, q):
            calls["n"] += 1
            if calls["n"] == 1:
                self.embedder_id = "hash-v1"
                return [0.0] * 384
            self.embedder_id = "remote:all-MiniLM-L6-v2"
            return [1.0] + [0.0] * 383

    store = SQLiteStore(str(tmp_path / "rs.db"))
    mem = SimpleNamespace(db=store, shared_db=None, embedder=FlakyEmbedder())
    svc = RecallService(mem)

    v1, e1 = svc._embed("deploy status")
    assert e1 == "hash-v1"
    assert "deploy status" not in svc._emb_cache

    v2, e2 = svc._embed("deploy status")
    assert e2 == "remote:all-MiniLM-L6-v2"
    assert "deploy status" in svc._emb_cache
    assert svc._embed("deploy status") == (v2, "remote:all-MiniLM-L6-v2")
    assert calls["n"] == 2


def test_vault_list_notes_excludes_raw_session_archives(tmp_path):
    vm = VaultManager(str(tmp_path / "vault"))
    vm.write_note("Curated Decision", BODY, wing="operations", room="infra")
    raw_dir = tmp_path / "vault" / "Sessions"
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "2026-08-01--raw.md").write_text("# Raw dump", encoding="utf-8")

    listed = [p.name for p in vm.list_notes()]
    assert any("Curated" in n for n in listed)
    assert "2026-08-01--raw.md" not in listed
