"""Write file_version_info.txt for PyInstaller from the VERSION file.

Windows shows these details under PrinterHub.exe > Properties > Details.
"""
from pathlib import Path

root = Path(__file__).resolve().parent.parent
version = (root / "VERSION").read_text(encoding="utf-8").strip()
parts = [int(p) for p in version.split("-")[0].split(".")]
parts = (parts + [0, 0, 0, 0])[:4]
nums = ", ".join(map(str, parts))
(root / "file_version_info.txt").write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers=({nums}), prodvers=({nums}), mask=0x3f, flags=0x0, OS=0x40004,
                    fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'Printer Hub'),
      StringStruct('FileDescription', 'Printer Hub - local dashboard for 3D printers'),
      StringStruct('FileVersion', '{version}'),
      StringStruct('InternalName', 'PrinterHub'),
      StringStruct('OriginalFilename', 'PrinterHub.exe'),
      StringStruct('ProductName', 'Printer Hub'),
      StringStruct('ProductVersion', '{version}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
""", encoding="utf-8")
print(f"file_version_info.txt written for {version}")
