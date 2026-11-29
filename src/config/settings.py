"""Runtime settings read from environment / .env. Nothing AWS-specific is hardcoded."""
import os
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(REPO_ROOT / ".env")

AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
BEDROCK_MODEL_ID = os.getenv("BEDROCK_MODEL_ID", "")
IDP_BUCKET = os.getenv("IDP_BUCKET", "")
IDP_CUSTOMER_ID = os.getenv("IDP_CUSTOMER_ID", "demo-customer")

DATA_DIR = REPO_ROOT / "data"
CACHE_DIR = DATA_DIR / "textract_cache"
