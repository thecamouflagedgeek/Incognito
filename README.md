<p align="center">
  <img src="web/public/branding/wordmark.png" alt="Incognito logo" width="280" />
</p>

<h1 align="center">Incognito</h1>

<p align="center"><strong>A safer way to speak up. A more accountable way to investigate.</strong></p>

<p align="center">
  <a href="https://youtu.be/NOWO3XA4h_c"><img src="https://img.shields.io/badge/Watch_the_demo-YouTube-FF0000?logo=youtube&logoColor=white" alt="Watch the demo on YouTube" /></a>
  <img src="https://img.shields.io/badge/Mobile-Flutter-02569B?logo=flutter&logoColor=white" alt="Flutter" />
  <img src="https://img.shields.io/badge/Dashboard-React-087EA4?logo=react&logoColor=white" alt="React" />
  <img src="https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/Identity-Semaphore-6A1B9A" alt="Semaphore" />
  <img src="https://img.shields.io/badge/Chain-Polygon-8247E5?logo=polygon&logoColor=white" alt="Polygon" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Proprietary-red" alt="Proprietary license" /></a>
</p>

<p align="center">
  <a href="#demo">Demo</a> ·
  <a href="#features">Features</a> ·
  <a href="#screenshots">Screenshots</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#run-locally">Run locally</a> ·
  <a href="#team">Team</a>
</p>

## Overview

Employees may stay silent about workplace misconduct because they fear identification or doubt the fairness of an investigation. Incognito connects a private employee app with a staff dashboard for reviewing reports, communicating with reporters, and recording case activity.

The project combines a Flutter mobile app, a React dashboard, and a FastAPI backend. It includes an offline development mode for exploring the complete workflow with fictional data.

## Demo

<p align="center">
  <a href="https://youtu.be/NOWO3XA4h_c">
    <img src="docs/images/staff-overview.png" alt="Watch the Incognito demo featuring the staff dashboard" width="850" />
  </a>
  <br />
  <a href="https://youtu.be/NOWO3XA4h_c"><strong>Watch the Incognito demo on YouTube ↗</strong></a>
</p>

## Features

### Employee app

- **Tell Your Story** provides a temporary space to write and explore example categories before confirming a report.
- **Anonymous reporting** supports structured reports and optional image or document evidence.
- **Investigation inbox** lets reporters exchange messages with authorized staff using the case reference.
- **Witness invitations** let witnesses enter a private code and choose whether to participate.
- **Committee challenges** let reporters raise a potential conflict of interest.
- **Silent Audit** shows the case activity timeline and receipt details.
- **Reflect & Reform** displays the outcome and reform actions and lets reporters rate the process.
- **Biometric unlock** provides an optional lock for local app access.

### Staff dashboard

- **Priority queue** organizes accessible cases by triage severity and next actions.
- **Role based access** is enforced by the backend.
- **Committee management** supports assignments and independent review of challenges. An upheld challenge removes the affected member's access to the case.
- **Witness quorum** tracks voluntary invitations and responses.
- **Investigation inbox** provides a case channel for staff replies.
- **Pattern intelligence** surfaces possible correlations for review.
- **Resolution and export** records outcomes and reform actions and supports a legal evidence PDF.

## Screenshots

### Staff dashboard

![Staff overview with next actions and the priority queue](docs/images/staff-overview.png)

<details>
  <summary>Staff sign-in and committee management</summary>
  <br />
  <p><strong>Staff sign-in</strong></p>
  <img src="docs/images/staff-sign-in.png" alt="Staff sign-in screen" width="800" />
  <p><strong>Committee management</strong></p>
  <img src="docs/images/committee-management.png" alt="Committee assignment and challenge review" width="100%" />
</details>

### Employee app

<table>
  <tr>
    <td align="center" width="25%"><img src="docs/images/app-welcome.png" alt="Employee welcome screen" width="210" /><br /><strong>Welcome</strong></td>
    <td align="center" width="25%"><img src="docs/images/app-home.png" alt="Employee home with reporting actions" width="210" /><br /><strong>Home</strong></td>
    <td align="center" width="25%"><img src="docs/images/app-inbox.png" alt="Investigation inbox and witness code entry" width="210" /><br /><strong>Inbox</strong></td>
    <td align="center" width="25%"><img src="docs/images/app-privacy.png" alt="Privacy settings and biometric controls" width="210" /><br /><strong>Privacy</strong></td>
  </tr>
</table>

## Architecture

```mermaid
flowchart LR
  M[Flutter employee app] -->|Reports and messages| A[FastAPI backend]
  W[React staff dashboard] -->|Staff API| A
  A --> R[Workflow and access control]
  A --> Z[Membership verification]
  R --> V[Evidence vault and audit chain]
  Z -. Live configuration .-> P[Polygon Amoy]
  V -. Live anchoring .-> P
```

| Layer | Technology | Responsibility |
| --- | --- | --- |
| Mobile | Flutter, Dart, Riverpod | Reporting, case access, messages and witness responses |
| Web | React, TypeScript, Vite | Staff workspace and case management |
| API | Python, FastAPI | Authorization, workflow, messaging and audit records |
| Identity | Semaphore | Membership proofs and replay protection in live mode |
| Audit | Solidity, Polygon Amoy | On chain anchoring when configured for live operation |
| Storage | AES-256-GCM, optional Supabase | Encryption at rest and configured persistence |

The offline setup uses a simulated prover and chain. It does not establish cryptographic anonymity or submit transactions to Polygon. Messages are not end to end encrypted. Severity and pattern results are review cues and require human assessment.

## Run locally

### Prerequisites

- Python 3.12 or newer
- Node.js 20 or newer
- Flutter with Dart 3.12 or newer
- Android Studio and an Android emulator for the mobile walkthrough

