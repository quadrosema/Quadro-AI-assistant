# Running Quadro on Windows

Use PowerShell from the repository root. The [desktop preview](../README.md#try-the-interface) is the quickest way to explore the interface. It works without an account. The live assistant has additional dependencies and requires Google Cloud credentials even with speech disabled.

## 1. Prepare Python and Chromium

The reference environment used 64-bit Windows, CPython 3.11.9 and NVIDIA CUDA 12.8 builds of PyTorch. If you already created `venv311` for the preview, skip the first command.

```powershell
py -3.11 -m venv venv311
$python = '.\venv311\Scripts\python.exe'
& $python -m pip install --index-url https://download.pytorch.org/whl/cu128 --no-deps 'torch==2.11.0+cu128' 'torchaudio==2.11.0+cu128' 'torchvision==0.26.0+cu128'
& $python -m pip install -r requirements-windows-snapshot.txt
& $python -m pip check
& $python -m playwright install chromium
```

Check each result before continuing. The [version snapshot](../requirements-windows-snapshot.txt) records the tested packages, including a spaCy model from GitHub. It does not include system drivers, downloaded browser binaries or speech model weights. On different hardware, use compatible PyTorch packages and review the [direct dependencies](../requirements-windows.txt) instead of applying the CUDA pins unchanged. Other configurations and a fresh download of every wheel remain unverified.

## 2. Configure live reasoning

The [model configuration](../config/settings.py) uses Gemini 2.5 Flash through Vertex AI. You need a Google Cloud project with access to that model, the Vertex AI API enabled and credentials authorized to call it. Check service availability and billing before running. The boot check verifies the project setting and credential file path only. **Model requests may cost money.**

Store the credential file outside the repository. Copy the template once and edit the local values.

```powershell
if (-not (Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath .env.example -Destination .env }
notepad.exe .env
```

Set `GOOGLE_CLOUD_PROJECT` to the project ID. Set `GOOGLE_APPLICATION_CREDENTIALS` to an absolute path using forward slashes. Keep credential contents out of the file. The optional `OBSIDIAN_VAULT_ROOT` points at a directory containing a `Jarvis` subfolder. To start with an empty default vault, run the following command.

```powershell
New-Item -ItemType Directory -Force -Path .\Jarvis_vault\Jarvis | Out-Null
```

Keep the vault empty during initial testing. Add only notes you intend the assistant to retrieve. The account helpers use separate logins. Never supply the Vertex credential file as a Gmail OAuth client.

## 3. Launch

```powershell
.\venv311\Scripts\python.exe gui_live.py --text-only
```

Try a read-only request such as “Find the newest PDF in Downloads.” Remove `--text-only` to enable optional voice startup. Whisper and Kokoro may download model files on first use. Use the same project-local environment name for the optional Windows startup launcher.

## 4. Add integrations individually

| Capability | Setup |
| --- | --- |
| Gmail | Enable the Gmail API, create a Desktop OAuth client and authorize your account as needed. Run `.\venv311\Scripts\python.exe tools\link_gmail.py --read-only` and follow the prompts. Use `--check` to inspect the link. Choose `--send-replies` only if you want reviewed sending. |
| WhatsApp | Install Node.js 22.12 or newer. Run `.\services\whatsapp\install.ps1` and then `.\venv311\Scripts\python.exe tools\whatsapp_connection.py` for initial pairing. The companion uses WhatsApp Web via a third-party library. Protect its saved session. |
| Search | Start Docker Desktop and follow the [SearXNG guide](../services/searxng/README.md). The local search endpoint forwards queries to external search engines. |
| Spotify | Configure the app redirect URI as `http://127.0.0.1:8767/callback`. Run `.\venv311\Scripts\python.exe tools\link_spotify.py` for account features. Local Windows media controls can also use an active media session. |

Use test accounts and non-sensitive inputs first. Review the destination, content and attachments before approving a send. If submission status is uncertain, check the destination service before retrying.

## Verification

Use a fresh, unlinked copy. The tests exercise real Windows facilities including local IPC, subprocesses, temporary junctions and headless Chromium. The old integration demo in `tests/test_phase1_integration.py` can access live services if launched directly. Run the test suite through pytest.

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
$env:PYTHON_DOTENV_DISABLED = '1'
$env:GOOGLE_CLOUD_PROJECT = 'test-project-local'
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'
.\venv311\Scripts\python.exe -B -m pytest tests -q -rs --disable-warnings -p no:cacheprovider
npm.cmd --prefix services/whatsapp test
```

The Node tests require the WhatsApp dependencies installed above. Close the test shell before starting the live GUI so the offscreen setting and dummy project ID do not carry over. A successful test suite checks local behavior and simulated services. Verify your own account configuration separately.
