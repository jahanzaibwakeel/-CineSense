from __future__ import annotations

import ast
import gzip
import hashlib
import random
import re
import tarfile
from pathlib import PurePosixPath
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Iterator

from data_platform.contracts.models import GenreRef, NormalizedMovie

ARCHIVE_URL = "https://www.cs.cmu.edu/~ark/personas/data/MovieSummaries.tar.gz"
README_URL = "https://www.cs.cmu.edu/~ark/personas/data/README.txt"
CORPUS_URL = "https://www.cs.cmu.edu/~ark/personas/"
LICENSE_URL = "https://creativecommons.org/licenses/by-sa/3.0/us/"
TEMPLATE_VERSION = "cmu-summary-v1"
FILES = ("MovieSummaries/movie.metadata.tsv", "MovieSummaries/plot_summaries.txt")
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_MEMBER_BYTES = 100 * 1024 * 1024
MAX_EXTRACTED_BYTES = 120 * 1024 * 1024
MAX_DECLARED_ARCHIVE_CONTENT_BYTES = 512 * 1024 * 1024
MAX_DECOMPRESSED_STREAM_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 100_000
FREEBASE_ID = re.compile(r"^/m/[A-Za-z0-9_]+$")


@dataclass(frozen=True)
class CorpusRecord:
    wiki_id: str
    freebase_id: str
    title: str
    release_date: date | None
    genres: tuple[tuple[str, str], ...]
    summary: str
    metadata_sha256: str
    summary_sha256: str
    metadata_row: int
    summary_row: int
    metadata_file_sha256: str
    summary_file_sha256: str
    archive_sha256: str

    def normalized(self) -> NormalizedMovie:
        meta_loc = (f"file=movie.metadata.tsv;row={self.metadata_row};"
                    f"archive_sha256={self.archive_sha256};file_sha256={self.metadata_file_sha256};record_sha256={self.metadata_sha256}")
        plot_loc = (f"file=plot_summaries.txt;row={self.summary_row};"
                    f"archive_sha256={self.archive_sha256};file_sha256={self.summary_file_sha256};record_sha256={self.summary_sha256}")
        external_ids = {"cmu_wikipedia": self.wiki_id}
        if self.freebase_id:
            external_ids["freebase"] = self.freebase_id
        locators = {
            "movie.title": meta_loc + ";column=title",
            "movie.release_date": meta_loc + ";column=release_date",
            "movie.overview": plot_loc + ";column=plot_summary",
            **{f"movie.genre.{gid}": meta_loc + f";column=genres;genre_id={gid}" for gid, _ in self.genres},
            "movie.external_id.cmu_wikipedia": meta_loc + ";column=wikipedia_movie_id",
            "movie.external_id.freebase": meta_loc + ";column=freebase_movie_id",
        }
        return NormalizedMovie(
            provider_key="cmu-movie-summary-corpus", provider_movie_id=self.wiki_id,
            title=self.title, locale="en", release_date=self.release_date,
            genres=[GenreRef(provider_id=gid, name=name) for gid, name in self.genres],
            overview=self.summary, external_ids=external_ids,
            detail_payload_sha256=self.metadata_sha256, overview_payload_sha256=self.summary_sha256,
            source_uri=CORPUS_URL, provenance_origin="DATASET", detail_source_locator=meta_loc,
            overview_source_locator=plot_loc, provenance_locators=locators,
        )


def _sha_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class _BoundedDecompressedReader:
    """Count every byte emitted by gzip, including tar headers and ignored members."""

    def __init__(self, stream: gzip.GzipFile, limit: int):
        self.stream = stream
        self.limit = limit
        self.bytes_read = 0

    def read(self, size: int = -1) -> bytes:
        # Read at most one byte past the boundary so oversized streams fail without
        # asking gzip to allocate an unbounded result for read(-1).
        remaining = self.limit - self.bytes_read
        requested = remaining + 1 if size is None or size < 0 else min(size, remaining + 1)
        data = self.stream.read(requested)
        self.bytes_read += len(data)
        if self.bytes_read > self.limit:
            raise ValueError(f"CMU archive decompressed stream exceeds the {self.limit}-byte limit.")
        return data

    def drain(self) -> None:
        while self.read(1024 * 1024):
            pass


