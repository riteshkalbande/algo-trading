import sys
from pathlib import Path

# Lets `python -m unittest discover -s tests -t .` run from engine/ with nothing installed.
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
