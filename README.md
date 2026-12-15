# Clipper

A small video clipping tool that runs on your own computer. Cut clips from a YouTube link or a local video, either by typing timestamps or by letting it find the best moments. It has a browser interface and a command line.

No accounts, no cloud, no AI models to download. Two tiny Python files, plus ffmpeg and yt-dlp.

![Clipper web interface](docs/screenshot.png)

## Features

- Clip from a **YouTube link** or a **local file** (video or audio). For YouTube, only the parts you ask for are downloaded.
- Cut by **timestamps**, by **pasting chapters** from a YouTube description, or by marking start and end while the video plays
- **Auto-find highlights**: uses YouTube's "Most replayed" graph when there is one, otherwise audio loudness
- **Reframe** to 9:16 (Reels, Shorts, TikTok), 4:5 or 1:1, with a crop or blurred-background option and a crop position slider
- **Watermark** in any corner, sized automatically from each video's resolution, with a live preview. Logos are saved for next time.
- **Join** all clips into one video
- Progress bar, **Cancel**, and clips are never overwritten
- Friendly error messages, an **Update yt-dlp** button, and `doctor` to check your setup
- One-click launchers: `start.bat` (Windows) and `start.sh` (macOS/Linux)

## Requirements

- Python 3.9 or newer
- [ffmpeg](https://ffmpeg.org/) on your PATH
- yt-dlp (`pip install -r requirements.txt`)

Windows: `winget install ffmpeg`  |  macOS: `brew install ffmpeg`  |  Linux: `sudo apt install ffmpeg`

## Quick start

**Windows:** double-click `start.bat`. It checks everything, installs yt-dlp the first time, and opens the page.

**macOS / Linux:** run `bash start.sh`.

**Any system:**

    pip install -r requirements.txt
    python webui.py

Then open http://127.0.0.1:8765 (it opens by itself). Finished clips are saved in the `clips` folder.

Options: `python webui.py --port 8800 -o my_clips --no-browser`

### Using the page

1. Paste a YouTube link or a file path, or drop a video on the page, then press **Load**.
2. Press **Mark start** and **Mark end** (keys `I` and `O`) while it plays, press **Paste timestamps / chapters**, or press **Auto-find highlights**.
3. Pick a Format: Original, or reframe to 9:16, 4:5 or 1:1.
4. Optional: under **Watermark**, press **Choose image...**, pick a logo, choose a corner, size and opacity. The player shows a live preview.
5. Press **Cut clips**. You can cancel at any time.

YouTube giving you sign-in or bot errors? Open "Having sign-in or bot errors?" on the page, press **Update yt-dlp** first, and if that is not enough pick the browser you are signed in to YouTube with.

## Command line

    python clipper.py clip "https://youtu.be/XXXX" -t 1:30-2:10 -t "5:00-5:45 funny moment"
    python clipper.py clip video.mp4 -f times.txt
    python clipper.py clip video.mp4 -f chapters.txt --join
    python clipper.py auto video.mp4 -n 3 -l 20 --dry-run
    python clipper.py doctor

`times.txt` has one clip per line, with an optional label and `#` for comments. A line is either a range or a chapter marker like in a YouTube description. A chapter runs until the next one starts (the last one runs to the end of the video):

    1:30-2:10 intro hook
    12:04-12:40 best joke

    0:00 Intro
    2:15 The setup
    9:40 Big reveal

| Option | What it does |
| --- | --- |
| `-o folder` | Output folder (default `clips`) |
| `--reframe [crop\|blur]` | Reframe for Reels, Shorts or feed (`--vertical` also works) |
| `--aspect 9:16\|4:5\|1:1` | Shape used by `--reframe` (default 9:16) |
| `--crop-x 50` | Crop position: 0 far left, 50 centre, 100 far right |
| `-q 1080` | Maximum YouTube resolution (default 720) |
| `--crf 20` | Quality 14 to 32, lower is better and bigger (default 20) |
| `--fast` | Local files only: instant stream copy, cuts snap to keyframes |
| `--join` | Also join all clips into one video |
| `--watermark logo.png` | Stamp an image on the video |
| `--wm-pos bl` | Corner: `bl` (default), `br`, `tl`, `tr` |
| `--wm-size 12` | Watermark width as % of the video width (default 12) |
| `--wm-opacity 100` | Watermark opacity, 10 to 100 (default 100) |
| `--cookies-from-browser chrome` | Use that browser's YouTube login (fixes sign-in and bot checks) |
| `-n`, `-l` | (`auto`) How many clips, and how long each is in seconds |

Time formats: `90`, `1:30`, `01:02:03`, `1m30s`.

## Watermark

Choose a PNG (with a transparent background looks best), JPG, WebP or BMP. The size is worked out from the resolution of the video being exported, so it looks the same on 360p, 1080p and 4K:

- Width is 12% of the video width by default (5% to 30% in the page, `--wm-size` on the command line).
- A tall logo is shrunk so it never covers more than a quarter of the video height.
- The gap from the edges is 3% of the video width.
- For reframed exports the size is based on the output frame (for example 1080 x 1920). With the blurred-background option the logo sits in the corner of the whole frame.
- Phone videos that are stored rotated are handled correctly.
- Logos you choose in the page are copied to the `logos` folder next to the tool, so you can pick them again next time. Hover a logo and press x to delete it.
- Adding a watermark, reframing or joining means the clips are re-encoded, so fast cut is ignored then.

## How auto-highlights work

It is simple signal analysis, not a neural network. If the YouTube video has a "Most replayed" graph, the busiest stretches are picked. Otherwise ffmpeg measures loudness every second and the loudest non-overlapping windows are picked. It is a good starting point, so check the results before you cut.

## Notes

- YouTube is the tested source. Other sites supported by yt-dlp may work but are not tested.
- Auto-captions, face tracking and GPU encoding are left out on purpose, to keep Clipper small.

## Tests

    python -m unittest discover -s tests -v

Tests that need ffmpeg are skipped if it is not installed.

## Security

The web interface only listens on `127.0.0.1` and rejects requests that come from other websites. Do not expose it to a network.

## Responsible use

Only clip content you made or have permission to use, and follow the terms of the sites you download from.

## License

MIT, see [LICENSE](LICENSE). Changes are listed in [CHANGELOG.md](CHANGELOG.md).
