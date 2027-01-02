# config.py

from os import getenv
from dotenv import load_dotenv
import logging

# Load environment variables from a .env file
load_dotenv()

# Set up logging with a specific format
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

def get_env_variable(var_name, default=None):
    """Retrieve an environment variable or raise an error if not found."""
    value = getenv(var_name, default)
    if value is None:
        logging.error(f"{var_name} is not set")
        raise ValueError(f"{var_name} is not set")
    return value

# Telegram Bot
BOT_TOKEN = get_env_variable('BOT_TOKEN')
BOT_USERNAME = get_env_variable('BOT_USERNAME', 'TamilXfunBot')

API_ID = int(get_env_variable('API_ID'))
if API_ID <= 0:
    logging.error("API_ID must be a positive integer")
    raise ValueError("API_ID must be a positive integer")
API_HASH = get_env_variable('API_HASH')
GEMINI_API_KEY = get_env_variable('GEMINI_API_KEY', '')
GROQ_API_KEY = get_env_variable('GROQ_API_KEY', '')

# MongoDB
MONGO_URI = get_env_variable(
    'MONGO_URI'
)
MONGO_DB_NAME = get_env_variable('MONGO_DB_NAME', 'anon_chat')


# Admin & Logging
# LOG_CHANNEL = "other logs" (bot start/stop, system messages) -> -1003058488661
LOG_CHANNEL = int(get_env_variable('LOG_CHANNEL', '-1003058488661'))
if LOG_CHANNEL == 0:
    logging.error("LOG_CHANNEL is not set")
    raise ValueError("LOG_CHANNEL is not set")
# LOG_USERS = message / media / forward / partner-connect logs -> -1003039496181
LOG_USERS = int(get_env_variable('LOG_USERS', '-1003039496181'))
if LOG_USERS == 0:
    logging.error("LOG_USERS is not set")
    raise ValueError("LOG_USERS is not set")
ADMIN_IDS = list(map(int, get_env_variable('ADMIN_IDS', '1286157597').split(",")))
ADMIN_IDS = list(map(int, get_env_variable('ADMIN_IDS', '1286157597').split(",")))

# Matching feature
ENABLE_PREF_MATCH = get_env_variable('ENABLE_PREF_MATCH', 'false').lower() == "true"

# --- Auto Forwarder Config ---
# The Channel ID to take videos/photos from
FORWARDER_SOURCE_ID = int(
    get_env_variable('FORWARDER_SOURCE_ID', '-1003222215181')
)

WATERMARK_SOURCE_IDS = [int(x) for x in get_env_variable('WATERMARK_SOURCE_IDS', '-1003766038135,-1002855422710,-1003072962833').replace(" ", "").split(",") if x.strip()]
# In config.py
# FORWARDER_SOURCE_ID = "-1003222215181"
# Shortlink APIs
TERABOX_API = get_env_variable("TERABOX_API", "")
SHRINKME_API = get_env_variable("SHRINKME_API", "")

# ============================
# SHORTLINK CONTROL SWITCHES
# ============================

ENABLE_TERABOX = get_env_variable("ENABLE_TERABOX", "true").lower() == "true"
ENABLE_SHRINKME = get_env_variable("ENABLE_SHRINKME", "false").lower() == "true"

# List of Group IDs to post to
FORWARDER_DEST_IDS = [int(x) for x in get_env_variable('FORWARDER_DEST_IDS', '-1003958260889').replace(" ", "").split(",") if x.strip()]

# GIF Library: watermarked GIFs are posted to this channel (NOT back into
# the source channel) and announced there with clickable deep links; the bot
# re-sends each GIF in PM on request — auto-deleting after 10 minutes.
GIF_CHANNEL = int(get_env_variable('GIF_CHANNEL', '-1005632666799'))
GIF_LINKS_PER_MESSAGE = 30          # "Gif N" links per announcement message
GIF_USER_TTL = 10 * 60              # bot-sent GIF auto-delete: 10 minutes

# Multi-partner chat: max simultaneous partners one user can be connected to.
# STRICT 1-to-1 by default: 50 users = 25 pairs, 1000 users = 500 pairs —
# one user can never be connected to two others at the same time.
MAX_PARTNERS = int(get_env_variable('MAX_PARTNERS', '1'))
if MAX_PARTNERS < 1:
    MAX_PARTNERS = 1

# Time gaps (in seconds)
FORWARD_DELAY = 30 * 60    # 30 minutes between posts
AUTO_DELETE_DELAY = 25 * 60  # Delete each forwarded post 25 minutes after sending is forwarded

# Leave this empty. The bot will find free proxies automatically for you.
INSTA_PROXIES = [] 

# Deployment
PORT = int(get_env_variable('PORT', '8000'))
if PORT <= 0:
    logging.error("PORT must be a positive integer")
    raise ValueError("PORT must be a positive integer")

WEBHOOK = get_env_variable('WEBHOOK_URL', 'https://anonchattamil.koyeb.app/')
