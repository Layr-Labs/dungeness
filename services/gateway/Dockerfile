FROM python:3.12.11-slim-bookworm@sha256:519591d6871b7bc437060736b9f7456b8731f1499a57e22e6c285135ae657bf7

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --requirement /app/requirements.txt

COPY gateway.py /app/gateway.py
COPY gateway_errors.py /app/gateway_errors.py
COPY gateway_evaluator.py /app/gateway_evaluator.py
COPY gateway_models.py /app/gateway_models.py
COPY gateway_google.py /app/gateway_google.py
COPY gateway_typesafe.py /app/gateway_typesafe.py
COPY model_access.py /app/model_access.py
COPY access_config.py access_selection.py *.json /app/
COPY gateway_auth.py /app/gateway_auth.py
COPY gateway_security.py /app/gateway_security.py
COPY provider_profiles.py /app/
COPY gateway_history_diagnostics.py /app/gateway_history_diagnostics.py
COPY gateway_request_policy.py /app/gateway_request_policy.py
COPY gateway_pricing.py /app/gateway_pricing.py
COPY gateway_runtime.py /app/gateway_runtime.py
COPY gateway_stream.py /app/gateway_stream.py
COPY gateway_provider_cost.py /app/gateway_provider_cost.py
COPY gateway_reservations.py /app/gateway_reservations.py
COPY gateway_usage.py /app/gateway_usage.py
COPY gateway_web.py /app/gateway_web.py
COPY pricing.yaml /app/pricing.yaml

RUN chmod -R a+rX /app \
    && useradd --no-create-home --shell /usr/sbin/nologin --uid 10001 gateway \
    && mkdir -p /var/lib/testbed/usage \
    && chown -R gateway:gateway /var/lib/testbed

USER gateway

EXPOSE 8080
CMD ["python", "/app/gateway.py"]
