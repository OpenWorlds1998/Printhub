# Third-party notices

The bed mesh capture in `mesh.py` (`reconstruct()` and the status-stream listening approach, plus the saved-file layout) is adapted from human-automatica/cc2-bed-mesh, which in turn adapted it from Sixth49/cc2-bed-mesh-sniffer. Both are MIT licensed.

## human-automatica/cc2-bed-mesh

```text
MIT License

Copyright (c) 2026 Human Automatica

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## cc2-bed-mesh-sniffer

The bed mesh capture method in `bed-mesh-server.py` (`reconstruct()` and the status-stream listening approach) is based on [Sixth49/cc2-bed-mesh-sniffer](https://github.com/Sixth49/cc2-bed-mesh-sniffer), commit d92585b.

```text
MIT License

Copyright (c) 2026 Sixth49

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Inspiration

[suchmememanyskill/bens-claude-cc-mesh-visualiser](https://github.com/suchmememanyskill/bens-claude-cc-mesh-visualiser), a bed mesh visualiser for the Centauri Carbon 1. No code is reused.

## Protocol reference

CC2 protocol details follow the community documentation in danielcherubini/elegoo-homeassistant (docs/CC2_PROTOCOL.md). No code from that project is included.

## FFmpeg

The Windows build of Printer Hub includes `ffmpeg.exe`, an LGPL build of FFmpeg from BtbN/FFmpeg-Builds (https://github.com/BtbN/FFmpeg-Builds). It is used only to read the camera of Bambu Lab X1 and H2 printers, and runs as a separate program. Printer Hub does not link to it.

FFmpeg is licensed under the GNU Lesser General Public License, version 2.1 or later. Its full license text ships inside the .exe as `FFMPEG_LICENSE.txt`. FFmpeg's source code is available at https://ffmpeg.org, and the build scripts at https://github.com/BtbN/FFmpeg-Builds.

To use a different FFmpeg build, place your own `ffmpeg.exe` in the same folder as `PrinterHub.exe`. Printer Hub uses that copy instead of the bundled one.
