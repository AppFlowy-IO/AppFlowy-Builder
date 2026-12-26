"""Start a packaged desktop app and require that it stays open."""

import subprocess
import sys

SECONDS = 30


def check(command, seconds=SECONDS):
    app = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        code = app.wait(seconds)
    except subprocess.TimeoutExpired:
        app.kill()
        app.wait()
        print(f"The app was still open after {seconds} seconds.")
    else:
        # Even exit code 0 means that a user would see the app disappear.
        raise SystemExit(f"::error::The app closed by itself with exit code {code}, so this version must not be "
                         "registered with Shorebird. Fix the cause and start a new release.")


if __name__ == "__main__":
    check(sys.argv[1:])
