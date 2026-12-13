# Telegram task agent

Answers TDS Project 2 tasks from the course Telegram bot while its owner sleeps.

- `.github/workflows/telegram-agent.yml` runs every 15 minutes on GitHub Actions.
- `bot_agent.py` logs in as the owner's Telegram account, sends `/games`, scans recent bot messages for tasks,
  and for each open, unanswered task runs `agent.py` (AI Pipe models with shell, git and browser tools)
  using `task_prompt.md`. It replies to the task message with the agent's answer and records it in `state.json`.
- `login.py` is run once locally to create the Telegram session string.

Credentials live only in GitHub Actions secrets: `TG_API_ID`, `TG_API_HASH`, `TG_SESSION`, `AIPIPE_TOKEN`.
