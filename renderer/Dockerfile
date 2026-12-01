FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 && pip install --no-cache-dir "playwright>=1.49" \
    && (playwright install --with-deps --only-shell chromium || playwright install --with-deps chromium) \
    && rm -rf /var/lib/apt/lists/* /root/.cache/pip
RUN useradd -m render && cp -r /root/.cache/ms-playwright /home/render/.cache-pw && chown -R render /home/render
ENV PLAYWRIGHT_BROWSERS_PATH=/home/render/.cache-pw
USER render
WORKDIR /home/render
COPY renderer/server.py app/robots.py ./
EXPOSE 9000
CMD ["python", "-u", "server.py"]
