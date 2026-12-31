from __future__ import annotations

import gzip
import io
import os
import tempfile
import unittest
from pathlib import Path

from mkpfs import exfat
from mkpfs.pfs import ImageFormat, detect_image_format, extract_exfat_image, verify_exfat_image

# A minimal real exFAT image (produced by newfs_exfat) holding:
#   hello.txt          -> b"hello exfat"
#   sub/inner.bin      -> b"nested data here"
#   big.bin            -> b"AB" * 5000  (spans multiple clusters)
_FIXTURE: Path = Path(__file__).parent / "fixtures" / "tiny.exfat.gz"


def _traversal_exfat_bytes() -> bytes:
    """Return the tiny fixture with ``hello.txt`` renamed to ``../pwnedx``."""
    data = bytearray(gzip.decompress(_FIXTURE.read_bytes()))
    original = "hello.txt".encode("utf-16-le")
    malicious = "../pwnedx".encode("utf-16-le")
    assert len(original) == len(malicious)
    pos = data.rfind(original)
    assert pos >= 0
    data[pos : pos + len(original)] = malicious
    return bytes(data)


def _load_reader() -> exfat.ExfatReader:
    data: bytes = gzip.decompress(_FIXTURE.read_bytes())
    return exfat.ExfatReader(io.BytesIO(data))


class TestExfatBootSector(unittest.TestCase):
    """The reader must parse exFAT volume geometry from the boot sector."""

    def test_geometry_fields(self) -> None:
        geo = _load_reader().geometry
        self.assertEqual(geo.bytes_per_sector, 512)
        self.assertEqual(geo.cluster_size, geo.bytes_per_sector * geo.sectors_per_cluster)
        self.assertGreaterEqual(geo.root_dir_cluster, 2)
        self.assertGreater(geo.cluster_count, 0)

    def test_rejects_non_exfat_source(self) -> None:
        with self.assertRaises(exfat.ExfatError):
            exfat.ExfatReader(io.BytesIO(b"\x00" * 512))

    def test_rejects_truncated_source(self) -> None:
        with self.assertRaises(exfat.ExfatError):
            exfat.ExfatReader(io.BytesIO(b"\xeb"))


class TestExfatTraversal(unittest.TestCase):
    """The reader must enumerate the directory tree and extract file contents."""

    def test_lists_all_files_with_paths(self) -> None:
        files = {f.rel_path for f in _load_reader().iter_files()}
        self.assertEqual(files, {"hello.txt", "sub/inner.bin", "big.bin"})

    def test_directory_structure(self) -> None:
        roots = {e.name: e for e in _load_reader().root_entries()}
        self.assertIn("sub", roots)
        self.assertTrue(roots["sub"].is_dir)
        child_names = {c.name for c in roots["sub"].children}
        self.assertEqual(child_names, {"inner.bin"})

    def test_extracts_file_contents(self) -> None:
        reader = _load_reader()
        by_path = {f.rel_path: f for f in reader.iter_files()}
        self.assertEqual(b"".join(reader.read_file(by_path["hello.txt"])), b"hello exfat")
        self.assertEqual(b"".join(reader.read_file(by_path["sub/inner.bin"])), b"nested data here")

    def test_extracts_multi_cluster_file(self) -> None:
        reader = _load_reader()
        big = next(f for f in reader.iter_files() if f.rel_path == "big.bin")
        payload = b"".join(reader.read_file(big))
        self.assertEqual(payload, b"AB" * 5000)
        self.assertEqual(len(payload), big.length)

    def test_read_file_chunking_is_bounded(self) -> None:
        reader = _load_reader()
        big = next(f for f in reader.iter_files() if f.rel_path == "big.bin")
        chunks = list(reader.read_file(big, chunk_size=4096))
        self.assertTrue(all(len(c) <= 4096 for c in chunks))
        self.assertEqual(b"".join(chunks), b"AB" * 5000)

    def test_read_file_on_directory_raises(self) -> None:
        reader = _load_reader()
        sub = next(e for e in reader.root_entries() if e.name == "sub")
        with self.assertRaises(exfat.ExfatError):
            list(reader.read_file(sub))


