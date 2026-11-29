"""Read-only HID++ firmware info query for Logitech LIGHTSPEED devices.

Lists the firmware entities (application, bootloader, hardware, ...) reported
by the receiver and by each paired device. Sends only info/getter requests.
"""
import time
import hid

VID = 0x046D
SWID = 0x0A
FW_TYPES = {0: "Main application", 1: "Bootloader", 2: "Hardware", 3: "Touchpad",
            4: "Optical sensor", 5: "Softdevice", 6: "RF companion MCU",
            7: "Factory application", 8: "RGB custom effect", 9: "Motor drive"}


def open_hidpp():
    short = long_ = None
    for d in hid.enumerate(VID):
        if d["usage_page"] != 0xFF00:
            continue
        h = hid.device()
        h.open_path(d["path"])
        h.set_nonblocking(True)
        if d["usage"] == 0x0001 and short is None:
            short = h
            print(f"short HID++ collection: PID {d['product_id']:04X} {d['product_string']}")
        elif d["usage"] == 0x0002 and long_ is None:
            long_ = h
            print(f"long  HID++ collection: PID {d['product_id']:04X} {d['product_string']}")
        else:
            h.close()
    return short, long_


def read_reply(handles, match, timeout=1.0):
    end = time.time() + timeout
    while time.time() < end:
        for h in handles:
            if h is None:
                continue
            data = h.read(32)
            if data and match(data):
                return data
        time.sleep(0.005)
    return None


def hidpp1_read_register(short, long_, reg, param):
    """HID++ 1.0 short register read on the receiver (device index 0xFF)."""
    short.write([0x10, 0xFF, 0x81, reg, param, 0, 0])
    r = read_reply([short, long_], lambda d: d[1] == 0xFF and (
        (d[2] == 0x81 and d[3] == reg) or (d[2] == 0x8F and d[3] == 0x81 and d[4] == reg)))
    if r is None or r[2] == 0x8F:
        return None
    return r[4:7]


def hidpp2_call(long_, short, dev, feat_idx, func, params=b""):
    msg = [0x11, dev, feat_idx, (func << 4) | SWID] + list(params)
    msg += [0] * (20 - len(msg))
    long_.write(msg)

    def match(d):
        if len(d) < 4 or d[1] != dev:
            return False
        if d[2] == 0xFF and d[3] == feat_idx:  # HID++ 2.0 error
            return True
        if d[2] == 0x8F:  # HID++ 1.0 error (e.g. device offline)
            return True
        return d[2] == feat_idx and d[3] == ((func << 4) | SWID)

    r = read_reply([long_, short], match)
    if r is None or r[2] in (0xFF, 0x8F):
        return None
    return bytes(r[4:])


def get_feature_index(long_, short, dev, feature_id):
    r = hidpp2_call(long_, short, dev, 0x00, 0, bytes([feature_id >> 8, feature_id & 0xFF]))
    if r is None or r[0] == 0:
        return None
    return r[0]


def get_device_name(long_, short, dev):
    idx = get_feature_index(long_, short, dev, 0x0005)
    if idx is None:
        return None
    r = hidpp2_call(long_, short, dev, idx, 0)
    if r is None:
        return None
    length, name = r[0], b""
    while len(name) < length:
        r = hidpp2_call(long_, short, dev, idx, 1, bytes([len(name)]))
        if r is None:
            break
        name += r[: length - len(name)]
    return name.decode(errors="replace")


def dump_device_fw(long_, short, dev):
    idx = get_feature_index(long_, short, dev, 0x0003)
    if idx is None:
        print("  feature 0x0003 (Device FW info) not available")
        return
    info = hidpp2_call(long_, short, dev, idx, 0)
    if info is None:
        print("  getDeviceInfo failed")
        return
    count = info[0]
    print(f"  unit ID: {info[1:5].hex().upper()}  model IDs: {info[7:13].hex().upper()}")
    for e in range(count):
        r = hidpp2_call(long_, short, dev, idx, 1, bytes([e]))
        if r is None:
            continue
        ftype = r[0] & 0x0F
        name = r[1:4].decode(errors="replace").strip("\x00")
        print(f"  [{e}] {FW_TYPES.get(ftype, f'type {ftype}'):<20} "
              f"{name}{r[4]:02X}.{r[5]:02X}_B{r[6]:02X}{r[7]:02X}  "
              f"active={bool(r[8] & 1)}  transport PID={r[9]:02X}{r[10]:02X}")


FEATURE_NAMES = {
    0x0000: "Root", 0x0001: "Feature set", 0x0002: "Feature info", 0x0003: "Device FW info",
    0x0005: "Device name/type", 0x0007: "Device friendly name", 0x0008: "Keep alive",
    0x0020: "Config change", 0x0021: "Unique random ID", 0x00C2: "DFU control (signed)",
    0x00C3: "DFU control (secure)", 0x00D0: "DFU", 0x1000: "Battery status",
    0x1001: "Battery voltage", 0x1004: "Unified battery", 0x1300: "LED control",
    0x1800: "Generic test", 0x1802: "Device reset", 0x1803: "GPIO access",
    0x1805: "OOB state", 0x1806: "Configurable device properties", 0x1811: "Test (engineering)",
    0x1830: "Power modes", 0x1890: "RF test", 0x18A1: "LED test", 0x1D4B: "Wireless device status",
    0x1DF3: "eQuad DJ debug info", 0x1E00: "Enable hidden features", 0x1E02: "Manage deactivatable features",
    0x1E22: "SPI direct access", 0x1EB0: "TDE access", 0x1F20: "ADC measurement",
    0x2201: "Adjustable DPI", 0x8060: "Report rate", 0x8100: "Onboard profiles",
    0x8110: "Mouse button spy",
}


def dump_feature_set(long_, short, dev):
    idx = get_feature_index(long_, short, dev, 0x0001)
    if idx is None:
        print("  feature 0x0001 (Feature set) not available")
        return
    r = hidpp2_call(long_, short, dev, idx, 0)
    if r is None:
        return
    for i in range(r[0] + 1):
        f = hidpp2_call(long_, short, dev, idx, 1, bytes([i]))
        if f is None:
            continue
        fid, flags, ver = (f[0] << 8) | f[1], f[2], f[3]
        tags = [t for bit, t in ((0x80, "obsolete"), (0x40, "hidden"), (0x20, "engineering")) if flags & bit]
        print(f"  [{i:2}] 0x{fid:04X} v{ver}  {FEATURE_NAMES.get(fid, '?'):<32} {' '.join(tags)}")


def main():
    short, long_ = open_hidpp()
    if short is None or long_ is None:
        print("Could not open the HID++ collections (is G HUB holding them exclusively?)")
        return

    print("\n== Receiver (HID++ 1.0 register 0xF1) ==")
    fw = hidpp1_read_register(short, long_, 0xF1, 0x01)
    build = hidpp1_read_register(short, long_, 0xF1, 0x02)
    boot = hidpp1_read_register(short, long_, 0xF1, 0x04)
    if fw:
        print(f"  firmware   : {fw[1]:02X}.{fw[2]:02X}" + (f" build {build[1]:02X}{build[2]:02X}" if build else ""))
    if boot:
        print(f"  bootloader : {boot[1]:02X}.{boot[2]:02X}")
    if not (fw or boot):
        print("  no reply")

    for dev in range(1, 7):
        name = get_device_name(long_, short, dev)
        if name is None:
            continue
        print(f"\n== Device {dev}: {name} ==")
        dump_device_fw(long_, short, dev)
        print("  features:")
        dump_feature_set(long_, short, dev)

    short.close()
    long_.close()


if __name__ == "__main__":
    main()
