# Changelog

## 1.1.0

Same two files, same light footprint. Nothing new to install.

- **Progress bar and Cancel** while cutting; each clip appears as soon as it is finished.
- **Clips are never overwritten.** Cutting the same part again saves `..._2.mp4`.
- **Reframe to 9:16, 4:5 or 1:1**, with crop or blurred background, and a **crop position slider** (the dashed box on the player shows what is kept).
- **Watermark in any corner**, and **saved logos**: pick a logo once, it is kept in the `logos` folder for next time.
- **Chapters**: paste a YouTube description (`0:00 Intro`) and each chapter becomes a clip, or use the video's own chapters with one click.
- **Join** all clips into one video.
- **Friendlier errors** for the usual YouTube problems (bot check, private or members-only video, region block, outdated yt-dlp), instead of raw tool output.
- **Update yt-dlp button**, a health banner when ffmpeg or yt-dlp is missing or old, and an optional "use my browser's login" setting for sign-in errors.
- **Quality choice** (high, balanced, smaller files), **Open clips folder** button, remembered settings.
- Non-English video titles no longer break on Windows.
- `clipper doctor` checks the setup.
- `start.sh` launcher for macOS and Linux.
- Unit tests and GitHub Actions (Python 3.9 and 3.13).
- Fixed the README screenshot link. Python 3.9 or newer is now required.

## 1.0.0

- Cut clips from a YouTube link or local file by timestamps; downloads only the parts you ask for.
- Auto-find highlights ("Most replayed" graph, or audio loudness).
- Local web page and command line; Windows `start.bat`.
- Vertical 9:16 export, and a watermark sized from each video's resolution.
