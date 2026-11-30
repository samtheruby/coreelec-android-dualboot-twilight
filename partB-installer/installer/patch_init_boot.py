#!/usr/bin/env python3
"""
Build a Magisk-patched init_boot for the EXACT build the attached unit is running.

  1. get the STOCK init_boot for the unit's build:
       --stock-init-boot <file>   an image you extracted yourself, or
       --ota-url <url>            a full OTA (only init_boot is range-fetched, ~2 MB), or
       (neither)                  devices.STOCK_OTAS looked up by the unit's fingerprint
  2. HARD gate: ro.bootimage.build.fingerprint inside that image == the live unit's.
     (Every brick reported on these units so far came from an init_boot built for a
     different build -- including OTAs whose title names an older version than the
     build they install.)
  3. patch it ON the unit with the bundled Magisk APK's own boot_patch.sh -- the same
     script the Magisk app runs for "Select and Patch a File", minus the TV file picker.
     No root needed: it runs as the adb shell user in /data/local/tmp.
  4. verify the result: SHA-256 on the unit == pulled copy, still an Android boot image,
     fingerprint unchanged, and the ramdisk now carries Magisk (init + overlay.d +
     .backup).

Used by `install.py stage_magisk` when no matching pre-patched image is bundled; can also
run standalone to produce an image for `stage_magisk --magisk-img`:

  python installer/patch_init_boot.py [--serial S] [--ota-url URL | --stock-init-boot F] -o out.img
"""
import glob, hashlib, os, re, subprocess, sys, tempfile, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "build"))
import devices    # noqa: E402
import ota_fetch  # noqa: E402

MAGISK_DIR = os.path.abspath(os.path.join(HERE, "..", "magisk"))
WORK = "/data/local/tmp/ce_magisk_patch"
ABIS = ("armeabi-v7a", "arm64-v8a", "x86", "x86_64")
LIBS = {"libmagiskboot.so": "magiskboot", "libmagiskinit.so": "magiskinit",
        "libmagisk.so": "magisk", "libinit-ld.so": "init-ld", "libbusybox.so": "busybox"}
ASSETS = ("boot_patch.sh", "util_functions.sh", "stub.apk")


def _adb(serial, *args, **kw):
    return subprocess.run(["adb", "-s", serial, *args], **kw)


def _sh(serial, cmd, timeout=180):
    r = _adb(serial, "shell", cmd, capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def _getprop(serial, p):
    return _adb(serial, "shell", "getprop", p, capture_output=True, text=True).stdout.strip()


def unit_fingerprint(serial):
    return _getprop(serial, "ro.bootimage.build.fingerprint") or _getprop(serial, "ro.build.fingerprint")


def magisk_apk():
    apks = sorted(glob.glob(os.path.join(MAGISK_DIR, "Magisk*.apk")))
    if len(apks) != 1:
        sys.exit(f"expected exactly one Magisk*.apk in {MAGISK_DIR}, found {len(apks)}")
    return apks[0]


def check_image(data, want_fp, label, patched=False):
    """Refuse anything that is not an init_boot for `want_fp`."""
    if data[:8] != b"ANDROID!":
        sys.exit(f"{label}: not an Android boot image -- REFUSING.")
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".img")
    try:
        tmp.write(data); tmp.close()
        got_fp = devices.boot_fingerprint_from_img(tmp.name)
        ramdisk = devices._ramdisk_bytes(data)
    finally:
        os.unlink(tmp.name)
    if got_fp != want_fp:
        sys.exit(f"FIRMWARE MISMATCH in {label} -- REFUSING.\n"
                 f"  unit runs:      {want_fp}\n  image is from:  {got_fp}\n"
                 f"Use the init_boot from the OTA whose post-build fingerprint equals the "
                 f"unit's (the OTA title can name a different version).")
    if patched:
        need = [b"overlay.d/sbin/magisk", b".backup/init", b".backup/.magisk"]
        missing = [n.decode() for n in need if n not in ramdisk]
        if missing:
            sys.exit(f"{label}: ramdisk is missing {missing} -- the patch did not take. REFUSING.")
    elif b"overlay.d/sbin/magisk" in ramdisk:
        sys.exit(f"{label}: this is already a Magisk-patched image, not stock. Supply the "
                 f"STOCK init_boot.")
    return got_fp


