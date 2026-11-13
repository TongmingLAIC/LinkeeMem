"""Write integrations/mcp.json for the machine running this script."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from datamind_mcp_gateway.launch import render


if __name__ == "__main__":
    for name, path in render().items():
        print(f"{name}: {path}")
