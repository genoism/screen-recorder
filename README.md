# Screen Recorder

A small, free screen recorder for Windows, built around [ffmpeg](https://ffmpeg.org).

![The Screen Recorder window](docs/screenshot.png)

## Features

- Record the full screen, or drag a box around the area you want
- Pause and resume, and still get a single MP4
- 30, 60 or 144 fps
- PC sound, a microphone, or both
- Hotkeys that work from any app, and that you can change
- Minimizes while recording, and never shows up in your video

## Install

1. Download `ScreenRecorder.exe` from the [latest release](https://github.com/genoism/screen-recorder/releases/latest) and open it.
2. If ffmpeg isn't on your PC, the app offers to download it for you. This happens once, and takes one click.

The download is the official [gyan.dev](https://www.gyan.dev/ffmpeg/builds/) build of ffmpeg 9.1 (119 MB), checked against a fixed checksum. An ffmpeg you already have, or an `ffmpeg.exe` next to the app, is used instead when there is one.

The app isn't code-signed, so Windows may show a SmartScreen warning the first time. If you'd rather not run the exe, run the source instead.

## Default hotkeys

| Action | Keys |
| --- | --- |
| Start / stop | Ctrl+Shift+F9 |
| Pause / resume | Ctrl+Shift+F10 |

To change one, click it in the window and press the new keys.

## Quality

- **High** looks nearly identical to your screen and plays in any normal player. It uses your NVIDIA card if you have one, and the processor otherwise.
- **Lossless** keeps every pixel exactly. Files are larger, and many players and editors can't open them. VLC should.

## Good to know

- Developed and tested on Windows 11 with one monitor. With several monitors it switches to a slower capture method that has had little testing.
- Sound can land a few hundredths of a second after the picture, depending on your audio device.
- If a recording can't be put together at the end, the pieces are kept in a `.recording …` folder next to your videos.

## Run or build from source

You need Python 3.11 or newer. The app itself uses only the standard library.

```
python "Screen Recorder.pyw"
```

To build the exe:

```
pip install pyinstaller
pyinstaller --onefile --windowed --name ScreenRecorder --icon icon.ico --add-data "icon.ico;." "Screen Recorder.pyw"
```

## License

[MIT](LICENSE). ffmpeg is a separate project with its own license and is not included.
