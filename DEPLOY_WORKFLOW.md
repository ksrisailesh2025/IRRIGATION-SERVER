# Deployment Workflow — Mac → Jetson

Two options. Pick one and stick with it.

---

## Option A — rsync script (zero extra setup, recommended for quick start)

### One-time: SSH alias

Add to `~/.ssh/config` on your Mac so you never type the IP again:

```
Host jetson
    HostName 192.168.31.XXX   # your Jetson's IP
    User sama
    IdentityFile ~/.ssh/id_ed25519   # or id_rsa
```

If you don't have an SSH key yet:

```bash
ssh-keygen -t ed25519 -C "mac-to-jetson"
ssh-copy-id jetson          # enter password once, never again
```

### Deploy script

```bash
chmod +x scripts/deploy.sh
./scripts/deploy.sh
```

`scripts/deploy.sh` is included in this repo — see below.

### What it does

1. `rsync` — only transfers changed files (fast after first deploy)
2. `ssh` — restarts the service
3. Tails logs for 5 seconds so you can see if it came up clean

---

## Option B — git push deploy (cleaner, tracks history)

### One-time: bare repo + hook on Jetson

```bash
ssh jetson

# Create bare repo
git init --bare ~/irrigation-server.git

# Create post-receive hook
cat > ~/irrigation-server.git/hooks/post-receive << 'EOF'
#!/usr/bin/env bash
set -e
GIT_WORK_TREE=/home/sama/irrigation-server \
GIT_DIR=/home/sama/irrigation-server.git \
git checkout -f main

cd /home/sama/irrigation-server
source irrigation-env/bin/activate
pip install -q -r requirements.txt

sudo systemctl restart irrigation
echo "--- deployed at $(date) ---"
EOF

chmod +x ~/irrigation-server.git/hooks/post-receive
exit
```

### One-time: add Jetson as a git remote (on your Mac)

```bash
git remote add jetson sama@jetson:~/irrigation-server.git
```

### Deploy

```bash
git push jetson main
```

That's it. Git prints the hook output — you see the restart happen inline.

### Rollback to any commit

```bash
git push jetson <commit-sha>:main
```

---

## Comparison

| | Option A (rsync) | Option B (git push) |
|---|---|---|
| Extra setup | SSH key (5 min) | Bare repo + hook (10 min) |
| Deploy command | `./scripts/deploy.sh` | `git push jetson` |
| Speed (after first) | ~2 s | ~3 s |
| Deploys uncommitted changes | yes | no (must commit first) |
| Rollback | re-deploy | `git push jetson <sha>:main` |
| History of deploys | no | yes (`git log`) |
| Skips venv / data / logs | explicit excludes | `.gitignore` |

---

## .gitignore (add if not present)

```
irrigation-env/
__pycache__/
*.pyc
logs/
data/
.env.public
*.db
```

---

## Checking the service after any deploy

```bash
ssh jetson 'sudo systemctl status irrigation --no-pager'
ssh jetson 'journalctl -u irrigation -n 30 --no-pager'
```
