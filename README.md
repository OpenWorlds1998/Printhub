# Printer Hub

A local web app for your Elegoo Centauri Carbon 2 and Bambu Lab printers. It runs on your own computer and talks to the printers over your home network. Nothing goes through the cloud.

## What it does

| Feature | Centauri Carbon 2 | Bambu Lab |
|---|---|---|
| Printer list (add, edit, remove) | ✅ | ✅ |
| Live status, temperatures and progress | ✅ | ✅ |
| Camera | ✅ | ✅ (P1/A1 and X1/H2; ffmpeg is built into the .exe) |
| Pause, resume, stop | ✅ | ✅ |
| Set nozzle/bed temperature, heaters off | ✅ | ✅ |
| Overhead light, print speed mode | ✅ | ✅ (speed during prints only) |
| Upload (drag and drop) and delete files | ✅ (.gcode; also lists a USB drive) | ✅ (.3mf, .gcode on the SD card) |
| Start a print with filament mapping | ✅ (CANVAS) | ✅ (AMS, sliced .3mf files) |
| Bed mesh capture, history and compare | ✅ | – |

## Before you start

**Centauri Carbon 2:** On the printer, turn on **Settings › LAN Only**. The same screen shows the IP address and access code. LAN Only turns off the Elegoo cloud connection. The printer allows about 4 apps at once (slicer, phone app and so on), and its camera allows one viewer at a time.

**Bambu Lab:** Turn on **LAN Only Mode** (or Developer/LAN mode on newer firmware). You need the IP address, the access code, and the serial number (Settings › Device). Files go to the printer's SD card or internal storage.

## Option 1: Portable Windows app (.exe)

Copy `PrinterHub.exe` anywhere, such as a USB stick. Double-click it and Printer Hub opens in its own window; close the window to quit. It saves its data, and a log file (`printerhub.log`), in a `PrinterHubData` folder next to the .exe. To use Printer Hub from your phone, start it with `PrinterHub.exe --server --host 0.0.0.0` instead: it then runs without a window until you stop it in Task Manager.

To build the .exe, pick one:

- **On your Windows PC:** install Python 3.9+ from python.org (tick "Add python.exe to PATH"), then double-click `build_exe.bat`. The app appears in `dist\PrinterHub.exe`.
- **Without installing Python:** put this folder in a GitHub repository, open the **Actions** tab, run **Build PrinterHub.exe**, and download the result from that run's artifacts.

The .exe includes ffmpeg for the Bambu X1/H2 camera, so it's larger than the app alone. The build log shows its exact size and SHA-256 fingerprint, and the download includes `PrinterHub.exe.sha256`. When running from Python instead of the .exe, the X1/H2 camera needs ffmpeg installed separately.

Windows SmartScreen may warn the first time because the .exe isn't code-signed. Choose **More info › Run anyway**.

## Option 2: Run with Python (any OS)

```
pip install -r requirements.txt
python server.py
```

Your browser opens http://localhost:8080. Options: `--port 9000`, `--no-browser`, and `--host 0.0.0.0` to use it from your phone on the same Wi-Fi. That last option exposes your access codes to anyone on your network, so only use it on a network you trust.

## Using it

- **Home page:** every printer as a card with a live camera preview (untick **Camera previews** to turn them off). Click a card to open that printer's own page.

- **Add printer:** choose the type and enter the name, IP address and access code. The CC2's serial number is found automatically.
- **Camera:** toggles a live view on the printer's card.
- **Files:** upload, delete and (for the CC2) start prints. When you click **Print…**, Printer Hub reads which filaments the file uses and the spools loaded in your CANVAS, and suggests a slot for each one by matching material and color. Click a different slot to change it. Only slots that hold filament can be chosen. You also get bed-leveling and timelapse options.
- **Bed mesh (CC2):** click **Arm capture**, then start Auto Bed Leveling on the printer's touchscreen. The grid fills in as the printer probes and saves automatically when it's done. Click a saved mesh to view it, or tick two to see what changed between them. Files are saved in the same format as [cc2-bed-mesh](https://github.com/human-automatica/cc2-bed-mesh), so captures can be moved between the two tools.

## Good to know

- The CC2 network protocol isn't officially documented. This app follows the community documentation in [elegoo-homeassistant](https://github.com/danielcherubini/elegoo-homeassistant) (docs/CC2_PROTOCOL.md). A firmware update could change things.
- The bed mesh is rebuilt from the positions the printer reports while probing. It isn't read from the mesh stored on the printer, so treat it as a close picture rather than a calibration certificate.
- Access codes are saved in `printers.json` in the data folder. Keep that folder private.

## Files

- `server.py`: web server and API
- `drivers.py`: printer connections (CC2 over MQTT/HTTP; Bambu over MQTT/TLS and FTPS)
- `mesh.py`: bed mesh capture and storage
- `index.html`: the interface
- `build_exe.bat`, `.github/workflows/build-exe.yml`: build the portable .exe

## Versions and releases

The current version is in the `VERSION` file, and every change is listed in `CHANGELOG.md`. The dashboard header and the startup window show the version, and so does Windows under PrinterHub.exe › Properties › Details.

To publish a new version:

1. Update `VERSION` (for example to `1.0.1`) and add a section for it at the top of `CHANGELOG.md`.
2. Commit and push, then on GitHub open **Releases › Draft a new release**, type the tag (for example `v1.0.1`, matching `VERSION` with a `v` in front) and click **Publish release**. Pushing a tag with git (`git push origin v1.0.1`) works too.
3. GitHub builds the .exe and attaches it to the Release page, with `PrinterHub.exe`, its SHA-256 fingerprint, and the changelog notes.

Running **Build PrinterHub.exe** by hand from the Actions tab still works for test builds; those aren't published as a Release.
