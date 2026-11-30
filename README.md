This Repo offers a method to boot **CoreELEC from internal eMMC** alongside the stock **Google TV** on a
Xiaomi 4k 2nd Gen or a Xiaomi TV Box S 3rd Gen.

> **Hardware scope:** Xiaomi 4k 2nd Gen and Xiaomi TV Box S 3rd Gen codename `MiTV-AFMU1` and `MiTV-AFMU0`, For porting to other devices see [`research.md`](research.md).

---

## ⚠️ Read first
- **READ THE ENTIRE README BEFORE ATTEMPTING**
- **THERE IS NO WARRANTY AND I AM NOT RESPONSIBLE FOR ANY DAMAGE DONE TO YOUR DEVICE**
- **THIS PROJECT IS IN EARLY ALPHA STAGE AND ISSUES AND PROBLEMS ARE EXPECTED**
- **Multiple Stages are destructive to Android user data. Your apps/logins on the device are erased and the device will need to be setup from scratch**
- **Currently OTA Updates are disabled as part of the installation process and are NOT supported on devices with dualboot, installing a OTA Update at this current time risks a bricked device**
- **This is unsupported by CoreELEC.** Do not file CoreELEC bug reports for a device set up this way. If you have bugs open a report here!

---

## What you need

**PC (Windows/Linux/macOS):**
- **Python 3** (3.8+)
- **Android platform-tools** in the `PATH` or extracted into the installer folder
- **paramiko** for the CoreELEC-side stage: `pip install paramiko`
- **The prepared installer bundle** — download the release for the device you have from the
  [latest Release](../../releases/latest)

**On The Device:**
- Developer options on → **USB debugging** and **OEM Unlocking** enabled.
- A Unlocked and Rooted Bootloader, see below

---

## Step-by-step install (start here)

**Follow these steps in order. Run every command from a terminal opened inside the folder you unzipped. If your device is already rooted with Magisk installed, skip STEPS 3 and 4.**

One placeholder appears in the commands:
- `<coreelec-ip>` is your device's address once it is running CoreELEC.

The Android steps run over USB. With a single device plugged in the tool finds it on its own; if you have more than one attached, add `--serial <serial>` (the id shown by `adb devices`).

**1. Get ready (do this once)**
- On your device: open Settings, turn on **Developer options**, then turn on **USB debugging** and **OEM unlocking**.
- On your PC: install **Python 3** and **Android platform-tools** (this gives you the `adb` and `fastboot` commands). Then run `pip install paramiko`.
- Download the release for your device from the [latest Release](../../releases/latest) and unzip it.

**2. Connect your device to the PC**
Plug in by USB and approve the "Allow USB debugging" prompt on the TV. Then check the PC sees it:
```
adb devices
```
Your device should show up in the list.

**3. Unlock the bootloader (this erases everything on the device)**
With the device connected by USB, run:
```
python installer/install.py stage_unlock --yes
```
This step checks your device before it touches it. If the bootloader is already unlocked it says so and stops there, leaving the device alone — skip ahead to step 4. If **OEM unlocking** is switched off it tells you, because the unlock cannot work without it. Otherwise the device restarts into fastboot mode and shows the **Mi logo**, unlocks, wipes itself, and restarts into first-time setup.

Without `--yes` it performs those same checks and tells you what it would do, without changing anything.

After it restarts, set the device up again:
1. Finish first-time setup (you can skip signing in to Google).
2. Turn **USB debugging** back on.

**4. Give the device root access (needs USB)**
```
python installer/install.py stage_magisk
```
This installs the Magisk app and flashes the init_boot.img that grants root. You do not need a pre-patched image: the tool reads your device's exact software build, downloads just that build's stock `init_boot` from Google's OTA server (about 2 MB, checked against the OTA's own SHA-256 and against your device's build fingerprint), and patches it **on the device** with the bundled Magisk. The patched image and a `-STOCK.img` rollback copy are saved in `pulled_backups/` — keep both.

Builds it knows (Box S 3rd Gen): `V816.0.25.7.22`, `V816.0.7.0`, `V816.0.11.0` (June 2026 patch). On another build it stops before touching anything and asks for `--ota-url <full OTA for your build>` or `--stock-init-boot <stock init_boot.img>`. An OTA's title can name a different version from the build it installs; only its `post-build` fingerprint counts (`python build/ota_fetch.py <url> --metadata`). The device restarts into fastboot once more, flashes the file, and restarts into Android. Once the device reboots open the **Magisk app** to allow it to finish its setup. To check root worked after the reboot run:
```
adb shell su -c id
```
Magisk will ask if you want to grant root access, allow it and adb should return `uid=0`.

**5. Install CoreELEC (this erases your apps and data on the device)**
First do a test run that runs the pre-flight checks and ensures the device is ready:
```
python installer/install.py stage1
```
If it finishes with OK, run the real install and restart:
```
python installer/install.py stage1 --yes
adb reboot
```
Before writing anything, the real install saves a full backup of the device to a `pulled_backups` folder and verifies it against the device (SHA-256); the undo steps later need this backup, so keep the folder. On restart the device resizes its storage once and boots back into the Android first-time setup.

**6. Set the device up again, then reconnect**
Go through the initial setup again, turn **USB debugging** back on, and re-plug the USB cable.

