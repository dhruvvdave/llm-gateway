FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml ./
COPY gateway ./gateway
COPY mock_provider ./mock_provider
RUN pip install --no-cache-dir .
COPY config ./config
EXPOSE 8000
CMD ["python", "-m", "gateway.serve"]
