"""Download GGUF files for catalog models: uv run python scripts/fetch_models.py qwen3-1.7b gemma3-4b
Stores under $INFER_ROUTER_MODELS (default ~/.local/share/infer-router/models)."""
import json, os, sys, urllib.request
from pathlib import Path

ROOT = Path(os.environ.get("INFER_ROUTER_MODELS", Path.home() / ".local/share/infer-router/models"))
catalog = json.loads((Path(__file__).parent.parent / "config/models.json").read_text())
names = sys.argv[1:] or [k for k in catalog if not k.startswith("_")]
for name in names:
    spec = catalog[name]
    for f in [spec["file"]] + ([spec["mmproj"]] if "mmproj" in spec else []):
        dst = ROOT / spec["repo"].replace("/", "__") / f
        if dst.exists():
            print("have", dst); continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://huggingface.co/{spec['repo']}/resolve/main/{f}"
        print("get ", url, flush=True)
        tmp = dst.with_suffix(".part")
        urllib.request.urlretrieve(url, tmp)
        tmp.rename(dst)
        print("done", dst, f"{dst.stat().st_size/2**30:.2f} GiB", flush=True)