def get_stock(serial, ota_url=None, stock_path=None, log=print):
    """-> stock init_boot bytes for the attached unit's build (fingerprint-gated)."""
    fp = unit_fingerprint(serial)
    if not fp:
        sys.exit("could not read the unit's build fingerprint over adb")
    log(f"  unit build: {fp}")
    pinned_sha = None
    if stock_path:
        data = open(stock_path, "rb").read()
        label = os.path.basename(stock_path)
    else:
        if not ota_url:
            hit = devices.STOCK_OTAS.get(fp)
            if not hit:
                sys.exit("no known OTA for this build in build/devices.py STOCK_OTAS.\n"
                         "Find the full OTA for it (google-ota-prober, or the 4PDA firmware "
                         "archive) and pass --ota-url <url>, or extract init_boot.img yourself "
                         "and pass --stock-init-boot <file>.")
            ota_url, pinned_sha = hit
        log(f"  fetching stock init_boot from {ota_url}")
        try:
            ota = ota_fetch.RemoteOta(ota_url)
            post = ota.metadata().get("post-build", "")
            if post != fp:
                sys.exit(f"that OTA installs {post or '(unknown)'}, not this unit's {fp} -- "
                         f"REFUSING to use it.")
            data = ota.partition("init_boot")
        except ota_fetch.OtaError as e:
            sys.exit(f"OTA fetch failed: {e}")
        except OSError as e:
            sys.exit(f"OTA download failed: {e}")
        label = "OTA init_boot"
    sha = hashlib.sha256(data).hexdigest()
    if pinned_sha and sha != pinned_sha:
        sys.exit(f"stock init_boot sha256 {sha} != pinned {pinned_sha} -- REFUSING.")
    check_image(data, fp, label)
    log(f"  stock init_boot OK: {len(data):,} B sha256 {sha}")
    return data, fp


def patch_on_device(serial, stock, fp, out_path, log=print):
    """Run Magisk's boot_patch.sh on the unit -> verified patched image at out_path."""
    apk = magisk_apk()
    abi = _getprop(serial, "ro.product.cpu.abi")
    if abi not in ABIS:
        sys.exit(f"unexpected ro.product.cpu.abi={abi!r}")
    log(f"  patching on the unit with {os.path.basename(apk)} ({abi})")
    with tempfile.TemporaryDirectory() as td:
        stage = os.path.join(td, "mg")
        os.makedirs(stage)
        with zipfile.ZipFile(apk) as z:
            names = set(z.namelist())
            for a in ASSETS:
                open(os.path.join(stage, a), "wb").write(z.read("assets/" + a))
            for lib, dst in LIBS.items():
                src = f"lib/{abi}/{lib}"
                if src not in names:
                    sys.exit(f"{os.path.basename(apk)} has no {src}")
                open(os.path.join(stage, dst), "wb").write(z.read(src))
        open(os.path.join(stage, "stock_init_boot.img"), "wb").write(stock)

        _sh(serial, f"rm -rf {WORK}; mkdir -p {WORK}")
        r = _adb(serial, "push", stage + "/.", WORK + "/", capture_output=True, text=True)
        if r.returncode:
            sys.exit(f"adb push failed: {r.stdout}{r.stderr}")
        rc, out = _sh(serial,
                      f"cd {WORK} && chmod 755 * && BOOTMODE=true KEEPVERITY=false "
                      f"KEEPFORCEENCRYPT=false sh ./boot_patch.sh {WORK}/stock_init_boot.img 2>&1",
                      timeout=300)
        for ln in out.splitlines():
            if ln.strip():
                log("    | " + ln.rstrip())
        if rc != 0 or "Repacking boot image" not in out:
            sys.exit("boot_patch.sh failed on the unit -- nothing was flashed.")
        _, dev_sha = _sh(serial, f"sha256sum {WORK}/new-boot.img")
        m = re.match(r"([0-9a-f]{64})", dev_sha.strip())
        r = _adb(serial, "pull", f"{WORK}/new-boot.img", out_path, capture_output=True, text=True)
        _sh(serial, f"rm -rf {WORK}")
        if r.returncode or not os.path.exists(out_path):
            sys.exit(f"adb pull of new-boot.img failed: {r.stdout}{r.stderr}")
    data = open(out_path, "rb").read()
    sha = hashlib.sha256(data).hexdigest()
    if not m or m.group(1) != sha:
        sys.exit(f"patched image changed in transit (unit {m and m.group(1)} != PC {sha}) -- REFUSING.")
    check_image(data, fp, os.path.basename(out_path), patched=True)
    log(f"  patched init_boot OK: {out_path} ({len(data):,} B sha256 {sha})")
    return out_path


def build_patched(serial, out_path, ota_url=None, stock_path=None, log=print):
    stock, fp = get_stock(serial, ota_url, stock_path, log)
    # keep the stock image next to the patched one: it is the rollback for init_boot
    stock_out = os.path.splitext(out_path)[0] + "-STOCK.img"
    open(stock_out, "wb").write(stock)
    log(f"  stock (rollback) copy: {stock_out}")
    return patch_on_device(serial, stock, fp, out_path, log)


if __name__ == "__main__":
    import argparse
    import adb_serial
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--serial")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--ota-url")
    g.add_argument("--stock-init-boot")
    ap.add_argument("-o", "--out", default="init_boot-magisk.img")
    a = ap.parse_args()
    serial = adb_serial.resolve(a.serial, required=True)
    build_patched(serial, os.path.abspath(a.out), a.ota_url, a.stock_init_boot)
