"""Download, verify, unpack, and parse Logitech G HUB's pro_wireless_mouse_dfu depot."""
import hashlib
import json
import re
import struct
import sys
import urllib.request
from pathlib import Path

CURRENT_JSON = Path(r"C:\ProgramData\LGHUB\current.json")
BASE_URL = "https://updates.ghub.logitechg.com"
DEPOT_NAME = "pro_wireless_mouse_dfu"
DEPOT_MAGIC = 0x20170110
OUT_DIR = Path(__file__).resolve().parent / "extracted_dfu"


def load_depot_entry(name: str) -> dict:
    data = json.loads(CURRENT_JSON.read_text(encoding="utf-8"))
    for dep in data.get("depots", []):
        if dep.get("name") == name:
            return dep
    raise KeyError(f"Depot {name!r} not found in {CURRENT_JSON}")


def download_and_verify(dep: dict) -> bytes:
    url = BASE_URL + dep["url"]
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        blob = resp.read()

    actual_sha256 = hashlib.sha256(blob).hexdigest()
    expected_mac = dep.get("mac", "").lower()
    if actual_sha256 != expected_mac:
        raise ValueError(
            f"SHA-256 mismatch for {dep['name']}: got {actual_sha256}, expected {expected_mac}"
        )
    print(f"Downloaded {len(blob)} bytes from {url}")
    print(f"Depot SHA-256 verified: {actual_sha256}")
    return blob


def unpack_depot(blob: bytes, out_dir: Path) -> dict[str, bytes]:
    magic, hdr_len = struct.unpack("<II", blob[:8])
    if magic != DEPOT_MAGIC:
        raise ValueError(f"Unexpected depot magic 0x{magic:08X}")
    hdr = json.loads(blob[8 : 8 + hdr_len].decode("utf-8"))

    out_dir.mkdir(parents=True, exist_ok=True)
    files: dict[str, bytes] = {}
    off = 8 + hdr_len
    for entry in hdr["files"]:
        (flen,) = struct.unpack("<I", blob[off : off + 4])
        off += 4
        content = blob[off : off + flen]
        off += flen
        name = entry["name"]
        files[name] = content
        if name in ("manifest.json", "dfu.json") or name.endswith(".dfu"):
            dest = out_dir / Path(name).name
            dest.write_bytes(content)
            print(f"Extracted {dest} ({len(content)} bytes)")

    if off != len(blob):
        raise ValueError(f"Trailing bytes in depot container: {len(blob) - off}")
    return files


def extract_ascii_strings(data: bytes, min_len: int = 5) -> list[str]:
    pattern = rb"[\x20-\x7e]{" + str(min_len).encode("ascii") + rb",}"
    return [m.decode("ascii") for m in re.findall(pattern, data)]


