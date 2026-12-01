"""Capture a Fortune City transaction list and recognize its text on macOS."""

import argparse
from contextlib import closing
import ctypes
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys
import tempfile
import time


def recognize(path):
    from Foundation import NSURL
    import objc
    import Vision

    if not path.is_file():
        raise FileNotFoundError(f"Image file does not exist: {path}")
    records = []
    with objc.autorelease_pool():
        request = Vision.VNRecognizeTextRequest.alloc().init()
        request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
        request.setUsesLanguageCorrection_(False)
        url = NSURL.fileURLWithPath_(str(path.resolve()))
        handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(url, {})
        succeeded, error = handler.performRequests_error_([request], None)
        if not succeeded:
            detail = f": {error}" if error else ""
            raise RuntimeError(f"Apple Vision could not recognize text in {path.name}{detail}")

        for observation in request.results() or ():
            candidates = observation.topCandidates_(1)
            if not candidates:
                continue
            candidate = candidates[0]
            box = observation.boundingBox()
            records.append({
                "text": str(candidate.string()),
                "confidence": candidate.confidence(),
                "x": box.origin.x,
                "y": 1 - box.origin.y - box.size.height,
                "width": box.size.width,
                "height": box.size.height,
            })

    return sorted(records, key=lambda record: (record["y"], record["x"]))


def calibrate(pg):
    corners = []
    for corner in ("upper-left", "lower-right"):
        print(f"Move the mouse to the list's {corner} corner within 5 seconds.", flush=True)
        time.sleep(5)
        point = pg.position()
        corners.extend(point)
        print(f"Recorded {point.x}, {point.y}.", flush=True)
    return tuple(corners)


def mirror_window_bounds():
    from AppKit import NSWorkspace
    from Quartz import CGWindowListCopyWindowInfo, kCGNullWindowID, kCGWindowListOptionOnScreenOnly

    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    if app is None or app.bundleIdentifier() != "com.apple.ScreenContinuity":
        return None

    windows = CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID)
    for window in windows or ():
        if window.get("kCGWindowOwnerPID") != app.processIdentifier() or window.get("kCGWindowLayer") != 0:
            continue
        bounds = window["kCGWindowBounds"]
        x, y, width, height = (bounds[key] for key in ("X", "Y", "Width", "Height"))
        if height < 400 or not 0.35 <= width / height <= 0.60:
            continue
        return x, y, width, height
    return None


def mirror_list_region():
    bounds = mirror_window_bounds()
    if bounds is None:
        return None
    x, y, width, height = bounds
    # The Categories date drawer occupies this portion of the mirrored phone window.
    return (
        round(x + width * 138 / 696), round(y + height * 986 / 1532),
        round(x + width * 679 / 696), round(y + height * 1368 / 1532),
    )


def wait_for_mirror_list():
    print("Open the category's Date list, then switch to iPhone Mirroring within 90 seconds.", flush=True)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        region = mirror_list_region()
        if region is not None:
            return region
        time.sleep(0.25)
    raise RuntimeError("No foreground iPhone Mirroring window appeared within 90 seconds.")


def crop_region(screenshot, region, screen_size):
    # The mouse uses screen points. Keep the screenshot's original Retina pixels.
    x1, y1, x2, y2 = region
    scale_x = screenshot.width / screen_size[0]
    scale_y = screenshot.height / screen_size[1]
    return screenshot.crop((
        math.floor(x1 * scale_x),
        math.floor(y1 * scale_y),
        math.ceil(x2 * scale_x),
        math.ceil(y2 * scale_y),
    ))


def check_permissions(needs_scroll):
    from Quartz import CGPreflightScreenCaptureAccess

    if not CGPreflightScreenCaptureAccess():
        raise RuntimeError("Enable Screen & System Audio Recording for the app running this command, then relaunch it.")
    if needs_scroll:
        services = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        services.AXIsProcessTrusted.argtypes = []
        services.AXIsProcessTrusted.restype = ctypes.c_bool
        if not services.AXIsProcessTrusted():
            raise RuntimeError("Enable Accessibility for the app running this command, then relaunch it.")


def swipe(pg, x, start_y, end_y):
    pg.moveTo(x, start_y)
    pg.mouseDown(button="left", _pause=False)
    try:
        pg.dragTo(x, end_y, 0.48, pg.easeOutQuad, button="left", mouseDownUp=False, _pause=False)
        time.sleep(0.16)
    finally:
        pg.mouseUp(button="left", _pause=False)