Run these commands from the repository root unless indicated otherwise. Keep the three services running in separate terminals.

### 1. Backend

Create the Python environment and install dependencies once.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements.txt
```

Start the local demo backend.

```bash
cd backend
APP_ENV=development CHAIN_MODE=offline DEMO_STAFF_AUTH_ENABLED=true \
DEMO_STAFF_EMAIL=admin@example.com DEMO_STAFF_PASSWORD='LocalDemoPassword123!' \
../.venv/bin/uvicorn app.main:app --no-access-log --host 127.0.0.1 --port 8000
```

API documentation is available at [localhost:8000/docs](http://127.0.0.1:8000/docs).
The demo staff account uses `admin@example.com` and `LocalDemoPassword123!`. These credentials are for local development only. Demo staff sessions and case data are held in memory and reset when the backend restarts.

### 2. Web dashboard

In a second terminal, from the repository root

```bash
cd web
npm install
VITE_API_BASE_URL=http://127.0.0.1:8000 npm run dev -- --host 127.0.0.1 --port 5173
```

Open [localhost:5173](http://127.0.0.1:5173) and sign in with the demo staff account.

### 3. Employee app

Start a virtual Android device in Android Studio's Device Manager. In a third terminal, from the repository root

```bash
cd mobile
flutter pub get
flutter devices
flutter run --dart-define=APP_MODE=live --dart-define=ZK_PROVER=offline \
  --dart-define=API_BASE_URL=http://10.0.2.2:8000
```

Use `DEMO-INVITE` for the initial offline enrollment. The code is single use. The emulator address `10.0.2.2` connects to the host machine's backend.

For a standalone UI walkthrough, run `flutter run --dart-define=APP_MODE=demo` from `mobile/`. This mode uses local fixtures and does not send messages to the dashboard.

### Try the connected flow

1. On mobile, verify membership and submit a fictional report.
2. On the dashboard, open the matching case in Complaints Queue.
3. Open Investigation Inbox and send a message.
4. On mobile, open the case's Investigation inbox and tap **Check for replies**. Send a reply and watch it appear on the dashboard.
5. Explore the committee challenge, witness invitation, audit timeline and resolution screens.

See [SETUP.md](SETUP.md) for Windows commands and persistence options. See the [backend guide](backend/README.md) and [chain runbook](docs/chain/demo-runbook.md) for configuration details.

<details>
  <summary>Live chain and configuration</summary>
  <br />
  <p>Live operation requires a configured relayer, RPC endpoint, Semaphore group, audit registry, encryption key and appropriate persistence and staff authentication settings. Use the example environment files as templates and keep secrets out of source control.</p>
  <p>The <a href="docs/chain/demo-runbook.md">chain runbook</a> documents deployment and a known issue with proof verification on public Amoy. The <a href="docs/chain/zk-interop.md">interoperability notes</a> describe the validated local fork workflow. Review the <a href="docs/backend-integration.md">backend integration guide</a> before enabling live intake.</p>
</details>

<details>
  <summary>Development checks</summary>
  <br />
  <p>Run the relevant checks from each project directory after installing its dependencies.</p>

  ```bash
  # From backend/
  ../.venv/bin/python -m pytest -q
  ../.venv/bin/python scripts/check_contract.py

  # From web/
  npm run build
  npm run lint

  # From mobile/
  flutter analyze
  flutter test

  # From blockchain/ with Foundry installed
  forge test
  ```
</details>

<details>
  <summary>Project structure</summary>

```text
Incognito/
├── mobile/       Flutter employee app
├── web/          React staff dashboard
├── backend/      FastAPI, workflow, audit and evidence services
├── blockchain/   Solidity audit registry and Foundry files
├── tools/        Prover tooling
├── shared/       API contracts and security vectors
└── docs/         Design notes and runbooks
```

</details>

## Team

Built by **Team Deoncodes**.

<table>
  <tr>
    <td align="center" width="25%"><a href="https://github.com/Deon-codes"><img src="https://github.com/Deon-codes.png?size=200" width="100" alt="Deon-codes avatar" /><br /><strong>Deon-codes</strong></a></td>
    <td align="center" width="25%"><a href="https://github.com/thecamouflagedgeek"><img src="https://github.com/thecamouflagedgeek.png?size=200" width="100" alt="thecamouflagedgeek avatar" /><br /><strong>thecamouflagedgeek</strong></a></td>
    <td align="center" width="25%"><a href="https://github.com/NialRojan"><img src="https://github.com/NialRojan.png?size=200" width="100" alt="NialRojan avatar" /><br /><strong>NialRojan</strong></a></td>
    <td align="center" width="25%"><a href="https://github.com/jarviss27"><img src="https://github.com/jarviss27.png?size=200" width="100" alt="jarviss27 avatar" /><br /><strong>jarviss27</strong></a></td>
  </tr>
</table>

## Topics

[`whistleblowing`](https://github.com/topics/whistleblowing) ·
[`anonymous-reporting`](https://github.com/topics/anonymous-reporting) ·
[`zero-knowledge-proofs`](https://github.com/topics/zero-knowledge-proofs) ·
[`semaphore`](https://github.com/topics/semaphore) ·
[`blockchain`](https://github.com/topics/blockchain) ·
[`polygon`](https://github.com/topics/polygon) ·
[`workplace-safety`](https://github.com/topics/workplace-safety) ·
[`flutter`](https://github.com/topics/flutter) ·
[`react`](https://github.com/topics/react) ·
[`fastapi`](https://github.com/topics/fastapi)

## License

Incognito is proprietary. The respective copyright holders reserve rights to the original project materials. Use, copying, modification and distribution require written permission unless applicable law or platform terms provide otherwise. Third party components retain their own licenses. See [LICENSE](LICENSE).
