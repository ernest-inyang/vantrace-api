"""Write the OpenAPI spec to openapi.json: python scripts/export_openapi.py"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.main import app  # noqa: E402

with open("openapi.json", "w") as f:
    json.dump(app.openapi(), f, indent=2)
    f.write("\n")
print("wrote openapi.json")