**7. Put the Magisk app back**
Step 5 removed it. Re-install it:
```
python installer/install.py stage1b
```
The tool pauses and asks you to open the **Magisk app** on the device, finish its setup, and allow the root-access request. Once root is confirmed, press Enter in the terminal.

**8. Install the switcher app and modules**
```
python installer/install.py stage2
```
This installs the **Reboot to CoreELEC** app and the pieces that let you switch between the two systems and keep updates from breaking CoreELEC.

**9. Block Xiaomi system updates**
```
python installer/install.py stage2a
```
Next Reboot again to apply the changes:
```
adb reboot
```

**10. Start CoreELEC**
On the device, open the **Reboot to CoreELEC** app and choose to Reboot to enter CoreELEC.

**11. Finish CoreELEC setup**
Once the device is running CoreELEC, make sure to enable **SSH** in CoreELEC's settings if it was not enabled during initial setup and note your IP address (`<coreelec-ip>`). Next enable the JSON-RPC under **Services -> Control** and set the following settings:
- Set the Password to kodi (all lowercase)
- Enable Allow Remote Control via HTTP
- Enable Allow Remote control from applications on other systems

Then from the PC run:
```
python installer/install.py stage3 --host <coreelec-ip>
```
This adds the Toolbox add-on, the PM4K and TinyPPI download sources, and (on Xiaomi) the remote-button mapping.

**Done.** A normal restart goes to **Android**. Open **Reboot to CoreELEC** to switch to **CoreELEC**.
To change which one starts by default, see [How To Use](#how-to-use). To undo everything, see
[Reverse / restore](#reverse--restore).

---

## How To Use

**Day to day**
- **Switch to CoreELEC:** open the **Reboot to CoreELEC** app on the device and choose CoreELEC.
- **Switch back to Android:** just restart the device. A normal restart always goes to Android.

**Make CoreELEC start by default instead**
Out of the box a normal restart goes to Android. To make the device boot straight into CoreELEC, use the CoreELEC toolbox app in CoreELEC to switch the default.

You can also set this while installing by adding `--default coreelec` to the Step 5 command.

**If switching stops working after a CoreELEC update**
CoreELEC updates repair the dual-boot setup on their own, and the **Reboot to CoreELEC** app repairs
it too: every time you press the button it checks the dual-boot setup first and puts it back if an
update broke it. So in almost every case there is nothing to do — just press the button again.

You only need a PC if Android itself will not start, or root is gone, since the app cannot run then.
In that case:
```
python installer/reassert_env_gate.py --boot-ce 1
```

One case the app will not fix by itself: if the setup has been wiped completely (a recovery factory
reset does this), the app cannot tell for certain which slot CoreELEC is on. It asks first and says
so, and you can cancel and use the PC command above instead, which is the safer choice if you are
unsure.

---

## Reverse / restore

From the Android side, with the `pulled_backups` folder from the install present:
```
python installer/restore_stock_gpt.py --yes          # stock GPT + userdata wipe
python installer/restore_env_misc_factory.py --yes   # env + misc back to factory
```
Then remove the Magisk modules (`blockgms_sysupdate`, `blockota_twilight`, `toolbox_export`) to
restore OTA/exports.

---

## Bundle contents

The prepared bundle (`partB-installer-dist.zip`, the Release asset) unzips to:

```
partB-installer/
  build/        envtool.py build_env.py ab_misc.py layout.py    (per-device env + layout logic)
  installer/    install.py (orchestrator) + per-stage scripts
  artifacts/    gpt_primary/backup, boota.img, dtboa.img, env_additions.json,
                ce_flash.img.gz, ce_storage.img.gz, RebootToCoreELEC.apk,
                script.coreelec.toolbox-*.zip
  magisk/       {device}-init_boot-patched.img                  (place your Magisk-patched image here)
  blockgms/ blockota/ toolbox_export/   (Magisk modules)
  flash/        user-update.sh                              (CoreELEC OS-update self-heal hook)
  payload/remote/   99-xiaomi-remote.hwdb  xiaomi.xml       (remote button mapping)
  platform-tools/   adb.exe fastboot.exe + DLLs             (bundled on Windows; added to PATH automatically)
  README.md     SHA256SUMS.txt                              (this guide + checksums)
```

It needs only Python 3 + adb (+ paramiko for stage 3)

---

## Credits

This work builds on research and tools from several people:
- **[dangerouslaser](https://github.com/dangerouslaser/ugoos-am9-pro-coreelec-emmc)** — Ugoos AM9
  Pro CoreELEC-on-eMMC research, the Amlogic USB-DNL burn/restore tooling, and the
  `cfgload` + `mount-storage.sh` boot method that informed our partition + boot analysis.
- **[gilgameshinter](https://github.com/gilgameshinter/)** — Provided the needed files and tests to add support for the Xiaomi TV Box S 3rd Gen
- **[U3knOwn](https://github.com/jamal2362)** — the **Reboot to CoreELEC** app and **TinyPPI**, plus the
  `repository.jamal2362` CoreELEC add-on repo.
- **Pro-me3us** — research on the Fire TV Cube dual-boot, the reference model for the
  boot-gate / kernel-injection approach.
- **[Pannal](https://github.com/pannal/CoreELEC)** - For his amazing work on custom coreelec 
  and Don't Panic Repo with PM4K.

The CoreELEC project and its contributors made the underlying OS and Amlogic device support
possible. This project is an unofficial, unsupported community effort and is not affiliated with or
endorsed by any of the above.
