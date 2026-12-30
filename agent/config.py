import os
from dotenv import load_dotenv

load_dotenv()

def get_model():
    return os.getenv("GEMINI_MODEL")