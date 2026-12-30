import logging
import os
from db_logger import MssqlLoggingHandler
from dotenv import load_dotenv
from mssql_storage import MssqlStorage


load_dotenv(override=True)

API_KEY = os.getenv("FRESHSERVICE_API_KEY")

DOMAIN = os.getenv("FRESHSERVICE_DOMAIN", "bqubeglobalitsolution.freshservice.com")

FRESHSERVICE_WORKSPACE_ID = os.getenv("FRESHSERVICE_WORKSPACE_ID", "55")

AZURE_SEARCH_SERVICE_ENDPOINT = os.getenv("AZURE_SEARCH_SERVICE_ENDPOINT", "")

AZURE_SEARCH_API_KEY = os.getenv("AZURE_SEARCH_API_KEY", "")

AZURE_SEARCH_INDEX_NAME = os.getenv("AZURE_SEARCH_INDEX_NAME", "sharepoint-knowledge-index")

AZURE_SEARCH_DRILLING_INDEX_NAME = os.getenv("AZURE_SEARCH_DRILLING_INDEX_NAME", "sharepoint-drilling-index")

AZURE_SEARCH_SEMANTIC_CONFIG = os.getenv("AZURE_SEARCH_SEMANTIC_CONFIG", "default-semantic-config")

# Embeddings for "recall past chats" (embeddings.py, web_memory.py): an Azure OpenAI embedding deployment. Without an
# endpoint, key and deployment, the local model is used (python embeddings.py download), else a word stand-in.
AZURE_OPENAI_EMBED_ENDPOINT = os.getenv("AZURE_OPENAI_EMBED_ENDPOINT", "")

AZURE_OPENAI_EMBED_KEY = os.getenv("AZURE_OPENAI_EMBED_KEY", "")

AZURE_OPENAI_EMBED_DEPLOYMENT = os.getenv("AZURE_OPENAI_EMBED_DEPLOYMENT", "")

EMBED_DIMS = int(os.getenv("EMBED_DIMS", "0") or 0)    # 0: the model's own size (text-embedding-3-* can be shortened)

EMBED_MODEL_DIR = os.getenv("EMBED_MODEL_DIR", "")    # the local model's folder ('' = models/bge-small-en-v1.5)

logging.basicConfig(level=logging.INFO)

root_logger = logging.getLogger()

db_handler = MssqlLoggingHandler()

db_handler.setLevel(logging.INFO)

formatter = logging.Formatter('%(name)s - %(levelname)s - %(message)s')

db_handler.setFormatter(formatter)

root_logger.addHandler(db_handler)

logger = logging.getLogger("ViraBot")

bot_storage = MssqlStorage()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

# Employee Reimbursement (reimbursement_*.py, docs/REIMBURSEMENT.md). Receipts are read on this server and by the Ollama
# address below only. VIRA_REIMBURSEMENT=off (read where the module is wired in) removes the feature.
OLLAMA_BASE_URL = (os.getenv("OLLAMA_BASE_URL") or "http://localhost:11434").strip().rstrip("/")

OLLAMA_MODEL = (os.getenv("OLLAMA_MODEL") or "qwen2.5:3b").strip()

OLLAMA_TIMEOUT_SECONDS = int(os.getenv("OLLAMA_TIMEOUT_SECONDS") or 180)

REIMBURSEMENT_CATEGORIES = [c.strip()[:60] for c in (os.getenv("REIMBURSEMENT_CATEGORIES") or
                            "Travel,Accommodation,Meals,Transport,Fuel,Office supplies,Communication,Training,Medical,Other").split(",") if c.strip()]

REIMBURSEMENT_MAX_MB = int(os.getenv("REIMBURSEMENT_MAX_MB") or 10)    # the largest receipt file

REIMBURSEMENT_SEPARATE_APPROVERS = (os.getenv("REIMBURSEMENT_SEPARATE_APPROVERS") or "on").strip().lower() not in ("off", "false", "0", "no")

# Teams and email messages: on, except on PLAYGROUND (developer) servers. The page shows notifications either way.
REIMBURSEMENT_NOTIFY = (os.getenv("REIMBURSEMENT_NOTIFY") or
                        ("off" if os.getenv("PLAYGROUND", "").strip().lower() in ("on", "true", "1", "yes") else "on")).strip().lower() in ("on", "true", "1", "yes")
