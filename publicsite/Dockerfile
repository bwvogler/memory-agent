# The public sites app (docs/decisions/0032). Built with this directory as
# the context (`flyctl deploy publicsite`), so nothing else in the repository
# can end up in the image: no agent, no wiki code, no skills.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

WORKDIR /srv
COPY requirements.txt /srv/publicsite/requirements.txt
RUN pip install --no-cache-dir -r /srv/publicsite/requirements.txt
COPY . /srv/publicsite

# Nothing here needs to write to disk or be root.
RUN useradd --system --no-create-home --uid 10001 site
USER site

EXPOSE 8080
# --proxy-headers for the reason the wiki app has it (../entrypoint.sh): the
# edge terminates TLS, and without it uvicorn believes every request is http.
# This app builds its Google redirect address from PUBLIC_URL and not from
# the request, so that is a second line, not the only one.
CMD ["sh", "-c", "exec uvicorn publicsite.main:app --host 0.0.0.0 --port \"$PORT\" --timeout-keep-alive 75 --proxy-headers --forwarded-allow-ips='*'"]
