# Kaaspal stats

Unofficial stats page for a private Palworld server. `collector/collect.py` reads the world save over SFTP
(read-only) and writes `docs/data/stats.json`; `docs/index.html` shows it. GitHub Actions runs it every 15 minutes.

Actions secrets: `SFTP_HOST`, `SFTP_USER`, `SFTP_PRIVATE_KEY`, `SFTP_KNOWN_HOSTS`.
Published: player names, levels, playtime, Pals, guilds and server rates. Never IDs, IPs or passwords.
