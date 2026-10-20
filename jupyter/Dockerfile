FROM python:3.11-slim

# Practice notebook for the DataNex/Athena-style Trino. Build with the repo root as context:
#   docker build -f jupyter/Dockerfile -t datanex-jupyter .
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONUNBUFFERED=1
RUN pip install "jupyterlab>=4.2,<5" "trino[sqlalchemy]>=0.330" "sqlalchemy>=2,<3" "pandas>=2.1" "matplotlib>=3.8" "jupysql>=0.10"

RUN useradd -m -u 1000 -s /usr/sbin/nologin jovyan \
    && mkdir -p /home/jovyan/work /home/jovyan/.ipython/profile_default/startup
COPY jupyter/start.py /opt/start.py
COPY jupyter/startup.py /home/jovyan/.ipython/profile_default/startup/00-datanex.py
COPY jupyter/notebooks/ /opt/notebooks/
RUN jupyter labextension disable "@jupyterlab/apputils-extension:announcements" || true
RUN chown -R jovyan:jovyan /home/jovyan

USER jovyan
ENV HOME=/home/jovyan
WORKDIR /home/jovyan/work
EXPOSE 8888
ENTRYPOINT ["python", "/opt/start.py"]
