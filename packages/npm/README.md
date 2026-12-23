# @superdesign/treg

npm launcher for **treg** — call your team's APIs through one credential-injecting
proxy, with no keys on your machine.

```bash
npx @superdesign/treg login
npx @superdesign/treg tool ls
```

Or install globally:

```bash
npm install -g @superdesign/treg
treg login
```

This package is a small launcher, not treg itself. It finds the `treg` installed on
your machine and runs it. If there is none, it first runs the installer from
https://treg.to/install.sh on macOS and Linux; on Windows it prints the PowerShell
command that installs treg.

- Docs & interactive tutorial: https://treg.to/tutorial
- Source: https://github.com/superdesigndev/treg