def inspect_archive(archive: Path, output_dir: Path) -> dict[str, object]:
    """Stream out only the two corpus inputs with bounded size and safe paths."""
    if archive.stat().st_size > MAX_ARCHIVE_BYTES:
        raise ValueError(f"CMU archive exceeds the {MAX_ARCHIVE_BYTES}-byte compressed size limit.")
    archive_hash = _sha_file(archive)
    output_dir.mkdir(parents=True, exist_ok=True)
    wanted = set(FILES)
    extracted: dict[str, Path] = {}
    seen: set[str] = set()
    total = 0
    total_declared = 0
    with archive.open("rb") as raw, gzip.GzipFile(fileobj=raw, mode="rb") as decompressed:
        bounded = _BoundedDecompressedReader(decompressed, MAX_DECOMPRESSED_STREAM_BYTES)
        with tarfile.open(fileobj=bounded, mode="r|") as bundle:
            for member in bundle:
                name = member.name
                path = PurePosixPath(name)
                if len(seen) >= MAX_ARCHIVE_MEMBERS:
                    raise ValueError("CMU archive contains too many members.")
                if name in seen:
                    raise ValueError(f"Duplicate CMU archive member name: {name}")
                seen.add(name)
                if path.is_absolute() or ".." in path.parts or "\\" in name or re.match(r"^[A-Za-z]:", name):
                    raise ValueError(f"Unsafe CMU archive member path: {name}")
                if not member.isfile() and not member.isdir():
                    raise ValueError(f"Unexpected non-file archive member: {name}")
                if member.size < 0 or total_declared + member.size > MAX_DECLARED_ARCHIVE_CONTENT_BYTES:
                    raise ValueError("CMU archive declared contents exceed the total decompression limit.")
                total_declared += member.size
                if name not in wanted:
                    continue
                if member.size < 0 or member.size > MAX_MEMBER_BYTES or total + member.size > MAX_EXTRACTED_BYTES:
                    raise ValueError(f"CMU archive extraction exceeds size limits at member: {name}")
                source = bundle.extractfile(member)
                if source is None:
                    raise ValueError(f"Could not read required CMU archive member: {name}")
                destination = output_dir / path.name
                written = 0
                with destination.open("wb") as target:
                    while chunk := source.read(min(1024 * 1024, MAX_MEMBER_BYTES - written + 1)):
                        written += len(chunk)
                        if written > member.size or written > MAX_MEMBER_BYTES or total + written > MAX_EXTRACTED_BYTES:
                            raise ValueError(f"CMU archive member expanded beyond its declared or allowed size: {name}")
                        target.write(chunk)
                if written != member.size:
                    raise ValueError(f"CMU archive member size did not match its header: {name}")
                total += written
                extracted[path.name] = destination
            # Tar iteration may stop at end markers; drain the gzip stream to count
            # any remaining padding/trailing members and force checksum validation.
            bounded.drain()
    missing = wanted - {key for key in seen if key in wanted}
    if missing:
        raise ValueError(f"CMU archive is missing expected corpus files: {sorted(missing)}")
    return {"archive_sha256": archive_hash,
            "files": {name: {"path": str(path), "sha256": _sha_file(path), "bytes": path.stat().st_size}
                      for name, path in sorted(extracted.items())}}


