"""Write a non-loaded launchd configuration alongside the cutover package."""
import pathlib
import plistlib
import sys

root = pathlib.Path(__file__).resolve().parent
if len(sys.argv) != 2 or sys.argv[1] not in {"cto", "browser-owner"}:
    raise SystemExit("usage: prepare-service.py cto|browser-owner")
role = sys.argv[1]
label = "com.heydonna.cto-tmux-bridge" if role == "cto" else "com.heydonna.browser-owner-bridge"
logs = pathlib.Path.home() / "Library/Logs"
path = root / (label + ".plist.pending")
with path.open("xb") as output:
    plistlib.dump({
        "Label": label,
        "ProgramArguments": ["/bin/bash", str(root / "launch-role-bridge.sh"), role],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "StandardOutPath": str(logs / (label + ".log")),
        "StandardErrorPath": str(logs / (label + ".log")),
    }, output)
print(path)