class TestExfatRealImage(unittest.TestCase):
    """Optional cross-check against a real PS5 image when MKPFS_EXFAT_SAMPLE is set."""

    def test_real_image_round_trip(self) -> None:
        sample: str | None = os.environ.get("MKPFS_EXFAT_SAMPLE")
        if not sample or not Path(sample).is_file():
            self.skipTest("set MKPFS_EXFAT_SAMPLE to a real .exfat to run this check")
        with open(sample, "rb") as fh:
            reader = exfat.ExfatReader(fh)
            count = 0
            for f in reader.iter_files():
                read = sum(len(c) for c in reader.read_file(f))
                self.assertEqual(read, f.length, f.rel_path)
                count += 1
            self.assertGreater(count, 0)


class TestRawExfatHelpers(unittest.TestCase):
    """Helpers for working with raw exFAT images behave as expected."""

    def _fixture_exfat_path(self, tmp: Path) -> Path:
        exfat_path = tmp / "inner.exfat"
        exfat_path.write_bytes(gzip.decompress(_FIXTURE.read_bytes()))
        return exfat_path

    def _make_tmp(self) -> Path:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        return Path(d.name)

    def test_detect_image_format_prefers_exfat_for_extension_and_signature(self) -> None:
        tmp = self._make_tmp()
        exfat_path = self._fixture_exfat_path(tmp)
        fmt: ImageFormat = detect_image_format(exfat_path)
        self.assertEqual(fmt, ImageFormat.EXFAT)

    def test_verify_exfat_image_structure_only_succeeds(self) -> None:
        tmp = self._make_tmp()
        exfat_path = self._fixture_exfat_path(tmp)
        errors, warnings = verify_exfat_image(exfat_path)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_verify_exfat_image_against_source_dir(self) -> None:
        # Build a small source tree, write it as exFAT, and verify round-trip.
        from mkpfs.exfat_writer import write_exfat_image

        tmp = self._make_tmp()
        source = tmp / "src"
        (source / "dir").mkdir(parents=True)
        (source / "hello.txt").write_text("hello", encoding="utf-8")
        (source / "dir" / "inner.bin").write_bytes(b"data here")
        image = tmp / "out.exfat"
        write_exfat_image(source, image)

        errors, warnings = verify_exfat_image(image, source=source, compare_contents=True)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_extract_exfat_image_round_trips_contents(self) -> None:
        # Reuse the tiny fixture and ensure extraction reproduces files.
        tmp = self._make_tmp()
        exfat_path = self._fixture_exfat_path(tmp)
        out = tmp / "out"
        result = extract_exfat_image(image=exfat_path, output_path=out)
        self.assertEqual(result.errors, [])
        self.assertEqual((out / "hello.txt").read_bytes(), b"hello exfat")
        self.assertEqual((out / "sub" / "inner.bin").read_bytes(), b"nested data here")
        self.assertEqual((out / "big.bin").read_bytes(), b"AB" * 5000)

    def test_extract_exfat_rejects_traversal_entry_without_writing(self) -> None:
        """A crafted exFAT name must not escape the destination directory."""
        tmp = self._make_tmp()
        malicious = tmp / "malicious.exfat"
        malicious.write_bytes(_traversal_exfat_bytes())
        out = tmp / "nested" / "out"
        result = extract_exfat_image(image=malicious, output_path=out)
        self.assertTrue(result.errors)
        self.assertIn("unsafe image path", result.errors[0])
        self.assertFalse((tmp / "nested" / "pwnedx").exists())
        self.assertFalse(out.exists())


