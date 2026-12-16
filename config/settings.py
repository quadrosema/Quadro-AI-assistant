import os
from pathlib import Path

_CONFIG_DIR = Path(__file__).parent

from langchain_google_genai import ChatGoogleGenerativeAI

GOOGLE_CLOUD_PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT")

DAILY_DRIVER_MODEL = "gemini-2.5-flash"
ARCHITECT_MODEL = "gemini-3.1-pro-preview"


_driver_instance = None
_architect_instance = None


def get_driver():
    global _driver_instance
    if _driver_instance is None:
        _driver_instance = ChatGoogleGenerativeAI(
            model=DAILY_DRIVER_MODEL,
            project=GOOGLE_CLOUD_PROJECT,
            location="global",
            vertexai=True,
            temperature=0.2,
        )
    return _driver_instance


def get_architect():
    global _architect_instance
    if _architect_instance is None:
        _architect_instance = ChatGoogleGenerativeAI(
            model=ARCHITECT_MODEL,
            project=GOOGLE_CLOUD_PROJECT,
            location="global",
            vertexai=True,
            temperature=0.1,
        )
    return _architect_instance

_thresholds_cache = None

def get_thresholds():
    global _thresholds_cache
    if _thresholds_cache is None:
        import yaml
        with open(_CONFIG_DIR / "thresholds.yaml", "r") as f:
            _thresholds_cache = yaml.safe_load(f)
    return _thresholds_cache
