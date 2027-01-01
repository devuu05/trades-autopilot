"""Start the app: python run.py"""

import logging
import sys

import uvicorn

from app.config import load_settings
from app.web import create_app

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = load_settings()
    problems = settings.problems()
    if problems:
        sys.exit("Can't start:\n- " + "\n- ".join(problems))
    # One process only: the worker that sends texts runs inside it.
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, access_log=False)
