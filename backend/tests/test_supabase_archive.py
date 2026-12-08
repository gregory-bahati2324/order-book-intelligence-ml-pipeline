from pathlib import Path

from app.storage.supabase_archive import SupabaseParquetArchive


def test_object_url_encodes_bucket_and_preserves_object_path_slashes(tmp_path: Path) -> None:
    archive = SupabaseParquetArchive(
        tmp_path,
        "https://example.supabase.co/",
        "obis-market-data",
        "not-a-real-secret",
    )

    url = archive._object_url("depth/symbol=BTCUSDT/date=2026-12-08/hour=16/part-1.parquet")

    assert url == (
        "https://example.supabase.co/storage/v1/object/obis-market-data/"
        "depth/symbol%3DBTCUSDT/date%3D2026-12-08/hour%3D16/part-1.parquet"
    )


def test_manifest_is_saved_and_loaded(tmp_path: Path) -> None:
    archive = SupabaseParquetArchive(
        tmp_path,
        "https://example.supabase.co",
        "obis-market-data",
        "not-a-real-secret",
    )
    archive._manifest = {"depth/part.parquet": {"size": 123, "mtime_ns": 456}}
    archive._save_manifest()

    loaded = archive._load_manifest()

    assert loaded == archive._manifest
