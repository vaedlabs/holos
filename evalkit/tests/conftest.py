import sys
from pathlib import Path

# evalkit from this folder, whatever the current directory (it isn't installed here)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
