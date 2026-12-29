"""Contract tests for SentryInsight brand, icon, and social preview assets."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

from scripts.package_pages import STATIC_ASSETS

REPO_ROOT = Path(__file__).resolve().parents[1]
ASSETS_DIR = REPO_ROOT / "assets"
SOCIAL_PREVIEW_PATH = ASSETS_DIR / "social-preview.png"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
EXPECTED_WIDTH = 1280
EXPECTED_HEIGHT = 640
MIN_PNG_BYTES = 20_000
MAX_PNG_BYTES = 900_000


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _parse_png_chunks(raw: bytes) -> list[tuple[bytes, bytes]]:
    assert raw[:8] == PNG_SIGNATURE, "Invalid PNG file signature"
    offset = 8
    chunks: list[tuple[bytes, bytes]] = []
    while offset < len(raw):
        assert offset + 12 <= len(raw), "Truncated PNG chunk header"
        length = struct.unpack(">I", raw[offset : offset + 4])[0]
        chunk_type = raw[offset + 4 : offset + 8]
        data_start = offset + 8
        data_end = data_start + length
        crc_end = data_end + 4
        assert crc_end <= len(raw), f"Truncated PNG chunk {chunk_type!r}"
        chunk_data = raw[data_start:data_end]
        expected_crc = struct.unpack(">I", raw[data_end:crc_end])[0]
        actual_crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
        assert actual_crc == expected_crc, f"CRC mismatch in PNG chunk {chunk_type!r}"
        chunks.append((chunk_type, chunk_data))
        offset = crc_end
        if chunk_type == b"IEND":
            break
    assert offset == len(raw), "Unexpected trailing bytes after PNG IEND chunk"
    assert chunks and chunks[0][0] == b"IHDR", "First PNG chunk must be IHDR"
    assert chunks[-1][0] == b"IEND" and chunks[-1][1] == b"", "Invalid IEND chunk"
    return chunks


def _decode_png_pixels(raw: bytes) -> tuple[int, int, int, list[bytes]]:
    chunks = _parse_png_chunks(raw)
    ihdr_data = chunks[0][1]
    assert len(ihdr_data) == 13, "IHDR chunk must be 13 bytes"
    width, height, bit_depth, color_type, compression, filter_method, interlace = (
        struct.unpack(">IIBBBBB", ihdr_data)
    )
    assert bit_depth == 8, f"Expected 8-bit depth, got {bit_depth}"
    assert color_type in (2, 6), f"Expected RGB (2) or RGBA (6), got {color_type}"
    assert compression == 0, f"Unexpected PNG compression method {compression}"
    assert filter_method == 0, f"Unexpected PNG filter method {filter_method}"
    assert interlace == 0, f"Expected non-interlaced PNG, got interlace={interlace}"

    idat_payload = b"".join(
        data for chunk_type, data in chunks if chunk_type == b"IDAT"
    )
    assert idat_payload, "PNG contains no IDAT chunks"
    inflated = zlib.decompress(idat_payload)

    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    expected_len = height * (1 + stride)
    assert len(inflated) == expected_len, (
        f"Unexpected decompressed scanline byte count: "
        f"{len(inflated)} != {expected_len}"
    )

    rows: list[bytes] = []
    prev = bytearray(stride)
    pos = 0
    for _ in range(height):
        filter_type = inflated[pos]
        pos += 1
        raw_row = inflated[pos : pos + stride]
        pos += stride

        if filter_type == 0:
            recon = bytearray(raw_row)
        elif filter_type == 1:
            recon = bytearray(raw_row)
            for i in range(bpp, stride):
                recon[i] = (recon[i] + recon[i - bpp]) & 0xFF
        elif filter_type == 2:
            recon = bytearray((raw_row[i] + prev[i]) & 0xFF for i in range(stride))
        elif filter_type == 3:
            recon = bytearray(stride)
            for i in range(bpp):
                recon[i] = (raw_row[i] + (prev[i] >> 1)) & 0xFF
            for i in range(bpp, stride):
                recon[i] = (raw_row[i] + ((recon[i - bpp] + prev[i]) >> 1)) & 0xFF
        elif filter_type == 4:
            recon = bytearray(stride)
            for i in range(bpp):
                recon[i] = (raw_row[i] + _paeth_predictor(0, prev[i], 0)) & 0xFF
            for i in range(bpp, stride):
                recon[i] = (
                    raw_row[i]
                    + _paeth_predictor(recon[i - bpp], prev[i], prev[i - bpp])
                ) & 0xFF
        else:
            raise AssertionError(f"Unsupported PNG filter type {filter_type}")

        rows.append(bytes(recon))
        prev = recon

    return width, height, bpp, rows


def test_package_pages_allowlists_social_preview() -> None:
    assert "social-preview.png" in STATIC_ASSETS


def test_social_preview_png_integrity_and_dimensions() -> None:
    assert SOCIAL_PREVIEW_PATH.is_file(), "assets/social-preview.png is missing"
    raw = SOCIAL_PREVIEW_PATH.read_bytes()
    assert (
        MIN_PNG_BYTES <= len(raw) <= MAX_PNG_BYTES
    ), f"Unexpected social-preview.png size: {len(raw)} bytes"

    width, height, _, _ = _decode_png_pixels(raw)
    assert (width, height) == (EXPECTED_WIDTH, EXPECTED_HEIGHT)


def test_favicon_ico_contains_three_png_frames() -> None:
    ico_path = ASSETS_DIR / "favicon.ico"
    assert ico_path.is_file(), "assets/favicon.ico is missing"
    raw = ico_path.read_bytes()
    assert raw[:6] == b"\x00\x00\x01\x00\x03\x00", "Expected 3-frame ICO header"

    expected_sizes = [16, 32, 48]
    for index, expected_size in enumerate(expected_sizes):
        entry_offset = 6 + index * 16
        width, height, _, _, _, bit_count, byte_count, data_offset = struct.unpack(
            "<BBBBHHII", raw[entry_offset : entry_offset + 16]
        )
        assert (width, height) == (expected_size, expected_size)
        assert bit_count == 32
        frame = raw[data_offset : data_offset + byte_count]
        frame_w, frame_h, bpp, _ = _decode_png_pixels(frame)
        assert (frame_w, frame_h, bpp) == (expected_size, expected_size, 4)


def test_brand_raster_icons_and_lockups_match_dimensions() -> None:
    expected_assets = (
        ("apple-touch-icon.png", 180, 180, 3),
        ("icon-192.png", 192, 192, 4),
        ("icon-512.png", 512, 512, 4),
        ("logo.png", 512, 512, 4),
        ("logo-lockup-light.png", 880, 176, 4),
        ("logo-lockup-dark.png", 880, 176, 4),
    )
    for filename, expected_w, expected_h, expected_bpp in expected_assets:
        asset_path = ASSETS_DIR / filename
        assert asset_path.is_file(), f"assets/{filename} is missing"
        width, height, bpp, _ = _decode_png_pixels(asset_path.read_bytes())
        assert (width, height, bpp) == (
            expected_w,
            expected_h,
            expected_bpp,
        ), (
            f"Unexpected PNG format for assets/{filename}: "
            f"{width}x{height} bpp={bpp}"
        )
