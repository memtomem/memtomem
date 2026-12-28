"""Keep only the named notes in a copied memtomem database. Runs inside the arm's venv.

usage: memtomem_prune.py <keep.json>   (a JSON list of note file names; HOME holds the config)
"""

import asyncio
import json
import sys
from pathlib import Path

from memtomem.config import Mem2MemConfig, load_config_overrides
from memtomem.runtime.components import close_components, create_components


async def main() -> None:
    keep = set(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")))
    config = Mem2MemConfig()
    load_config_overrides(config)
    components = await create_components(config)
    try:
        sources = await components.storage.get_all_source_files()
        for source in sources:
            if source.name not in keep:
                await components.storage.delete_by_source(source, as_stored=True)
        left = {p.name for p in await components.storage.get_all_source_files()}
    finally:
        await close_components(components)
    if extra := left - keep:
        raise SystemExit(f"{len(extra)} notes outside the task's cutoff are still stored")
    print("KEPT " + json.dumps(sorted(left)))


asyncio.run(main())
