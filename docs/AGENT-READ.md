# Set up MAPIG on a new computer (for an agent)

MAPIG writes questionnaire items with several language models. It has a Python backend (FastAPI on port 8000) and a Next.js website (port 3000). It runs in two modes:

- **Local mode** is free. Every model runs on the computer through Ollama. The literature search goes online to OpenAlex, and the development server downloads the page fonts from Google.
- **Paid mode** uses Claude (through Anthropic or OpenRouter) and OpenAI. Each run costs money.

Read [README.md](../README.md), sections "Getting started" and "Local mode", for detail. This file is the short path.

## Rules for you

1. Never print, log, copy or commit an API key. MAPIG reads keys from `.env` in the repo root, which git ignores. A key set in the system environment wins over `.env`.
2. Do not open `.env` to read it. Use the **API & models** window, or ask the owner.
3. Never start a paid run without the owner's approval. State the expected cost first. A paid run with 2 items in total cost about 0.36 USD on `claude-sonnet-4-6` (December 2026, earlier revision). The item number in the form is per facet, so a construct with 4 facets makes 4 times as many items and costs more.
4. Do not commit or push unless the owner asks.

## What the computer needs

| Need | Version | Check with |
|---|---|---|
| Python | 3.11 or 3.12 (`pyproject.toml`). 3.14 also worked on the development computer. | `python --version` |
| Node.js and npm | 20.9 or later | `node --version` |
| git | any recent | `git --version` |
| Ollama (local mode only) | recent | `ollama --version` |
| GPU (local mode only) | An earlier revision was tested on an 8 GB laptop GPU with 96 GB RAM | |

## Get the code

Clone the `Psynalytics` branch.

```
git clone -b Psynalytics https://github.com/llewellynvz/mapig-multi-agent-psychometric-item-generator.git
cd mapig-multi-agent-psychometric-item-generator
```

If the owner gave you a copy of the folder instead, use that.

## Steps

Run these from the repo root (the folder with `run_dev.py`). On macOS and Linux, use `python3` where a step says `python` if `python` is not found.

1. Create a virtual environment named `venv` in the repo root:
   ```bash
   python -m venv venv
   ```
2. Install the backend packages into it:
   ```bash
   venv/Scripts/python -m pip install -r requirements.txt     # Windows
   venv/bin/python -m pip install -r requirements.txt         # macOS or Linux
   ```
3. Install the website packages:
   ```bash
   npm install
   ```
4. For local mode, start Ollama (open the Ollama app on Windows or macOS, or run `ollama serve` on Linux), then get the models:
   ```bash
   ollama pull gemma4:e2b
   ollama pull embeddinggemma
   ollama create gemma4-e2b-mapig -f scripts/Modelfile
   ```
   The Modelfile sets a context window of 32,768 tokens. Without it, Ollama cuts long prompts short without an error.
5. Start MAPIG:
   ```bash
   python run_dev.py
   ```
   If that Python lacks MAPIG's packages, `run_dev.py` finds `venv` or `.venv` in the repo (or `venv` one level up) and restarts with it. If it finds none, it stops with a message.
6. Check that both servers answer. Wait until `http://localhost:3000` returns 200 and `http://127.0.0.1:8000/docs` opens. The first page load is slower while Next.js compiles.
7. The owner opens `http://localhost:3000` and clicks **API & models** in the top bar. There they choose local or paid mode and, for paid mode, enter keys. Paid mode needs an OpenAI key plus an Anthropic or OpenRouter key.
8. After saving, restart MAPIG: stop `run_dev.py` (Ctrl+C) and start it again. A change of mode needs a restart.

## Check the install

Run these from the repo root with the venv's Python:

```bash
venv/Scripts/python -m pip install pytest==9.0.2              # test tool, not in requirements.txt
venv/Scripts/python -m pytest -q -p no:cacheprovider tests    # backend tests, no cost
npm run type-check                                            # website type check
npx vitest run                                                # website tests
```

On macOS and Linux, write `venv/bin/python` instead of `venv/Scripts/python`. The website tests need Node.js 20.19 or later in version 20, 22.13 or later in version 22, or version 24 and above. All must pass before you report the install as working. Report the counts you saw.

## What a run looks like

- Local mode: one run of an earlier revision took about 7 minutes with `gemma4-e2b-mapig`, and about 35 minutes with a 12B model. The results panel shows no cost, because nothing is charged.
- Paid mode: a run takes a few minutes. The results panel shows an **API Cost Breakdown**. Its total covers the writing, review and check calls, not the analytics calls.
- The browser saves the last result and the inputs on this computer and shows them again after a reload. Starting another run or choosing **Edit Setup** deletes the saved result, so use **Download** above the items table (CSV, JSON or Markdown) first. Only JSON keeps the cost figures. On a shared computer, clear the site data of the browser at the end.

## Problems seen before

| Symptom | Cause | Fix |
|---|---|---|
| `ModuleNotFoundError: No module named 'langgraph'` at start | `run_dev.py` ran with a Python that lacks MAPIG's packages, and no venv was found | Do steps 1 and 2, then start again |
| Port 3000 or 8000 already in use | An earlier MAPIG is still running | Stop that process, then start again |
| Local mode refuses to run | Ollama is closed or a model is missing | The **API & models** window names what is missing. Start Ollama or pull the model |
| Window changes do not take effect | MAPIG was not restarted | Restart `run_dev.py` |
| The log says `DERIVATIVE_GUARD checks nothing` | `PUBLISHED_LIBRARY_KEY` is missing, so new items are not compared with published ones | Ask the owner for the key. MAPIG runs without it |
| `APP_MODE=azure` in `.env` | The window does not edit Azure setups | Edit `.env` by hand, with the owner |

## Stop MAPIG

Press Ctrl+C in the terminal that runs `run_dev.py`. It stops both servers. If you started it as a background process, stopping that process may leave the servers running, because `run_dev.py` can restart itself with the venv's Python. Check that nothing listens on ports 3000 and 8000, and stop the processes that still do.
