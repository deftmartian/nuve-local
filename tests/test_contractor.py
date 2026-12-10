"""Contractor-logo input validation tests."""

from __future__ import annotations

import struct
import zlib
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from custom_components.nuve_local.const import MAX_CONTRACTOR_LOGO_SIZE
from custom_components.nuve_local.contractor import (
    ContractorLogoError,
    contractor_logo_signature,
    load_validated_contractor_logo,
)


def _write_png(path: Path, size: tuple[int, int], mode: str = "RGBA") -> None:
    Image.new(mode, size, (10, 20, 30, 255)).save(path, format="PNG")


def test_exact_thermostat_logo_shape_is_accepted(tmp_path: Path) -> None:
    path = tmp_path / "logo.png"
    _write_png(path, (750, 375))

    assert load_validated_contractor_logo(str(path)) == path.read_bytes()


def test_wrong_dimensions_or_color_mode_fail_closed(tmp_path: Path) -> None:
    wrong_size = tmp_path / "wrong-size.png"
    _write_png(wrong_size, (751, 375))
    with pytest.raises(ContractorLogoError, match="750 by 375"):
        load_validated_contractor_logo(str(wrong_size))

    wrong_mode = tmp_path / "wrong-mode.png"
    _write_png(wrong_mode, (750, 375), mode="RGB")
    with pytest.raises(ContractorLogoError, match="RGBA"):
        load_validated_contractor_logo(str(wrong_mode))


def _chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def _png(width: int, height: int, idat: bytes) -> bytes:
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)  # 8-bit RGBA
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def test_corrupt_png_bytes_fail_closed(tmp_path: Path) -> None:
    valid = tmp_path / "valid.png"
    _write_png(valid, (750, 375))
    data = bytearray(valid.read_bytes())

    crc_mismatch = tmp_path / "crc.png"
    flipped = bytearray(data)
    idat = flipped.index(b"IDAT") + 8
    flipped[idat] ^= 0xFF
    crc_mismatch.write_bytes(bytes(flipped))

    truncated = tmp_path / "truncated.png"
    truncated.write_bytes(bytes(data[: len(data) // 2]))

    # Chunk CRCs are valid, but the compressed pixel stream is not zlib data.
    bad_stream = tmp_path / "bad-stream.png"
    bad_stream.write_bytes(_png(750, 375, b"not a zlib stream" * 8))

    # A tiny file declaring billions of pixels is a decompression bomb.
    bomb = tmp_path / "bomb.png"
    bomb.write_bytes(_png(60_000, 60_000, zlib.compress(b"\x00")))

    for path in (crc_mismatch, truncated, bad_stream, bomb):
        with pytest.raises(ContractorLogoError):
            load_validated_contractor_logo(str(path))


def test_non_png_images_are_rejected_even_with_png_name(tmp_path: Path) -> None:
    for image_format in ("GIF", "BMP"):
        path = tmp_path / f"{image_format.lower()}.png"
        Image.new("RGBA" if image_format == "GIF" else "RGB", (750, 375)).save(
            path, format=image_format
        )
        with pytest.raises(ContractorLogoError, match="valid PNG"):
            load_validated_contractor_logo(str(path))

    text = tmp_path / "text.png"
    text.write_text("definitely not an image")
    with pytest.raises(ContractorLogoError, match="valid PNG"):
        load_validated_contractor_logo(str(text))


def test_oversized_missing_or_relative_paths_fail_closed(tmp_path: Path) -> None:
    oversized = tmp_path / "huge.png"
    oversized.write_bytes(b"\0" * (MAX_CONTRACTOR_LOGO_SIZE + 1))
    with pytest.raises(ContractorLogoError, match="one-megabyte"):
        load_validated_contractor_logo(str(oversized))

    with pytest.raises(ContractorLogoError, match="existing absolute file"):
        load_validated_contractor_logo(str(tmp_path / "missing.png"))
    with pytest.raises(ContractorLogoError, match="existing absolute file"):
        load_validated_contractor_logo("relative/logo.png")
    with pytest.raises(ContractorLogoError, match="existing absolute file"):
        load_validated_contractor_logo(str(tmp_path))


def _logo_of_size(size: int) -> bytes:
    """Return a valid 750x375 RGBA PNG padded to exactly ``size`` bytes.

    The padding is a private ancillary chunk inserted after IHDR, which PNG
    decoders skip, so the image itself stays valid at any size.
    """

    buffer = BytesIO()
    Image.new("RGBA", (750, 375), (10, 20, 30, 255)).save(buffer, format="PNG")
    data = buffer.getvalue()
    ihdr_end = 8 + 25  # signature, then the 13-byte IHDR chunk with its framing
    padding = _chunk(b"nuVe", b"\0" * (size - len(data) - 12))
    padded = data[:ihdr_end] + padding + data[ihdr_end:]
    assert len(padded) == size
    return padded


def test_logo_of_exactly_the_size_limit_is_accepted(tmp_path: Path) -> None:
    path = tmp_path / "limit.png"
    data = _logo_of_size(MAX_CONTRACTOR_LOGO_SIZE)
    path.write_bytes(data)

    assert len(data) == 1_048_576
    assert load_validated_contractor_logo(str(path)) == data


def test_logo_one_byte_over_the_limit_is_rejected_without_reading_it(
    tmp_path: Path, monkeypatch: Any
) -> None:
    path = tmp_path / "over.png"
    path.write_bytes(_logo_of_size(MAX_CONTRACTOR_LOGO_SIZE + 1))

    def unexpected_read(self: Path) -> bytes:
        raise AssertionError("an oversized logo must be rejected from its size alone")

    monkeypatch.setattr(Path, "read_bytes", unexpected_read)
    with pytest.raises(ContractorLogoError, match="one-megabyte"):
        load_validated_contractor_logo(str(path))


def test_logo_that_grows_past_the_limit_after_stat_is_rejected(
    tmp_path: Path, monkeypatch: Any
) -> None:
    path = tmp_path / "logo.png"
    _write_png(path, (750, 375))
    grown = _logo_of_size(MAX_CONTRACTOR_LOGO_SIZE + 1)

    def read_grown(self: Path) -> bytes:
        return grown

    monkeypatch.setattr(Path, "read_bytes", read_grown)
    with pytest.raises(ContractorLogoError, match="one-megabyte"):
        load_validated_contractor_logo(str(path))


def test_unreadable_logo_is_a_contractor_error(tmp_path: Path, monkeypatch: Any) -> None:
    path = tmp_path / "logo.png"
    _write_png(path, (750, 375))

    def denied(self: Path) -> bytes:
        raise PermissionError("synthetic permission failure")

    monkeypatch.setattr(Path, "read_bytes", denied)
    with pytest.raises(ContractorLogoError, match="could not be read"):
        load_validated_contractor_logo(str(path))


def test_logo_signature_is_deterministic_and_bound_to_token_and_serial() -> None:
    fingerprint = "f" * 64
    signature = contractor_logo_signature(token_fingerprint=fingerprint, serial="00-000-000000")

    assert signature == contractor_logo_signature(
        token_fingerprint=fingerprint, serial="00-000-000000"
    )
    assert len(signature) == 64
    assert int(signature, 16) >= 0
    assert signature != contractor_logo_signature(
        token_fingerprint="e" * 64, serial="00-000-000000"
    )
    assert signature != contractor_logo_signature(
        token_fingerprint=fingerprint, serial="00-000-000001"
    )
