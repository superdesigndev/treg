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

On a terminal, a SIGINT sent only to the launcher's own process is not passed on to
treg (Ctrl-C reaches both by itself); a SIGTERM is.

- Docs & interactive tutorial: https://treg.to/tutorial
- Source: https://github.com/superdesigndev/treg
