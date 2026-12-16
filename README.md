![Quadro project cover](https://raw.githubusercontent.com/quadrosema/quadrosema/main/assets/quadro-cover.png)

# Quadro

**A personal Windows assistant that coordinates files, research and messaging from one conversation.**

I started Quadro in October 2025 to build an assistant I could use on my own PC. The question behind the project is simple. Can I ask for an outcome in my own words, keep working, and come back to a result I can check?

This repository now contains the **LangGraph desktop build**. The application still calls itself **Jarvis** in the interface, prompts and some filenames. The [earlier event-driven prototype](https://github.com/quadrosema/Quadro-AI-assistant/tree/7a7baf2fa8f2f7f52783dcb57de3b611e041c306) remains available in Git history.

[Try the interface](#try-the-interface) · [Run the assistant](docs/SETUP.md) · [Explore the architecture](#how-a-request-runs) · [Run the tests](docs/SETUP.md#verification)

![Quadro desktop interface with sample conversations and the animated Jarvis character](https://raw.githubusercontent.com/quadrosema/quadrosema/main/assets/quadro-interface.jpg)

*The screenshot shows the desktop shell with sample conversations.*

## A task that spans three tools

> Find the newest PDF in Downloads, summarize it, and draft an email to me with the subject “Workshop notes”. Also show my latest three Gmail messages.

The file search and inbox search can run at the same time. Once the file is selected, the PDF reader extracts its text. The draft step uses the checked summary and the address of the linked Gmail account. You can review the local draft before authorizing a send.

If the PDF cannot be read, the inbox results can still appear. The dependent draft stays incomplete. This is one of the supported combinations. Unfamiliar phrasing and more complex plans can still require clarification.

## Try the interface

On Windows with Python 3.11, run these commands in PowerShell. The preview uses sample conversations and needs no account, microphone or model.

```powershell
git clone https://github.com/quadrosema/Quadro-AI-assistant.git
Set-Location Quadro-AI-assistant
py -3.11 -m venv venv311
.\venv311\Scripts\python.exe -m pip install PySide6==6.11.1 PyYAML==6.0.3
.\venv311\Scripts\python.exe gui_shell_preview.py
```

**For live use**, follow the [Windows setup guide](docs/SETUP.md). The current build uses Gemini 2.5 Flash through Google Cloud Vertex AI. Model calls can incur charges. Text-only mode turns off speech and still uses cloud reasoning.

## What works today

| Area | Current behavior |
| --- | --- |
| Desktop | PySide6 chat, persistent local conversations, animated status, system tray and optional Windows startup |
| Files and Windows | Bounded file searches, text excerpts, PDF summaries, window inspection, selected background edits and media controls |
| Gmail | Search and read mail, inspect attachments, prepare local drafts, review recipients and confirm sends |
| WhatsApp | Connect a dedicated WhatsApp Web session, look up chats, read recent messages and review outgoing drafts |
| Research | Search via SearXNG, read source pages and return references alongside supported findings |
| Memory | Recent conversation context, session-scoped retrieval and a local Markdown vault |
| Voice | Optional local Whisper transcription and Kokoro speech synthesis |

## How a request runs

```mermaid
flowchart TD
    A[Desktop, voice or terminal] --> B[AgentService]
    B --> C[Context and memory]
    C --> D[LangGraph supervisor]
    D --> E[Independent reads and dependent tasks]
    D --> F[Research, OS, memory and skills]
    E --> G[Checked results]
    F --> G
    G -->|More work| D
    D -->|Answer or draft preview| A
```

The [supervisor](core/nodes/supervisor_node.py) selects work. The [task plan](core/task_plan.py) describes dependencies and the [scheduler](core/parallel_tasks.py) runs supported independent reads together. [Service workflows](core/service_workflows.py) carry selected information between services. The [desktop policy](core/control_policy.py) restricts foreground actions while background mode is on.

### Privacy and control

- Background mode starts enabled on a fresh installation. Review the controls before using the assistant on your everyday desktop.
- A draft can be reviewed, changed or cancelled. Sending requires a separate confirmation. A successful submission does not establish delivery or read status.
- Local storage and speech can coexist with cloud processing. Relevant conversation text, file excerpts, retrieved notes or tool results may enter a model request. Search and linked accounts also communicate with their providers.
- The repository excludes credentials, saved chats, personal vault contents, account sessions and model weights. Start with test data and keep private files outside version control.

## Explore the code

| Start here | Responsibility |
| --- | --- |
| [gui_live.py](gui_live.py) and [main.py](main.py) | Desktop and runtime startup |
| [core/agent_service.py](core/agent_service.py) and [core/graph.py](core/graph.py) | Turn processing, lifecycle and routing |
| [interfaces](interfaces/) and [assets](assets/) | Chat, voice, character animation and visual theme |
| [tools](tools/) and [services](services/) | Windows tools, account helpers, WhatsApp bridge and search configuration |
| [tests](tests/) | Regression tests for task routing, evidence, recovery and user controls |

## Where the project is going

The next milestone is measuring response time, task accuracy and GPU use under real workloads. Those measurements will guide local model selection, with Gemini retained as an option. Longer-term goals include more flexible multi-step planning, project memory and fewer interruptions during games.

Built by [Amer Alomari](https://github.com/quadrosema) · [LinkedIn](https://www.linkedin.com/in/amer-alomari-/)
