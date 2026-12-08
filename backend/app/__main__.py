"""``python -m app`` -> run the API server using OBIS_* settings."""

import uvicorn

from app.config.settings import get_settings


def main() -> None:
    s = get_settings()
    uvicorn.run(
        "app.main:create_app",
        factory=True,
        host=s.api_host,
        port=s.api_port,
        ws_max_size=65_536,  # inbound frames are tiny control messages
        log_level=s.log_level.lower(),
    )


if __name__ == "__main__":
    main()
