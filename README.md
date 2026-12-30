# AnonChat Tamil

Telegram anonymous chat bot project.

## Setup

1. Create a Python virtual environment.
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Copy `.env.example` to `.env` and fill in your own credentials and IDs.
4. Start the application using the command configured for your deployment (see `Procfile`).

## Configuration

All credentials and private IDs must be supplied through environment variables. Never commit `.env`.

Required values include `BOT_TOKEN`, `API_ID`, `API_HASH`, `MONGO_URI`, `LOG_CHANNEL`, `LOG_USERS`, and `ADMIN_IDS`. Add API keys for whichever optional integrations you enable.

## Security note

The backup this repository was prepared from contained credentials and private configuration values. Those values have been removed from the tracked configuration. Rotate/revoke any exposed Telegram, MongoDB, Gemini, and short-link API credentials before deploying this repository.
