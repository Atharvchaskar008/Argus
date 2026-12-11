<div align="center">

<img src="frontend/public/argus-mark.svg" alt="Argus logo" width="88" />

# Argus

**The all-seeing AI analyst for GitHub repositories.**

Paste a repository URL. Argus clones it, maps its dependencies, draws its architecture, looks for vulnerabilities and known CVEs, measures the blast radius of a change and answers questions about the code. Every step streams live to your browser.

[![CI](https://github.com/Atharvchaskar008/Argus/actions/workflows/ci.yml/badge.svg)](https://github.com/Atharvchaskar008/Argus/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-black.svg)](LICENSE)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](CONTRIBUTING.md)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![React 19](https://img.shields.io/badge/react-19-61DAFB?logo=react&logoColor=black)

[Quick start](#quick-start) · [Deploy](#deploy) · [Contribute](CONTRIBUTING.md) · [Good first issues](https://github.com/Atharvchaskar008/Argus/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22) · [Report a bug](https://github.com/Atharvchaskar008/Argus/issues/new/choose)

</div>

---

## Why Argus?

Opening an unfamiliar codebase is slow. You have to find out how it's structured, which modules everything depends on, what breaks if you touch a file and whether it ships with known vulnerabilities. Argus answers those questions in a couple of minutes by combining **deterministic analysis** (import parsing, graph algorithms, rule-based scanning, the OSV vulnerability database) with **LLM reasoning** where it adds value. It still works with no API keys at all.

Point it at a GitHub URL, or upload a folder from your machine when the code is not on GitHub at all.

## Features

| | What you get |
|---|---|
| 🕸️ **Dependency graph** | Six languages: Python via `ast`, and JavaScript, TypeScript, Go, Java, Rust and Ruby via import extraction. Specifiers are resolved to real files (relative paths, extension and `index` candidates, dotted modules, package paths), so edges are actual imports rather than name guesses. Third-party packages, stdlib usage and import cycles are reported separately. |
| 🏛️ **Architecture diagrams** | C4-style *System Context*, *Container* and *Component* views plus request-flow diagrams, rendered with Mermaid. These are LLM-drawn from the file tree, dependency graph and config files &mdash; useful orientation, not a verified model &mdash; and fall back to a diagram derived from the parsed tree when no API key is set. |
| 🛡️ **Security scanning** | 10 heuristic source rules (hard-coded secrets, `eval`/`exec`, `shell=True`, SQL injection, unsafe `pickle`, `innerHTML` XSS, open redirects, debug mode…). |
| 🔎 **Dependency CVEs** | [OSV.dev](https://osv.dev) correlation across `package-lock.json`, `package.json`, `requirements.txt`, `pyproject.toml`, `go.mod` and `Cargo.lock`, batched in one request. Severity is a real CVSS v3.x base score and each finding names the version that fixes it. If OSV cannot be reached the scan says so rather than reporting a clean result. |
| 💥 **Blast-radius analysis** | Which files transitively import the one you are about to change, how deep that chain runs, and which files carry the most dependents. |
| 📊 **Quality and maintainability** | Graded code-quality and maintainability reports with prioritised recommendations. |
| 💬 **Ask the repository** | Chat about architecture, risks and "what should I fix first?", grounded in the analysis results (up to 20,000 characters of context). |
| 🩹 **AI fix suggestions** | Remediation patches for findings, gated behind a human approval step (API). |
| 📡 **Live progress** | Each stage reports to the browser over Server-Sent Events while it runs. |
| 📁 **Upload a folder** | Drag in a project folder or a `.zip` and analyse it without GitHub. Dependencies, build output and binaries are filtered client-side; the server bounds total size, file count and compression ratio, and deletes the workspace when the run ends. |
| 🔐 **Private repositories** | Sign in with GitHub (OAuth) to pick and analyse your private repos. Token-authenticated clones are never cached or shared between sessions. |
| 🔌 **REST API** | Everything in the UI, plus repository comparison (`/compare`) and JSON report export (`/export`). See [docs/API_REFERENCE.md](docs/API_REFERENCE.md). |

## How it works

```mermaid
flowchart LR
    User(["Developer"]) -->|repo URL| UI["React UI<br/>(Vite)"]
    UI -->|"POST /analyze"| API["Flask API"]
    API -->|"SSE /stream"| UI
    API --> WF["LangGraph workflow"]
    UI -->|"POST /analyze/upload"| API
    WF --> Source["Shallow git clone<br/>or uploaded folder"]
    WF --> Agents

    subgraph Agents["Sequential pipeline"]
        direction LR
        Dep["DependencyAgent"] --> Sec["SecurityAgent"] --> Imp["ImpactAgent"]
        Imp --> Exp["ExplanationAgent"] --> Arch["ArchitectureAgent"] --> Fix["FixAgent"]
    end

    Sec -->|CVE lookups| OSV[("OSV.dev")]
    Arch & Fix & Exp -->|optional| LLM[("OpenRouter LLMs")]
    API -->|OAuth| GH[("GitHub API")]
```

| Agent | Responsibility | Main code |
|---|---|---|
| `DependencyAgent` | Walk the tree, parse imports, build the dependency graph | `backend/analyzers/parser.py`, `backend/core/graph_builder.py` |
| `SecurityAgent` | Heuristic rules + OSV CVE correlation | `backend/analyzers/security_scanner.py`, `backend/analyzers/dependencies.py` |
| `ImpactAgent` | Blast radius and node centrality | `backend/core/graph_builder.py` |
| `ArchitectureAgent` | C4-style and flow diagrams | `backend/analyzers/architecture.py` |
| `FixAgent` | Patch suggestions awaiting approval | `backend/llm/fixer.py` |
| `ExplanationAgent` | Repository Q&A | `backend/orchestrator.py`, `backend/llm/client.py` |
| `MonitorAgent` | Session state, logs, health | `backend/core/snapshot.py` |

The stages run as nodes in a LangGraph state graph (`backend/agents/workflow.py`), in the fixed order above, with a checkpoint after `FixAgent` so a human can approve or reject patches before the run finalises. They are pipeline stages rather than independent agents negotiating with each other, and only `ExplanationAgent` and `ArchitectureAgent` call an LLM &mdash; everything else is deterministic. The built React UI is served by the same Flask app, so a deployment is a single service.

Analyses run on a bounded worker pool; the API answers `503` rather than queueing without limit. Cloned repositories and uploaded folders are pruned on a timer, and private clones are deleted as soon as their run ends.

## Tech stack

| Layer | Technology | Used for |
|---|---|---|
| **Backend** | Python 3.10+, Flask 3, flask-cors | REST API, Server-Sent Events, static UI hosting |
| **Agents** | LangGraph, langchain-core | Stateful multi-agent analysis workflow |
| **Analysis** | Python `ast`, NetworkX, `git` | Parsing, dependency graph and centrality, shallow clones |
| **Security data** | OSV.dev API | Known-vulnerability lookups for dependencies |
| **LLM** | OpenAI Python SDK → OpenRouter | One key for 200+ models (Gemini, Claude, GPT, Llama, DeepSeek, Mistral, Qwen…) |
| **Auth** | GitHub OAuth Apps | Sign-in and private-repository access |
| **Frontend** | React 19, Vite 8 | Single-page app |
| **UI libraries** | Mermaid 11, framer-motion, lucide-react, react-markdown | Diagrams, motion, icons, Markdown answers |
| **Testing and quality** | pytest, ESLint 10 | Backend tests, frontend linting |
| **Delivery** | Docker (multi-stage), gunicorn, GitHub Actions, Render | Container image, production server, CI, hosting |

## Quick start

### Option A: Docker (one command)

```bash
git clone https://github.com/Atharvchaskar008/Argus.git
cd Argus
cp .env.example .env          # optional: add OPENROUTER_API_KEY for LLM features
docker build -t argus .
docker run --rm -p 8000:8000 --env-file .env -e FRONTEND_URL=http://localhost:8000 argus
```

Open <http://localhost:8000> and paste a repository URL, for example `https://github.com/pallets/itsdangerous`.

### Option B: Local development

Requires Python 3.10+, Node.js 20.19+ (22 LTS recommended) and Git.

```bash
# Backend: http://localhost:8000
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env
python -m backend.server

# Frontend (second terminal): http://localhost:5173
cd frontend
npm ci
npm run dev
```

On Windows, `./start.ps1` creates `.env`, installs dependencies and starts the backend.

> **No API keys?** Argus switches to heuristics-only mode automatically. Cloning, parsing, the dependency graph, blast radius, security rules and CVE lookups all work. Add an `OPENROUTER_API_KEY` to unlock AI architecture narratives, Q&A and fix suggestions.

### Run the tests

```bash
python -m pytest tests/ -q
cd frontend && npm run build && npx eslint .
```

## Configuration

All settings are environment variables; see [.env.example](.env.example).

| Variable | Default | Purpose |
|---|---|---|
| `OPENROUTER_API_KEY` | (empty) | Enables LLM features. Without it Argus runs heuristics-only. |
| `OPENROUTER_DEFAULT_MODEL` | `google/gemini-2.5-flash` | Default model for every agent |
| `GITHUB_TOKEN` | (empty) | Personal access token; raises GitHub API rate limits |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` | (empty) | GitHub OAuth App for sign-in and private repos. Callback: `<server>/auth/github/callback` |
| `FRONTEND_URL` | `http://localhost:5173` | Where OAuth redirects back to. On Render it defaults to the service URL. |
| `SECRET_KEY` | random per run | Signs session cookies. Set a fixed value in production. |
| `PORT` | `8000` | HTTP port |
| `MAX_REPO_FILES` | `8000` | Largest repository (in source files) Argus will analyse |
| `CLONE_TIMEOUT_SEC` | `120` | Timeout for the shallow clone |
| `SESSION_MAX_AGE_HOURS` | `24` | How long analysis sessions are kept on disk |

Built-in limits: the architecture prompt is capped at 16,000 input tokens and Q&A context at 20,000 characters. LLM responses are capped at 8,192 tokens. To analyse very large repositories, raise `MAX_REPO_FILES` (for example to `25000`) and `CLONE_TIMEOUT_SEC` (for example to `300`).

## Deploy

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/Atharvchaskar008/Argus)

The button reads [render.yaml](render.yaml) and creates a free Docker web service with a `/health` check and a generated `SECRET_KEY`. It prompts you for the optional secrets (`OPENROUTER_API_KEY`, `GITHUB_TOKEN`, OAuth credentials).

The same [Dockerfile](Dockerfile) runs on any container host (Fly.io, Railway, Koyeb, Hugging Face Spaces, a VPS). Run a **single worker**: analysis sessions live in-process, and the image's gunicorn command already does this.

## Project structure

```text
backend/    Flask API, LangGraph agents, analyzers, GitHub/OSV clients, LLM client
frontend/   React + Vite single-page app
tests/      pytest suite and a local health checker
docs/       API reference, agent interaction flow, LLM setup
```

[CONTRIBUTING.md](CONTRIBUTING.md#project-structure) has a file-by-file map and explains where each kind of change goes.

## Contributing

Contributions are welcome, whatever your experience level.

1. Browse the [open issues](https://github.com/Atharvchaskar008/Argus/issues). Each carries a difficulty label: `difficulty: beginner`, `difficulty: intermediate` or `difficulty: advanced`.
2. Comment to claim one and wait to be assigned.
3. Fork, branch, code and open a PR that says `Closes #<issue>`.

Read the [Contributing guide](CONTRIBUTING.md) for setup, conventions and recipes, and follow our [Code of Conduct](CODE_OF_CONDUCT.md). Found a vulnerability? See [SECURITY.md](SECURITY.md).

## Roadmap

- UI for repository comparison, report export and fix approvals. The APIs already exist.
- Import parsing for JavaScript/TypeScript, then more languages
- CVE scanning for lock files and `pyproject.toml`
- GitLab and Bitbucket support
- Persistent session storage, and SARIF export for GitHub code scanning
- Direct LLM providers and local models via Ollama

## Maintainers

- **Atharv Chaskar** ([@Atharvchaskar008](https://github.com/Atharvchaskar008))
- **Prathamesh Patil** ([@prathamesh-lang](https://github.com/prathamesh-lang))

Argus started life as *RepoSense*, built for the JacHacks global hackathon.

## License

[MIT](LICENSE) © 2026 Atharv Chaskar and Prathamesh Patil