def capture_frames(pg, args, output, db, region, screen_size, mirror_bounds=None):
    x1, y1, x2, y2 = region
    previous_signature = None
    previous_text = []
    unchanged = 0
    for index in range(args.max_frames):
        pg.failSafeCheck()
        with pg.screenshot() as screenshot:
            if ((args.mirror_list and mirror_list_region() != region)
                    or (mirror_bounds is not None and mirror_window_bounds() != mirror_bounds)):
                raise RuntimeError("iPhone Mirroring moved or lost focus. Saved frames are in the printed run folder.")
            frame = crop_region(screenshot, region, screen_size)
        path = output / f"{index:05d}.png"
        with frame:
            signature = hashlib.sha256(frame.tobytes()).digest()
            frame.save(path)
        records = recognize(path)
        visible_text = sorted((record["text"], record["y"]) for record in records
                              if record["confidence"] > 0.65 and 0.055 < record["y"] < 0.88)
        ocr_path = path.with_suffix(".json")
        ocr_path.write_text(json.dumps(records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        with db:
            db.execute("INSERT INTO frames VALUES (?, ?, ?, ?)", (
                index, path.name, ocr_path.name, len(records),
            ))
        print(f"Frame {index}: {len(records)} text elements", flush=True)

        stationary_text = (visible_text and len(visible_text) == len(previous_text)
                           and all(text == old_text and abs(y - old_y) < 0.012
                                   for (text, y), (old_text, old_y) in zip(visible_text, previous_text)))
        unchanged = unchanged + 1 if signature == previous_signature or stationary_text else 0
        if unchanged >= 4:
            print("The capture area stayed unchanged after four scroll attempts.")
            return "stalled"
        if index + 1 == args.max_frames:
            return "frame_limit"
        previous_signature, previous_text = signature, visible_text
        pg.failSafeCheck()
        if ((args.mirror_list and mirror_list_region() != region)
                or (mirror_bounds is not None and mirror_window_bounds() != mirror_bounds)):
            raise RuntimeError("iPhone Mirroring moved or lost focus. Saved frames are in the printed run folder.")
        x = (x1 + x2) // 2
        if args.swipe:
            start_y = y2 - round((y2 - y1) * 0.115)
            swipe(pg, x, start_y, start_y - round((y2 - y1) * 0.545))
        else:
            pg.moveTo(x, (y1 + y2) // 2)
            pg.scroll(-args.scroll_clicks)
        time.sleep(args.settle_seconds)


def capture(args, mirror_bounds=None):
    check_permissions(needs_scroll=args.max_frames > 1)
    import pyautogui as pg

    screen_size = pg.size()
    width, height = screen_size
    if args.mirror_list:
        region = wait_for_mirror_list()
        print(f"Detected list bounds: {' '.join(map(str, region))}", flush=True)
    else:
        region = args.region or calibrate(pg)
    x1, y1, x2, y2 = region
    if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
        raise ValueError(f"Enter an upper-left and lower-right corner within the {width}×{height} primary display.")

    args.output.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="run-", dir=args.output)).resolve()
    with closing(sqlite3.connect(output / "capture.sqlite3")) as db:
        db.executescript("""
            CREATE TABLE capture (
                x1 INTEGER, y1 INTEGER, x2 INTEGER, y2 INTEGER,
                screen_width INTEGER, screen_height INTEGER, status TEXT
            );
            CREATE TABLE frames (
                frame_number INTEGER PRIMARY KEY, image_file TEXT NOT NULL,
                ocr_file TEXT NOT NULL, text_count INTEGER NOT NULL
            );
        """)
        with db:
            db.execute("INSERT INTO capture VALUES (?, ?, ?, ?, ?, ?, 'running')", (*region, *screen_size))
        status = "failed"
        exit_code = 0
        try:
            print(f"Saving to {output}", flush=True)
            if not args.mirror_list and mirror_bounds is None:
                print("Bring the transaction list to the foreground. Capture starts in 5 seconds.", flush=True)
                time.sleep(5)
            status = capture_frames(pg, args, output, db, region, screen_size, mirror_bounds)
        except (pg.FailSafeException, KeyboardInterrupt):
            status = "interrupted"
            exit_code = 130
            print("Capture stopped. Saved frames are available in the run folder.", file=sys.stderr)
        finally:
            with db:
                db.execute("UPDATE capture SET status = ?", (status,))
    return exit_code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--image", type=Path, help="recognize an existing screenshot without using the mouse or screen")
    source.add_argument("--region", nargs=4, type=int, metavar=("X1", "Y1", "X2", "Y2"), help="reuse the list bounds in screen points")
    source.add_argument("--mirror-list", action="store_true", help="find the Fortune City Date list in the active iPhone Mirroring window")
    parser.add_argument("--output", type=Path, default=Path("captures"), help="parent directory for capture runs")
    parser.add_argument("--max-frames", type=int, default=2000, help="use 1 to capture a preview without scrolling")
    parser.add_argument("--scroll-clicks", type=int, default=3, help="downward scroll clicks per frame")
    parser.add_argument("--swipe", action="store_true", help="advance the list with a simulated touch swipe")
    parser.add_argument("--settle-seconds", type=float, default=1.2, help="delay after each scroll")
    args = parser.parse_args()
    if args.max_frames < 1 or args.scroll_clicks < 1:
        parser.error("--max-frames and --scroll-clicks must be positive")
    if not math.isfinite(args.settle_seconds) or args.settle_seconds < 0:
        parser.error("--settle-seconds must be finite and nonnegative")
    if sys.platform != "darwin":
        parser.error("Apple Vision requires macOS")

    try:
        if args.image:
            print(json.dumps(recognize(args.image), indent=2, ensure_ascii=False))
            return 0
        return capture(args)
    except KeyboardInterrupt:
        print("Capture stopped.", file=sys.stderr)
        return 130
    except ModuleNotFoundError as error:
        print(f"{error}. Install the packages with python -m pip install -r requirements.txt.", file=sys.stderr)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(error, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