def _read_metadata(path: Path) -> dict[str, tuple[str, str, date | None, tuple[tuple[str, str], ...], str, int]]:
    records = {}
    with path.open("r", encoding="utf-8", newline="") as stream:
        for row_num, line in enumerate(stream, 1):
            raw = line.rstrip("\r\n")
            cols = raw.split("\t", 8)
            if len(cols) != 9:
                continue
            wiki, freebase, title, release, _box, _runtime, _langs, _countries, genres_raw = cols
            if not wiki.isdigit() or not title.strip():
                continue
            if freebase and not FREEBASE_ID.fullmatch(freebase):
                raise ValueError(f"Malformed Freebase identifier at metadata row {row_num}: {freebase!r}")
            try:
                genres_obj = ast.literal_eval(genres_raw)
                if not isinstance(genres_obj, dict):
                    continue
                genres = tuple(sorted((str(key), str(value).strip()) for key, value in genres_obj.items()
                                      if str(key) and str(value).strip()))
            except (ValueError, SyntaxError):
                continue
            parsed_date = None
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", release):
                try:
                    parsed_date = date.fromisoformat(release)
                    if parsed_date.year < 1888 or parsed_date.year > 2013:
                        # The corpus predates the modern film era; implausible dates stay UNKNOWN.
                        parsed_date = None
                except ValueError:
                    pass
            if wiki in records:
                raise ValueError(f"Duplicate Wikipedia movie ID {wiki!r} at metadata row {row_num}; earlier row {records[wiki][-1]}.")
            records[wiki] = (freebase, title.strip(), parsed_date, genres, hashlib.sha256(raw.encode()).hexdigest(), row_num)
    return records


def iter_records(metadata: Path, summaries: Path, metadata_sha256: str, summary_sha256: str,
                 archive_sha256: str) -> Iterator[CorpusRecord]:
    meta = _read_metadata(metadata)
    seen_summaries: dict[str, int] = {}
    with summaries.open("r", encoding="utf-8", newline="") as stream:
        for row_num, line in enumerate(stream, 1):
            raw = line.rstrip("\r\n")
            wiki, sep, summary = raw.partition("\t")
            if sep and wiki.isdigit():
                if wiki in seen_summaries:
                    raise ValueError(f"Duplicate plot-summary Wikipedia ID {wiki!r} at row {row_num}; earlier row {seen_summaries[wiki]}.")
                seen_summaries[wiki] = row_num
            if not sep or not wiki.isdigit() or not summary.strip() or wiki not in meta:
                continue
            freebase, title, release, genres, metadata_hash, meta_row = meta[wiki]
            yield CorpusRecord(wiki, freebase, title, release, genres, summary,
                               metadata_hash, hashlib.sha256(summary.encode("utf-8")).hexdigest(),
                               meta_row, row_num, metadata_sha256, summary_sha256, archive_sha256)


def select_varied(records: Iterator[CorpusRecord], limit: int = 50, seed: str = "cinesense-cmu-v1") -> list[CorpusRecord]:
    """Deterministically round-robin by decade and first genre; no popularity ranking."""
    if not 1 <= limit <= 50:
        raise ValueError("CMU initial catalog selection is bounded to 1..50 records.")
    buckets: dict[tuple[str, str], list[CorpusRecord]] = {}
    seen: set[str] = set()
    for item in records:
        if item.wiki_id in seen:
            continue
        seen.add(item.wiki_id)
        decade = str((item.release_date.year // 10) * 10) if item.release_date else "unknown"
        genre = item.genres[0][1] if item.genres else "unknown"
        buckets.setdefault((decade, genre), []).append(item)
    rng = random.Random(seed)
    for items in buckets.values():
        items.sort(key=lambda item: item.wiki_id)
        rng.shuffle(items)
    keys = sorted(buckets)
    rng.shuffle(keys)
    chosen: list[CorpusRecord] = []
    while keys and len(chosen) < limit:
        next_keys = []
        for key in keys:
            if buckets[key] and len(chosen) < limit:
                chosen.append(buckets[key].pop())
            if buckets[key]:
                next_keys.append(key)
        keys = next_keys
    return chosen
