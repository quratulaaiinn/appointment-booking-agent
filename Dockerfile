FROM python:3.12-slim

# Hugging Face Spaces run the container as user 1000.
RUN useradd --create-home --uid 1000 user
USER user
ENV PATH="/home/user/.local/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    DATABASE_PATH=/home/user/data/bookings.db
WORKDIR /home/user/app

COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=user . .

EXPOSE 7860
# Inside a container the server has to listen on all interfaces; only the published port is reachable.
# The platform's proxy sends the visitor's address in a header, which the chat rate limit needs.
CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "7860", "--proxy-headers", "--forwarded-allow-ips", "*"]