class TestDeepUnpack(unittest.TestCase):
    """ffpfsc wrapping an exFAT can be peeled to its contents with no temp image."""

    def _fixture_exfat(self, tmp: Path) -> Path:
        exfat_path = tmp / "inner.exfat"
        exfat_path.write_bytes(gzip.decompress(_FIXTURE.read_bytes()))
        return exfat_path

    def _wrap(self, tmp: Path, *, encrypted: bool = False, key: bytes | None = None) -> Path:
        from mkpfs import consts
        from mkpfs.pfs import build_pfs_stream_single_file

        out = tmp / "wrapped.ffpfsc"
        build_pfs_stream_single_file(
            source_file=self._fixture_exfat(tmp),
            output_path=out,
            block_size=65536,
            pfs_version=consts.PFS_VERSION_PS5,
            case_insensitive=True,
            zlib_level=9,
            threshold_gain=0,
            min_file_gain=0,
            min_compress_size=0,
            cpu_count=1,
            compress=True,
            encrypted=encrypted,
            ekpfs=key,
        )
        return out

    def _make_tmp(self) -> Path:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        return Path(d.name)

    def test_view_peels_inner_exfat_without_temp(self) -> None:
        from mkpfs.pfs import open_inner_file_view

        tmp = self._make_tmp()
        ffpfsc = self._wrap(tmp)
        opened = open_inner_file_view(ffpfsc)
        self.assertIsNotNone(opened)
        view, fh, name = opened
        try:
            self.assertTrue(name.endswith(".exfat"))
            reader = exfat.ExfatReader(view)
            files = {f.rel_path for f in reader.iter_files()}
            self.assertEqual(files, {"hello.txt", "sub/inner.bin", "big.bin"})
            by_path = {f.rel_path: f for f in reader.iter_files()}
            self.assertEqual(b"".join(reader.read_file(by_path["hello.txt"])), b"hello exfat")
            self.assertEqual(b"".join(reader.read_file(by_path["big.bin"])), b"AB" * 5000)
        finally:
            fh.close()

    def test_deep_extract_writes_inner_contents(self) -> None:
        from mkpfs.pfs import extract_pfs_image

        tmp = self._make_tmp()
        ffpfsc = self._wrap(tmp)
        out = tmp / "deep_out"
        result = extract_pfs_image(image=ffpfsc, output_path=out, deep=True)
        self.assertEqual(result.errors, [])
        self.assertEqual((out / "hello.txt").read_bytes(), b"hello exfat")
        self.assertEqual((out / "sub" / "inner.bin").read_bytes(), b"nested data here")
        self.assertEqual((out / "big.bin").read_bytes(), b"AB" * 5000)

    def test_deep_extract_rejects_traversal_entry_without_writing(self) -> None:
        """Deep unpack must not let a crafted inner exFAT escape the destination."""
        from mkpfs import consts
        from mkpfs.pfs import build_pfs_stream_single_file, extract_pfs_image

        tmp = self._make_tmp()
        malicious = tmp / "inner.exfat"
        malicious.write_bytes(_traversal_exfat_bytes())
        ffpfsc = tmp / "wrapped.ffpfsc"
        build_pfs_stream_single_file(
            source_file=malicious,
            output_path=ffpfsc,
            block_size=65536,
            pfs_version=consts.PFS_VERSION_PS5,
            case_insensitive=True,
            zlib_level=9,
            threshold_gain=0,
            min_file_gain=0,
            min_compress_size=0,
            cpu_count=1,
            compress=True,
            encrypted=False,
        )
        out = tmp / "nested" / "deep_out"
        result = extract_pfs_image(image=ffpfsc, output_path=out, deep=True)
        self.assertTrue(result.errors)
        self.assertIn("unsafe image path", result.errors[0])
        self.assertFalse((tmp / "nested" / "pwnedx").exists())
        self.assertFalse(out.exists())

    def test_deep_extract_only_single_file(self) -> None:
        from mkpfs.pfs import extract_pfs_image

        tmp = self._make_tmp()
        ffpfsc = self._wrap(tmp)
        out = tmp / "only_file"
        result = extract_pfs_image(image=ffpfsc, output_path=out, deep=True, selectors=["hello.txt"])
        self.assertEqual(result.errors, [])
        self.assertEqual(result.files_written, 1)
        self.assertEqual((out / "hello.txt").read_bytes(), b"hello exfat")
        self.assertFalse((out / "big.bin").exists())
        self.assertFalse((out / "sub").exists())

    def test_deep_extract_only_folder_prefix(self) -> None:
        from mkpfs.pfs import extract_pfs_image

        tmp = self._make_tmp()
        ffpfsc = self._wrap(tmp)
        out = tmp / "only_folder"
        result = extract_pfs_image(image=ffpfsc, output_path=out, deep=True, selectors=["sub"])
        self.assertEqual(result.errors, [])
        self.assertEqual(result.files_written, 1)
        self.assertEqual((out / "sub" / "inner.bin").read_bytes(), b"nested data here")
        self.assertFalse((out / "hello.txt").exists())

    def test_deep_extract_only_multiple_selectors(self) -> None:
        from mkpfs.pfs import extract_pfs_image

        tmp = self._make_tmp()
        ffpfsc = self._wrap(tmp)
        out = tmp / "only_multi"
        result = extract_pfs_image(image=ffpfsc, output_path=out, deep=True, selectors=["hello.txt", "big.bin"])
        self.assertEqual(result.errors, [])
        self.assertEqual(result.files_written, 2)
        self.assertEqual((out / "hello.txt").read_bytes(), b"hello exfat")
        self.assertEqual((out / "big.bin").read_bytes(), b"AB" * 5000)
        self.assertFalse((out / "sub").exists())

    def test_deep_extract_only_warns_on_unmatched(self) -> None:
        from mkpfs.pfs import extract_pfs_image

        tmp = self._make_tmp()
        ffpfsc = self._wrap(tmp)
        out = tmp / "only_unmatched"
        result = extract_pfs_image(image=ffpfsc, output_path=out, deep=True, selectors=["hello.txt", "does/not/exist"])
        self.assertEqual(result.errors, [])
        self.assertEqual(result.files_written, 1)
        self.assertTrue(any("does/not/exist" in w for w in result.warnings))

    def test_deep_extract_encrypted(self) -> None:
        from mkpfs.pfs import extract_pfs_image

        tmp = self._make_tmp()
        key = b"\x33" * 32
        ffpfsc = self._wrap(tmp, encrypted=True, key=key)
        out = tmp / "deep_out"
        result = extract_pfs_image(image=ffpfsc, output_path=out, deep=True, ekpfs=key)
        self.assertEqual(result.errors, [])
        self.assertEqual((out / "hello.txt").read_bytes(), b"hello exfat")
        self.assertEqual((out / "big.bin").read_bytes(), b"AB" * 5000)

    def test_deep_falls_back_when_no_inner_exfat(self) -> None:
        from mkpfs import consts
        from mkpfs.pfs import build_pfs_stream_single_file, extract_pfs_image

        tmp = self._make_tmp()
        plain = tmp / "notexfat.bin"
        plain.write_bytes(b"this is not an exfat image" * 1000)
        ffpfsc = tmp / "plain.ffpfsc"
        build_pfs_stream_single_file(
            source_file=plain,
            output_path=ffpfsc,
            block_size=65536,
            pfs_version=consts.PFS_VERSION_PS5,
            case_insensitive=True,
            zlib_level=9,
            threshold_gain=0,
            min_file_gain=0,
            min_compress_size=0,
            cpu_count=1,
            compress=True,
        )
        out = tmp / "out"
        result = extract_pfs_image(image=ffpfsc, output_path=out, deep=True)
        self.assertEqual(result.errors, [])
        self.assertTrue(any("no inner exFAT" in w for w in result.warnings))
        self.assertEqual((out / "notexfat.bin").read_bytes(), plain.read_bytes())


if __name__ == "__main__":
    unittest.main()
