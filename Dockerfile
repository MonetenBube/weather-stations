# Weather stations in Germany as a single image. See compose.yaml for how to use it.
FROM python:3.14-alpine

# Alpine's newest security fixes, which often come before a new Python image.
# The app needs nothing but Python itself, so pip goes.
RUN apk upgrade --no-cache \
  && pip uninstall --yes --root-user-action=ignore pip \
  && rm -r /usr/local/lib/python3*/ensurepip

WORKDIR /app
COPY weather.py index.html icon.png map.json ./

# Downloaded weather data goes to /cache, which compose.yaml keeps in a volume.
ENV WEATHER_CACHE=/cache PYTHONDONTWRITEBYTECODE=1
RUN chmod 644 weather.py index.html icon.png map.json && mkdir /cache && chown nobody:nobody /cache

USER nobody
EXPOSE 8420
# Python stops cleanly on the same signal as Ctrl+C.
STOPSIGNAL SIGINT
HEALTHCHECK --interval=60s --timeout=10s --start-period=10s \
  CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8420/', timeout=5)"]
CMD ["python", "weather.py", "--host", "0.0.0.0", "--no-browser"]
