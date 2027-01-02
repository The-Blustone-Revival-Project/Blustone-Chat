FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BLUSTONE_PROMPT_DIR=/config/prompts \
    BLUSTONE_CONTENT_DIR=/content

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --gid 10001 blustone \
    && useradd --uid 10001 --gid 10001 --no-create-home blustone \
    && install -d -o blustone -g blustone -m 0700 /state \
    && mkdir -p /config /app/profile-build/characters

COPY prompts/ ./prompts/
COPY prompt_files.py ai_profiles.py attack_videos.py content_paths.py discord_config.py discord_service.py ensemble.py fan_art.py hunter_variants.py model_client.py model_prompt.py player_feedback.py portraits.py pv_commands.py regional_settings.py remembered_facts.py scene_logging.py scene_service.py service_health.py service_metrics.py ./
COPY relationship-directions.json ensemble-cast.json characters.json common-knowledge.shared.json ./
COPY account_export.py chat_erasure.py erasure_stores.py player_notifications.py queue_notifications.py guild_broadcasts.py world_names.py fixture_reset.py world_supplies.py ./

USER 10001:10001
STOPSIGNAL SIGINT
ENTRYPOINT ["python", "discord_service.py", "--config", "/config/discord-config.json", "--private-knowledge", "/config/common-knowledge.json", "--scene-log-dir", "/state/scene-logs", "--memory-db", "/state/remembered-facts.sqlite3"]
