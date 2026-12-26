import zipfile, yaml
from pathlib import Path
zp = Path(r"C:\Users\test\OneDrive\Desktop\dh\trp2-week3-operator-agent\dist\trp2-week3-interim.zip")
with zipfile.ZipFile(zp) as zf:
    for n in zf.namelist():
        if n.endswith(".yaml"):
            yaml.safe_load(zf.read(n))
    print("parsed", len([n for n in zf.namelist() if n.endswith('.yaml')]), "yaml members from", zp.name)
