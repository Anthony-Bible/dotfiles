#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["playwright>=1.45"]
# ///
"""Record a seekable Finale page to MP4, frame by frame (no dropped frames, no real-time capture).

The page must define, once loaded:
    window.finale = { duration: <ms>, seek(ms) { ...render the frame at ms... } }
seek() must be pure: the frame depends only on ms, never on wall-clock time or earlier calls. The page is
opened with ?record=1 so it can hide controls and skip its own autoplay loop. Before recording, seek() is
checked for purity (same pixels whatever order frames are reached in); --no-check skips that.

Usage:
  record_finale.py PAGE.html OUT.mp4 [--fps 30] [--width 1080] [--height 1920] [--scale 1]
"""
import argparse
import hashlib
import pathlib
import random
import shutil
import subprocess
import sys


def frame_times(duration, fps):
    """The ms to seek for each frame: round(duration*fps) frames (at least one), the last one at duration."""
    n = max(1, int(round(duration / 1000 * fps)))
    return [duration if i == n - 1 else i * 1000 / fps for i in range(n)]


def check_purity(page, duration, samples=8):
    """Seek sample points in order, then again in a scrambled order with random seeks between; a pure seek()
    renders identical pixels both times. Returns the ms values whose frames differ."""
    rng = random.Random(1)
    pts = [round(duration * (i + 0.5) / samples) for i in range(samples)]

    def shot(ms):
        page.evaluate("ms => window.finale.seek(ms)", ms)
        return hashlib.md5(page.screenshot(type="png")).hexdigest()

    first = {ms: shot(ms) for ms in pts}
    order = pts[:]
    rng.shuffle(order)
    bad = []
    for ms in order:
        shot(rng.randrange(0, int(duration) + 1))
        if shot(ms) != first[ms]:
            bad.append(ms)
    return sorted(bad)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("page")
    ap.add_argument("out")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--width", type=int, default=1080)
    ap.add_argument("--height", type=int, default=1920)
    ap.add_argument("--scale", type=float, default=1.0, help="device scale factor")
    ap.add_argument("--crf", type=int, default=18)
    ap.add_argument("--no-check", action="store_true", help="skip the seek() purity check")
    args = ap.parse_args()

    if not shutil.which("ffmpeg"):
        sys.exit("record_finale: ffmpeg not found on PATH")
    from playwright.sync_api import sync_playwright

    url = pathlib.Path(args.page).resolve().as_uri() + "?record=1"
    with sync_playwright() as p:
        browser = None
        for kw in ({"channel": "chrome"}, {}):  # installed Chrome first, then Playwright's own Chromium
            try:
                browser = p.chromium.launch(**kw)
                break
            except Exception as e:  # noqa: BLE001
                err = e
        if browser is None:
            sys.exit("record_finale: no Chromium available (%s); try `uvx playwright install chromium`" % err)
        page = browser.new_page(viewport={"width": args.width, "height": args.height},
                                device_scale_factor=args.scale)
        page.goto(url, wait_until="networkidle")
        page.evaluate("document.fonts.ready")
        page.wait_for_function("window.finale && typeof window.finale.seek === 'function'", timeout=15000)
        duration = page.evaluate("window.finale.duration")
        times = frame_times(duration, args.fps)
        frames = len(times)
        if not args.no_check:
            impure = check_purity(page, duration)
            if impure:
                browser.close()
                sys.exit("record_finale: seek() is not pure: frames at %s ms differ when reached in another "
                         "order. Derive every property from ms alone (no transitions, timers or carried "
                         "state), or pass --no-check." % impure)
        print("record_finale: %d frames at %dfps (%.1fs)" % (frames, args.fps, duration / 1000), file=sys.stderr)

        ff = subprocess.Popen(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "image2pipe", "-framerate", str(args.fps),
             "-c:v", "png", "-i", "-", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", str(args.crf),
             "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-movflags", "+faststart", args.out],
            stdin=subprocess.PIPE)
        try:
            for i, ms in enumerate(times):
                page.evaluate("ms => window.finale.seek(ms)", ms)
                ff.stdin.write(page.screenshot(type="png"))
                if i % (args.fps * 5) == 0:
                    print("record_finale: frame %d/%d" % (i, frames), file=sys.stderr)
        finally:
            ff.stdin.close()
            ff.wait()
            browser.close()
        if ff.returncode != 0:
            sys.exit("record_finale: ffmpeg failed (%d)" % ff.returncode)
    print(args.out)


if __name__ == "__main__":
    main()
