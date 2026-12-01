from datetime import date
import io
import tarfile
from pathlib import Path

import pytest

from data_platform.cmu.corpus import CorpusRecord, iter_records, select_varied, _read_metadata, inspect_archive


def record(wiki_id: str, year: int, genre: str) -> CorpusRecord:
    return CorpusRecord(wiki_id, "/m/" + wiki_id, f"Film {wiki_id}", date(year, 1, 2), ((genre, genre),),
                        "Summary text  with exact spacing.", "a" * 64, "b" * 64, 1, 1, "c" * 64, "d" * 64, "e" * 64)


def test_selection_is_reproducible_and_varied():
    records = [record(str(index), 1980 + index % 40, f"genre-{index % 5}") for index in range(100)]
    first = select_varied(iter(records), 50)
    second = select_varied(iter(records), 50)
    assert [item.wiki_id for item in first] == [item.wiki_id for item in second]
    assert len({item.wiki_id for item in first}) == 50
    assert len({item.genres[0][1] for item in first}) == 5
    assert len({item.release_date.year // 10 for item in first if item.release_date}) >= 4


def test_selection_supports_bounded_500_record_catalog():
    records = [record(str(index), 1900 + index % 110, f"genre-{index % 12}") for index in range(700)]
    first = select_varied(iter(records), 500)
    second = select_varied(iter(records), 500)
    assert len(first) == 500
    assert [item.wiki_id for item in first] == [item.wiki_id for item in second]
    assert len({item.wiki_id for item in first}) == 500
    with pytest.raises(ValueError, match="1..500"):
        select_varied(iter(records), 501)


def test_normalized_movie_preserves_summary_and_points_to_source_rows():
    item = record("123", 2020, "Drama")
    normalized = item.normalized()
    assert normalized.overview == "Summary text  with exact spacing."
    assert normalized.provenance_origin == "DATASET"
    assert "plot_summaries.txt;row=1" in normalized.overview_source_locator
    assert normalized.external_ids["freebase"] == "/m/123"


def _metadata_line(wiki="123", freebase="/m/abc"):
    return "\t".join((wiki, freebase, "Fixture Film", "2001-01-01", "", "", "", "", "{}")) + "\n"


def test_metadata_rejects_duplicate_ids_and_malformed_freebase(tmp_path):
    metadata = tmp_path / "metadata.tsv"
    metadata.write_text(_metadata_line() + _metadata_line(), encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate Wikipedia movie ID"):
        _read_metadata(metadata)
    metadata.write_text(_metadata_line(freebase="not-a-freebase-id"), encoding="utf-8")
    with pytest.raises(ValueError, match="Malformed Freebase identifier"):
        _read_metadata(metadata)


def test_summary_parser_rejects_duplicate_movie_rows(tmp_path):
    metadata = tmp_path / "metadata.tsv"
    summaries = tmp_path / "summaries.tsv"
    metadata.write_text(_metadata_line(), encoding="utf-8")
    summaries.write_text("123\tSummary\n123\tSecond summary\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate plot-summary Wikipedia ID"):
        list(iter_records(metadata, summaries, "a" * 64, "b" * 64, "c" * 64))


def _archive(path: Path, entries):
    with tarfile.open(path, "w:gz") as bundle:
        for name, content in entries:
            info = tarfile.TarInfo(name)
            data = content if isinstance(content, bytes) else content.encode()
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))


def _typed_archive(path: Path, entries):
    with tarfile.open(path, "w:gz") as bundle:
        for info in entries:
            bundle.addfile(info, io.BytesIO(b"x" * info.size) if info.isfile() and info.size else None)


def test_archive_parser_rejects_duplicate_members_and_path_traversal(tmp_path):
    archive = tmp_path / "duplicate.tar.gz"
    _archive(archive, [("MovieSummaries/movie.metadata.tsv", "one"),
                       ("MovieSummaries/movie.metadata.tsv", "two")])
    with pytest.raises(ValueError, match="Duplicate CMU archive member"):
        inspect_archive(archive, tmp_path / "out")
    archive = tmp_path / "traversal.tar.gz"
    _archive(archive, [("../movie.metadata.tsv", "bad")])
    with pytest.raises(ValueError, match="Unsafe CMU archive member path"):
        inspect_archive(archive, tmp_path / "out2")
    archive = tmp_path / "windows-path.tar.gz"
    _archive(archive, [("C:/outside/movie.metadata.tsv", "bad")])
    with pytest.raises(ValueError, match="Unsafe CMU archive member path"):
        inspect_archive(archive, tmp_path / "out3")


def test_archive_parser_extracts_only_expected_regular_files(tmp_path):
    archive = tmp_path / "valid.tar.gz"
    _archive(archive, [("MovieSummaries/movie.metadata.tsv", "metadata"),
                       ("MovieSummaries/plot_summaries.txt", "plot"),
                       ("ignored.txt", "ignored")])
    result = inspect_archive(archive, tmp_path / "out")
    assert set(result["files"]) == {"movie.metadata.tsv", "plot_summaries.txt"}
    assert (tmp_path / "out" / "plot_summaries.txt").read_text(encoding="utf-8") == "plot"


def test_archive_parser_enforces_actual_decompressed_stream_limit(tmp_path, monkeypatch):
    import data_platform.cmu.corpus as corpus

    archive = tmp_path / "inflated.tar.gz"
    _archive(archive, [("ignored.bin", b"x" * 20_000),
                       ("MovieSummaries/movie.metadata.tsv", "metadata"),
                       ("MovieSummaries/plot_summaries.txt", "plot")])
    monkeypatch.setattr(corpus, "MAX_DECOMPRESSED_STREAM_BYTES", 2_048)
    with pytest.raises(ValueError, match="decompressed stream exceeds"):
        inspect_archive(archive, tmp_path / "inflated-out")


def test_archive_parser_enforces_member_and_member_count_limits(tmp_path, monkeypatch):
    import data_platform.cmu.corpus as corpus

    archive = tmp_path / "oversized-member.tar.gz"
    _archive(archive, [("MovieSummaries/movie.metadata.tsv", "1234"),
                       ("MovieSummaries/plot_summaries.txt", "plot")])
    monkeypatch.setattr(corpus, "MAX_MEMBER_BYTES", 3)
    with pytest.raises(ValueError, match="extraction exceeds size limits"):
        inspect_archive(archive, tmp_path / "oversized-out")

    monkeypatch.setattr(corpus, "MAX_MEMBER_BYTES", 100)
    monkeypatch.setattr(corpus, "MAX_ARCHIVE_MEMBERS", 1)
    with pytest.raises(ValueError, match="too many members"):
        inspect_archive(archive, tmp_path / "many-out")


@pytest.mark.parametrize("name", ["/absolute/file", "//server/share/file", "C:/outside/file", "C:\\outside\\file", "..\\outside\\file"])
def test_archive_parser_rejects_absolute_and_cross_platform_paths(tmp_path, name):
    archive = tmp_path / "unsafe-path.tar.gz"
    _archive(archive, [(name, "bad")])
    with pytest.raises(ValueError, match="Unsafe CMU archive member path"):
        inspect_archive(archive, tmp_path / "unsafe-path-out")


@pytest.mark.parametrize("member_type", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.FIFOTYPE])
def test_archive_parser_rejects_links_and_device_entries(tmp_path, member_type):
    archive = tmp_path / "special.tar.gz"
    info = tarfile.TarInfo("special")
    info.type = member_type
    if member_type in (tarfile.SYMTYPE, tarfile.LNKTYPE):
        info.linkname = "../outside"
    _typed_archive(archive, [info])
    with pytest.raises(ValueError, match="Unexpected non-file archive member"):
        inspect_archive(archive, tmp_path / "special-out")


def test_archive_parser_rejects_truncated_and_corrupt_streams(tmp_path):
    archive = tmp_path / "truncated.tar.gz"
    archive.write_bytes(b"not-a-gzip-stream")
    with pytest.raises((OSError, EOFError, tarfile.ReadError)):
        inspect_archive(archive, tmp_path / "truncated-out")
