# FutureWeave Ω

FutureWeave Ω is a research-oriented recursive future-simulation terminal UI. It generates and evolves prompts, runs candidate scenario simulations, critiques them, explores counterfactual/adversarial/black-swan branches, and synthesizes the results. It is a scenario-analysis framework, not an oracle.
<img width="1918" height="1106" alt="Screenshot 2026-12-24 11 51 55 AM" src="https://github.com/user-attachments/assets/e5d7ac62-33f8-45c6-909b-bf1de28985ab" />
<img width="1918" height="1106" alt="Screenshot 2026-12-24 11 52 00 AM" src="https://github.com/user-attachments/assets/5b68051b-373a-4bde-b222-ec85fb9aa382" />
<img width="1918" height="1106" alt="Screenshot 2026-12-24 11 52 13 AM" src="https://github.com/user-attachments/assets/be5b3a5d-18f8-43d4-82c9-df5e90cb84db" />
<img width="1914" height="1059" alt="image" src="https://github.com/user-attachments/assets/330a0705-2cbd-4f90-a091-b0c2bacb5fba" />

## Requirements

- Python 3.11+ recommended
- An OpenAI API key
- macOS, Linux, or Windows (PowerShell instructions below)

## Install — macOS / Linux

```bash
unzip futureweave_omega.zip
cd futureweave_omega
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Set environment variables for the current terminal:

```bash
export OPENAI_API_KEY="YOUR_OPENAI_API_KEY"
export FUTUREWEAVE_MODEL="gpt-5.6-luna"
export FUTUREWEAVE_KEY="replace-this-with-a-long-random-passphrase"
```

Then run:

```bash
python futureweave_omega.py
```

## Install — Windows PowerShell

```powershell
Expand-Archive .\futureweave_omega.zip -DestinationPath .
cd .\futureweave_omega
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Set environment variables for the current PowerShell session:

```powershell
$env:OPENAI_API_KEY="YOUR_OPENAI_API_KEY"
$env:FUTUREWEAVE_MODEL="gpt-5.6-luna"
$env:FUTUREWEAVE_KEY="replace-this-with-a-long-random-passphrase"
```

Run:

```powershell
python .\futureweave_omega.py
```

## First run

1. Enter a future objective in the left panel.
2. Start conservatively: Loops `1`, Prompt Depth `1`, Candidates `1`, Mutations `0` or `1`.
3. Leave Counterfactuals, Red Team, and Black Swan enabled only if you want the extra model calls.
4. Press **RUN Ω** or `Ctrl+R`.
5. Watch **Future**, **Prompt Genome**, **Event Stream**, and **Telemetry** tabs.
6. `Ctrl+X` cancels a run; `Ctrl+Q` quits.

The defaults are intentionally more computationally intensive. Increasing loops, candidates, prompt depth, mutations, and analysis stages can create many API calls and increase latency and API cost.

## Example objective

```text
Analyze plausible AI-agent adoption trajectories over the next five years. Identify the major causal drivers, alternative branches, leading indicators, invalidating evidence, robust actions for a software company, and what would change the view.
```

## Configuration

The UI exposes the main runtime controls. Environment variables include:

- `OPENAI_API_KEY` — required.
- `FUTUREWEAVE_MODEL` — model name; defaults to `gpt-5.6-luna` in the supplied source.
- `FUTUREWEAVE_KEY` — passphrase used to derive the local encryption key.
- `FUTUREWEAVE_DATABASE` — optional SQLite database path.

If `FUTUREWEAVE_KEY` is omitted, the application creates and stores a local secret in its database. For deliberate/reproducible encrypted storage, set the variable yourself.

## Data storage

By default the app uses a SQLite database in your home directory named `.futureweave_omega.sqlite3`. The source enables WAL mode and supports AES-GCM protection for stored run content.

## Troubleshooting

### `OPENAI_API_KEY is not set`
Set the variable in the same terminal session from which you launch the app.

### Model error / unavailable model
Set `FUTUREWEAVE_MODEL` to a model your API account can access, then restart the program.

### PowerShell blocks venv activation
You can either adjust your PowerShell execution policy according to your organization's policy, or invoke the venv Python directly:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe .\futureweave_omega.py
```

### Terminal UI looks broken
Use a modern terminal with Unicode support and resize it to a reasonably large window.

## Security notes

- Never commit your API key or real `FUTUREWEAVE_KEY` to source control.
- `.env.example` is only a template; the program does not automatically load `.env` files.
- API usage can incur charges according to your OpenAI API account and selected model.

## Package contents

- `futureweave_omega.py` — application source
- `requirements.txt` — Python dependencies
- `.env.example` — environment-variable template
- `.gitignore` — common local exclusions
- `README.md` — this guide
