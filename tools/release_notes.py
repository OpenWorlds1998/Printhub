"""Print the CHANGELOG section for the version in VERSION (used for GitHub Release notes)."""
import re
from pathlib import Path

root = Path(__file__).resolve().parent.parent
version = (root / "VERSION").read_text(encoding="utf-8").strip()
text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
m = re.search(rf"^## \[?{re.escape(version)}\]?.*?$(.*?)(?=^## |\Z)", text, re.M | re.S)
body = m.group(1).strip() if m else "See CHANGELOG.md."
print(body + "\n\nVerify the download: compare the SHA-256 of PrinterHub.exe with PrinterHub.exe.sha256.")
