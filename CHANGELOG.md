# Changelog

Printer Hub uses version numbers of the form MAJOR.MINOR.PATCH:
a fix raises PATCH (1.0.1), a new feature raises MINOR (1.1.0), and a change that breaks something existing raises MAJOR (2.0.0).

## [1.2.0] - 2026-12-23

### Added
- Start prints on Bambu Lab printers from sliced `.3mf` files on the printer (exported from Bambu Studio with File › Export › Export plate sliced file):
  - Pick the plate, with its picture, print time, weight and filament count.
  - Map each filament in the plate to an AMS slot, AMS HT or external spool. Suggestions match material and color, and on dual-nozzle printers (H2D) only slots on the nozzle each filament was sliced for. Choosing a slot on the other nozzle shows a warning.
  - Options: auto bed leveling, flow dynamics calibration, timelapse.
  - The print command follows Bambu Studio: `project_file` with `ams_mapping` and `ams_mapping2`; the file address is `file:///sdcard/…` on X1, P1 and A1 printers and `ftp:///…` on newer ones.
- AMS panel on Bambu printer pages: each slot's material and color, and on the H2D which nozzle each AMS feeds.
- Bambu printers report their model and firmware version on the printer page.
- Accent color: choose from nine colors, including Bambu Green, with the palette button in the top bar. The choice is saved in `PrinterHubData\settings.json`, so the app window and any browser use the same color.

### Fixed
- H2 series: chamber temperature (and the bed and nozzle temperatures on firmware that only reports them in the newer format) now show instead of "–".

## [1.1.1] - 2026-12-23

### Fixed
- Bambu printers could pause mid-print or freeze their screen while Printer Hub was open. Printer Hub was restarting camera streams too often, and each restart costs the printer a full secure handshake:
  - The page stops asking for camera pictures while the window is minimized or hidden, so the stream closes and stays closed until you look again.
  - A camera stream stays open for 45 seconds after the last viewer, so moving between pages doesn't restart it.
  - Bambu cameras: Printer Hub makes one camera connection per printer each time it starts. A working stream stays connected until Printer Hub closes, so the printer sets up its camera at most once per session. If the connection fails or drops, Printer Hub doesn't try again on its own: click **Retry**, which now appears in the camera area on the home page cards and the printer page.
  - Bambu camera pictures update twice a second, which keeps Printer Hub's own CPU use low while streams stay connected.
  - Centauri Carbon 2 cameras retry three times (after 10, 20 and 40 seconds), then wait for **Retry**.
  - No camera connection is attempted while the printer's own connection is down.
  - Camera type detection now only checks whether port 322 is open; it no longer sends data to port 6000 on X1/H2 printers.
- Bambu status: a full status refresh is requested at most once every 5 minutes, even if the connection drops and comes back. Reconnects wait longer (5 s up to 2 minutes).
- Home page camera previews start one after another, spread out, instead of all at once.

## [1.1.0] - 2026-12-22

### Added
- Printer Hub opens in its own app window (Microsoft Edge's app mode, or Chrome's), with no console window. Without Edge or Chrome it uses the default browser.
- Closing the window quits Printer Hub, including any camera connections.
- Starting PrinterHub.exe while it's already running opens a window on the running copy instead of showing an error.
- `PrinterHub.exe --server` runs without a window and keeps running, for use from other devices.
- Messages, including camera diagnostics, go to `PrinterHubData\printerhub.log`.
- The page has its own icon in the window and taskbar.

## [1.0.4] - 2026-12-22

### Fixed
- Bambu X1/H2 camera: "Too many RTSP redirects". The camera redirects any request that isn't addressed to its own rtsps:// address. The relay now rewrites ffmpeg's requests to the camera's own address (and recomputes a Digest password answer for it), so the camera sees exactly what it expects.
- Centauri Carbon 2: when the printer itself is unreachable, the camera area now says so instead of suggesting the camera is busy.

## [1.0.3] - 2026-12-22

### Fixed
- Bambu X1/H2 camera: the camera's replies can point ffmpeg back to the printer's own secure address, where Windows ffmpeg rejects the self-signed certificate ("Creating security context failed (0x80090325)"). The relay now rewrites those addresses to point at itself and accepts the follow-up connections, so ffmpeg never makes a secure connection itself.
- The Printer Hub window now logs the camera's replies (status line and redirect address) to help diagnose camera problems.

## [1.0.2] - 2026-12-22

### Fixed
- Bambu X1/H2 camera on Windows: ffmpeg's built-in TLS couldn't complete the secure connection to the camera ("Unknown error occurred"). Printer Hub now makes the secure connection itself, with the same TLS it already uses for status and controls, and hands ffmpeg the plain stream on this computer only.
- Camera error messages now show ffmpeg's most specific line instead of the generic last one.

## [1.0.1] - 2026-12-22

### Fixed
- Bambu X1/H2 camera: when the stream can't start, the card now says why (liveview turned off, access code refused, camera unreachable) instead of "The camera stream ended". ffmpeg's own error is also printed in the Printer Hub window, with the access code hidden.
- Print speed percentages now match each brand: Centauri Carbon 2 runs Silent, Balanced, Sport and Ludicrous at 50, 100, 125 and 150%; Bambu Lab at 50, 100, 124 and 166%.

### Changed
- Bambu camera type now defaults to Auto-detect, which tries the P1/A1 camera first and switches to the X1/H2 stream when that isn't available.

## [1.0.0] - 2026-12-17

First release.

### Dashboard
- Home page with a card for every printer: live camera preview, status, current file, progress, time left and temperatures. Camera previews can be turned off.
- A page for each printer with a large live camera (full screen and reconnect), the current print with thumbnail, progress, layer, elapsed and remaining time, and Pause, Resume and Stop.
- Add, edit and remove printers. Data is kept in a `PrinterHubData` folder beside the program.

### Elegoo Centauri Carbon 2
- Live status over the printer's LAN Only connection; finds the serial number automatically.
- Nozzle and bed temperature, heaters off, overhead light, print speed mode (Silent, Balanced, Sport, Ludicrous), part fan and firmware version.
- CANVAS slot overview, and starting a print with each filament mapped to a CANVAS slot (suggested by material and color).
- Files on the printer and on a USB drive, with thumbnails; drag-and-drop upload; delete.
- Bed mesh capture during Auto Bed Leveling, saved history, flatness rating and comparison between captures. Files are compatible with cc2-bed-mesh.

### Bambu Lab
- Live status; pause, resume and stop; nozzle and bed temperature, light and print speed (speed during prints only).
- Camera for P1/A1 and X1/H2 printers; ffmpeg is built into the Windows program for X1/H2.
- Files on the printer's storage: list, upload and delete.

### Security
- Listens only on the local computer by default; refuses requests from other websites and DNS-rebinding attempts.
- No internet connections while running; no accounts or telemetry.
- Windows build records a SHA-256 fingerprint of `PrinterHub.exe`.
