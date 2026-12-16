from pydantic_settings import BaseSettings
from pydantic import ConfigDict

class Settings(BaseSettings):
    DATABASE_URL: str = "sqlite:///./tenants.db"
    WORKSPACE_ROOT: str = "./data/workspaces"
