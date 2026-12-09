# Fork Center

**Private shadow forks of any Git repository, with safe automatic upstream updates. Runs entirely on GitHub Actions.**

You find a useful project on GitHub. You paste its link (or several links) into a workflow. Fork Center then:

1. **Clones** it and **pushes** it into a **private** repository in your account. It is not a GitHub fork, so it looks like your own repository.
   - **One link:** a full **mirror** with all branches, tags and history.
   - **Several links** (for example app + backend + docs): one **monorepo** with one folder per project (`app/`, `backend/`, `docs/`).
2. **Registers** the repository for automatic updates. A scheduled workflow checks every upstream source **5 times per day**.
3. **Protects your own changes:**
   - **You haven't changed anything:** the update goes straight into `main`.
   - **You have made changes:** Fork Center leaves `main` alone. It puts the update on the branch `fork-center/update`, opens a **pull request**, **@mentions** you, and adds an **overwrite check** that tells you exactly which of your modified files the update would touch.

Everything runs in this **public** repository, so GitHub-hosted Actions minutes are free. None of the details are exposed: repository names, links and settings are kept in **encrypted secrets**, and all log output is masked.

---

## Features

| | |
|---|---|
| 🔒 Always private | New target repositories are always created as private. Every sync checks again and refuses to push into a public repository. |
| 🪞 True mirror | A single source gets all branches, all tags and the full history. Its default branch name is kept. |
| 🗂️ Monorepo | Several sources go into one repository, each in a folder named after the repository (custom names with `=folder`). You can add more sources later. |
| 🔁 Auto-updates | Runs 5×/day. Updates are applied only when that is safe. |
| 🛡️ Overwrite check | A real trial merge, a file-by-file conflict table, the distance between your edits and the upstream edits, and a risk level: 🟢 LOW / 🟡 MEDIUM / 🔴 HIGH. |
| 🤝 Respects your work | Never overwrites `main` when you changed it. Never force-pushes your commits on the update branch. Doesn't reopen pull requests you closed. |
| ⚙️ Optional auto-merge | `auto_merge_safe`: updates that touch none of your files are merged automatically. |
| ⏸️ Upstream CI stays off | Actions are disabled in new shadow forks, so copied workflows don't use up your private minutes. |
| 🕵️ Public-safe | Opaque keyed IDs, masked logs, no artifacts. Optional **stealth mode** passes a request through a secret. |
| 🔔 Notifications | @mention + assignment in the pull request. Optional Teams, Slack, Discord or e-mail. |
| 🩺 Self-healing | A failing sync opens an issue in the private repository and closes it automatically once a sync works again. |
| ⏰ Keepalive | Prevents GitHub from switching off the schedule after 60 days without activity. |
| 🌐 Any Git host | GitHub, GitLab, Codeberg, … (any public `https://` Git link). |

---

## Quick start

```powershell
# Windows PowerShell, inside the unzipped folder
winget install --id GitHub.cli -e        # once, then open a new terminal
powershell -ExecutionPolicy Bypass -File .\tools\setup.ps1
.\tools\fork-center.ps1 add https://github.com/owner/repo
```

Or use the browser: **Actions → Fork Center · Add / Manage → Run workflow**, then paste the link(s).

The full step-by-step guide (token, settings, verification) is in **[docs/SETUP.md](docs/SETUP.md)**.

## Usage

| Goal | Workflow inputs | PowerShell |
|---|---|---|
| Mirror one repository | `sources: https://github.com/acme/tool` | `.\tools\fork-center.ps1 add acme/tool` |
| Mirror under another name | `+ target: tool-internal` | `... add acme/tool -Target tool-internal` |
| Monorepo from several repos | `sources: acme/app acme/api` · `target: acme-stack` | `... add acme/app acme/api -Target acme-stack` |
| Add a repo to an existing monorepo | same target, new source | `... add acme/docs -Target acme-stack` |
| Specific branch / folder name | `acme/api#develop=backend` | same syntax |
| Update right now | `operation: sync` · `target: acme-stack` | `... sync -Target acme-stack` |
| Remove a source from a monorepo | `operation: remove` | `... remove acme/docs -Target acme-stack` |
| Stop updates | `operation: unregister` | `... unregister -Target acme-stack` |
| Fully private request | leave sources and target empty, use the secret `FC_REQUEST` | add `-Stealth` |

Accepted link formats: `https://github.com/o/r`, `https://github.com/o/r/tree/branch`, `o/r`, `git@github.com:o/r.git`, `https://gitlab.com/group/project`.

## How it works (short)

```mermaid
flowchart LR
  U["Upstream repo(s)"] -->|fetch| S["Sync job<br/>public hub"]
  S -->|always| B[fork-center/upstream]
  B --> D{Did you modify main?}
  D -- no --> M[fast-forward main]
  D -- yes --> P[fork-center/update<br/>+ pull request<br/>+ overwrite check<br/>+ @mention]
```

More detail: **[docs/HOW-IT-WORKS.md](docs/HOW-IT-WORKS.md)**. Security model: **[docs/SECURITY.md](docs/SECURITY.md)**. Problems: **[docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)**.

## Important

- **Licenses still apply.** A private copy does not change the license of the original project. Fork Center warns you when a source has no detectable license. Check every project's license before you use it in a product.
- Merge update pull requests with **Create a merge commit** (not Squash or Rebase). This keeps future updates small and accurate.

## Development

```bash
python3 -m unittest discover -s tests -t . -v   # 21 tests, real git repos, no network
```

Python 3.10+ standard library only. No third-party Python packages.
