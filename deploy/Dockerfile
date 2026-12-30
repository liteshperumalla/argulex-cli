FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 NLTK_DATA=/opt/nltk_data \
    ARGULEX_HOSTED_MODE=true ARGULEX_AUTH_ENABLED=true \
    ARGULEX_VECTOR_SEARCH=azure ARGULEX_KEYWORD_SEARCH=azure \
    ARGULEX_CORPUS_RELEASE=/app/backend/corpora/us-appellate-v4-azure
WORKDIR /app
COPY requirements-cloud.txt ./
RUN pip install --no-cache-dir -r requirements-cloud.txt \
    && python -m nltk.downloader -d /opt/nltk_data stopwords punkt_tab
COPY backend/ backend/
RUN python -c "import importlib.util; import backend.main; assert not importlib.util.find_spec('chromadb'); assert not importlib.util.find_spec('torch')"
USER 10001:10001
EXPOSE 8000
CMD ["python","-m","uvicorn","backend.main:app","--host","0.0.0.0","--port","8000","--workers","1","--no-access-log","--no-proxy-headers"]