def parse_dfu_stream(dfu: bytes, out_dir: Path) -> None:
    if len(dfu) % 16 != 0 or len(dfu) < 32:
        raise ValueError(f"Unexpected DFU length {len(dfu)}")

    print("\n== 0x00D0 HID++ DFU Stream ==")
    # Chunk 0: dfuStart
    chunk0 = dfu[0:16]
    fw_entity = chunk0[0]
    encrypt = chunk0[1]
    magic_str = chunk0[2:].rstrip(b"\x00").decode("ascii", errors="replace")
    print(
        f"Chunk    0 (0x00000): dfuStart    fwEntity={fw_entity} "
        f"encrypt={encrypt} magic={magic_str!r}"
    )

    off = 16
    app_data = bytearray()
    sig_data = bytearray()

    while off < len(dfu):
        chunk_idx = off // 16
        hdr = dfu[off : off + 16]
        cmd = hdr[0]

        if cmd == 0x01:
            start_addr, size = struct.unpack(">II", hdr[1:9])
            padded = ((size + 15) // 16) * 16
            data_start = off + 16
            data_end = data_start + padded
            first_chunk = data_start // 16
            last_chunk = (data_end // 16) - 1
            payload = dfu[data_start : data_start + size]
            app_data.extend(payload)
            print(
                f"Chunk {chunk_idx:4d} (0x{off:05X}): dfuCmdData  cmd=0x01 (program) "
                f"addr=0x{start_addr:08X} size=0x{size:08X} ({size} bytes)"
            )
            print(
                f"Chunks {first_chunk}..{last_chunk} (0x{data_start:05X}..0x{data_end - 1:05X}): "
                f"Application image ({len(payload)} bytes + {padded - size} pad bytes)"
            )
            off = data_end
        elif cmd == 0x02:
            sig_off, size = struct.unpack(">II", hdr[1:9])
            padded = ((size + 15) // 16) * 16
            data_start = off + 16
            data_end = data_start + padded
            first_chunk = data_start // 16
            last_chunk = (data_end // 16) - 1
            payload = dfu[data_start : data_start + size]
            sig_data.extend(payload)
            print(
                f"Chunk {chunk_idx:4d} (0x{off:05X}): dfuCmdData  cmd=0x02 (signature) "
                f"offset=0x{sig_off:08X} size=0x{size:08X} ({size} bytes)"
            )
            print(
                f"Chunks {first_chunk}..{last_chunk} (0x{data_start:05X}..0x{data_end - 1:05X}): "
                f"{size}-byte ({size * 8}-bit) RSA signature trailer"
            )
            off = data_end
        elif cmd == 0x03:
            print(
                f"Chunk {chunk_idx:4d} (0x{off:05X}): dfuCmdData  cmd=0x03 (end / validate) "
                f"raw={hdr.hex()}"
            )
            off += 16
        else:
            raise ValueError(f"Unknown DFU command 0x{cmd:02X} at offset 0x{off:05X}")

    app_bytes = bytes(app_data)
    sig_bytes = bytes(sig_data)

    app_path = out_dir / "pro_wireless_mouse_v15_2_26_app.bin"
    sig_path = out_dir / "pro_wireless_mouse_v15_2_26_sig.bin"
    app_path.write_bytes(app_bytes)
    sig_path.write_bytes(sig_bytes)
    print(f"\nWrote raw app binary: {app_path} ({len(app_bytes)} bytes)")
    print(f"Wrote RSA signature : {sig_path} ({len(sig_bytes)} bytes)")

    init_sp, reset_handler, nmi, hardfault = struct.unpack("<IIII", app_bytes[:16])
    app_sha256 = hashlib.sha256(app_bytes).hexdigest()
    print("\n== Extracted ARM Cortex-M4 Application Image ==")
    print(f"Initial SP    : 0x{init_sp:08X}")
    print(f"Reset_Handler : 0x{reset_handler:08X}")
    print(f"NMI_Handler   : 0x{nmi:08X}")
    print(f"HardFault     : 0x{hardfault:08X}")
    print(f"SHA-256 (app) : {app_sha256}")

    strings = extract_ascii_strings(app_bytes, min_len=6)
    interesting = [
        s
        for s in strings
        if any(k in s for k in ("Logi", "PRO", "MPM", "BOT", "RQM", "DFU", "USB", "G ", "HERO"))
        or len(s) >= 12
    ]
    print(f"ASCII strings (>=6 chars): {len(strings)} total, showing {min(len(interesting), 25)} notable:")
    for s in interesting[:25]:
        print(f"  {s!r}")

    print("\n== 256-Byte RSA Signature Trailer ==")
    for row in range(0, len(sig_bytes), 16):
        print(f"  +0x{row:02X}: {sig_bytes[row : row + 16].hex()}")


def main() -> int:
    dep = load_depot_entry(DEPOT_NAME)
    blob = download_and_verify(dep)
    files = unpack_depot(blob, OUT_DIR)

    dfu_meta = json.loads(files["dfu.json"].decode("utf-8"))
    dfu_name = next(k for k in files if k.endswith(".dfu"))
    dfu_bytes = files[dfu_name]
    dfu_sha256 = hashlib.sha256(dfu_bytes).hexdigest().upper()
    expected_dfu_hash = dfu_meta["contents"][0]["binaryFileKey"]["hash"].upper()
    print(f"DFU SHA-256 ({dfu_name}): {dfu_sha256} (matches dfu.json: {dfu_sha256 == expected_dfu_hash})")

    parse_dfu_stream(dfu_bytes, OUT_DIR)
    return 0


if __name__ == "__main__":
    sys.exit(main())
