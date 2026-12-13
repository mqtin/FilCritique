"""Run the site locally: ``python -m filcritique`` (curation pages on), then open http://127.0.0.1:8000."""
import os

import uvicorn

os.environ.setdefault("FILCRITIQUE_ADMIN", "1")
uvicorn.run("filcritique.web:app", host="127.0.0.1", port=int(os.environ.get("PORT", "8000")), reload=True)
