# Standard library only, so there is nothing to install.
FROM python:3.13-slim
COPY probe.py /probe.py
# The owner of textfile_collector on mozart; nothing else may write there.
USER 1000:1000
ENTRYPOINT ["python", "-u", "/probe.py"]
