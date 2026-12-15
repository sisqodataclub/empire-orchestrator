from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    app_name: str = "empire-orchestrator"
    database_url: str = "sqlite:///./empire.db"
    secret_key: str = "change-me"
    github_token: str = ""
    github_repo: str = "sisqodataclub/empire-orchestrator"
    github_base_branch: str = "main"

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()
